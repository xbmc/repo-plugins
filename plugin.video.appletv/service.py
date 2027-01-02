"""Background service for the Kodi session.

Two jobs that must outlive the short-lived plugin process:

* the Widevine licence proxy, which InputStream Adaptive talks to over
  localhost throughout playback;
* watch-history reporting, which tells Apple where playback has reached so a
  title shows up in Continue Watching and resumes in the right place on
  Apple's own clients.
"""

import base64
import json
import os
import threading
import time

import xbmc

from lib import kodiutils
from lib import license_proxy
from lib.api import (AppleTVApi, PLAYBACK_REPORT_CACHE, PREROLL_SKIP,
                     SEEK_CONTEXT, SUBTITLE_FILL, rebase_vtt, write_track,
                     write_vtt)
from lib.auth import AppleAuth
from lib.license_proxy import LicenseProxy, release_leases

try:
    from skipbuttons import SkipController
except ImportError:
    # The shared module is a separate add-on; without it the skip buttons are
    # simply absent and everything else plays as before.
    SkipController = None

# How often to tell Apple where playback has reached. The web client posts
# far more often than this, but it is reporting analytics as well; for a
# resume point every half minute is plenty and stays light on the API.
REPORT_INTERVAL_SECS = 30
# Past this fraction the title counts as watched rather than resumable.
FINISHED_FRACTION = 0.95
# Below this many seconds a stop is not reported: a stop in the first moments
# often lands before the first tick recorded a real position, and reporting ~0
# would move Apple's resume point to the start and wipe it.
RESUME_MIN_SECS = 15


class WatchHistory(object):
    """Reports the playing position to Apple while an addon stream plays."""

    def __init__(self):
        self._api = None
        self._token = None
        self._adam_id = None
        self._item_type = None
        self._active = False
        self._last_report = 0
        self._last_position = 0
        self._duration = 0

    def _lazy_api(self):
        if self._api is None:
            self._api = AppleTVApi(AppleAuth())
        return self._api

    def start(self, player):
        """Set up position reporting for whatever the addon just started."""
        self.reset()
        context = kodiutils.read_json(PLAYBACK_REPORT_CACHE, default=None)
        if not context:
            return
        try:
            duration = player.getTotalTime()
        except Exception:
            duration = 0
        if not duration:
            duration = context.get("duration") or 0
        # An iTunes purchase reports its resume point to the MediaAPI
        # playback-positions endpoint (bearer + media-user-token), keyed by its
        # store id -- not the now-playing service, which it is not part of.
        if context.get("adam_id"):
            self._adam_id = context["adam_id"]
            self._item_type = context.get("item_type") or "Movie"
            self._duration = duration
            self._live = bool(context.get("live"))
            self._active = True
            self._last_report = time.monotonic()
            kodiutils.log("Watch history: reporting this purchase's position")
            return
        if not context.get("playable_passthrough"):
            return
        try:
            token = self._lazy_api().now_playing_token(context, duration)
        except Exception as exc:
            kodiutils.log_error("Could not mint now-playing token: %s" % type(exc).__name__)
            return
        if not token:
            return
        self._token = token
        self._duration = duration
        # A live game is never "finished" just because you are at the live edge
        # (position ~= the DVR length): leaving it must not mark the game
        # watched while it is still being played. Only its position is reported.
        self._live = bool(context.get("live"))
        self._active = True
        self._last_report = time.monotonic()
        kodiutils.log("Watch history: reporting this stream to Apple")

    def tick(self, player):
        """Report periodically while playing."""
        if not self._active:
            return
        try:
            if not player.isPlayingVideo():
                return
            position = player.getTime()
            if not self._duration:
                self._duration = player.getTotalTime()
        except Exception:
            return
        self._last_position = position
        now = time.monotonic()
        if now - self._last_report < REPORT_INTERVAL_SECS:
            return
        self._last_report = now
        self._send(position, finished=False)

    def stop(self):
        """Report the final position, then forget this stream."""
        if not self._active:
            return
        finished = (not self._live) and bool(self._duration) and \
            self._last_position >= self._duration * FINISHED_FRACTION
        # A near-start stop (often before the first tick set a real position,
        # so _last_position is still 0) must not report ~0 and wipe an existing
        # resume point. Below the threshold, and not finished, just forget it.
        if self._last_position < RESUME_MIN_SECS and not finished:
            self.reset()
            return
        self._send(self._last_position, finished=finished)
        self.reset()

    def _send(self, position, finished):
        # A purchase saves its position to the MediaAPI, keyed by its store id.
        if self._adam_id:
            try:
                self._lazy_api().report_playback_position(
                    self._adam_id, self._item_type, position, finished)
            except Exception as exc:
                kodiutils.log_error("iTunes position report failed: %s" % type(exc).__name__)
            return
        try:
            self._lazy_api().report_now_playing(
                self._token, position, self._duration, finished)
        except Exception as exc:
            kodiutils.log_error("Watch history report failed: %s" % type(exc).__name__)

    def reset(self):
        # Drop the cached API/auth too: it is rebuilt per play from the current
        # session.json, so a sign-out or account switch between plays is picked
        # up instead of the old account being reused (and written back).
        self._api = None
        self._token = None
        self._adam_id = None
        self._item_type = None
        self._active = False
        self._live = False
        self._last_report = 0
        self._last_position = 0
        self._duration = 0


class KeyPlaySeeker(object):
    """Seeks the player to a live game's key moments.

    The plugin leaves the offsets (seconds from the stream start) in
    seek_context.json. One moment means "jump here and play on" (a Key Plays
    pick); several means "catch up" -- play each in turn, skipping the lulls
    between them. Seeking live HLS is best-effort, so every step is guarded.
    """

    def __init__(self):
        self.reset()

    def start(self, player):
        self.reset()
        ctx = kodiutils.read_json(SEEK_CONTEXT, default=None)
        # One-shot: clear it so the next stream does not inherit this seek.
        kodiutils.write_json(SEEK_CONTEXT, {})
        segments = (ctx or {}).get("segments") or []
        if not segments:
            return
        self._segments = segments
        self._chain = bool((ctx or {}).get("chain"))
        self._index = 0
        kodiutils.log("Key play: %d moment(s), catch-up=%s"
                      % (len(segments), self._chain))
        self._seek(player, segments[0].get("start"))

    def tick(self, player):
        if not self._chain or self._index >= len(self._segments):
            return
        try:
            if not player.isPlayingVideo():
                return
            position = player.getTime()
        except Exception:
            return
        end = self._segments[self._index].get("end")
        if end is not None and position >= end:
            self._index += 1
            if self._index < len(self._segments):
                self._seek(player, self._segments[self._index].get("start"))
            else:
                # Caught up: let it play on from the last moment.
                self.reset()

    def _seek(self, player, seconds):
        if seconds is None:
            return
        try:
            player.seekTime(float(seconds))
            kodiutils.log("Key play: sought to %.1fs (player now at %.1fs)"
                          % (float(seconds), player.getTime()))
        except Exception as exc:
            kodiutils.log_error("Key play seek failed: %s" % exc)

    def reset(self):
        self._segments = []
        self._chain = False
        self._index = 0


def reopen_subtitle(player, index):
    """Make Kodi read the shown subtitle's file again.

    Selecting the subtitle that is already shown does not: on Kodi 22 it kept
    showing what it had read (a retimed track stayed blank). Switching to
    another track and back does, as the clock tests in #147 found; the other
    track is up for a moment only."""
    try:
        count = len(player.getAvailableSubtitleStreams())
    except Exception:
        count = 0
    if count > 1:
        player.setSubtitleStream(index - 1 if index > 0 else index + 1)
        xbmc.sleep(300)
    player.setSubtitleStream(index)


class SubtitleFiller(object):
    """Fills in, during playback, the subtitle tracks the plugin handed Kodi
    as empty files (all but Kodi's language and English, so playback starts
    without waiting for 90-odd tracks).

    Kodi reads an external text subtitle only when it is selected
    (CVideoPlayerSubtitle::OpenStream), and reselecting a track closes and
    reopens its file (CVideoPlayer, PLAYER_SET_SUBTITLESTREAM), so a filled
    track shows in full; one picked while still empty is reselected here once
    it has been filled.
    """

    TRACKS_AT_ONCE = 4      # beside the video's own downloads
    SEGMENTS_AT_ONCE = 12
    # Only when Kodi shows no chapters to read the section from: a seek this
    # close past a section's start is taken to land in the section before
    # (InputStream Adaptive placed 154.364 s, 0.004 s past Tehran S1E2's
    # episode section start, in the recap before it).
    SECTION_EDGE = 0.4

    def __init__(self):
        self._stop = None
        self._lock = threading.Lock()
        self._dir = None        # this play's subtitle folder
        self._starts = None     # the video's section starts
        self.origin = 0.0       # what the files are timed from
        self.anchor = 0.0       # where Kodi's subtitle clock counts from

    def start(self, player):
        self.stop()
        job = kodiutils.read_json(SUBTITLE_FILL, default=None) or {}
        kodiutils.write_json(SUBTITLE_FILL, {})     # one play only
        sub_dir = job.get("dir") or ""
        root = os.path.join(kodiutils.profile_dir(), AppleTVApi.SUBTITLE_DIR)
        # Paths come from the plugin's own file; still, only files inside this
        # play's subtitle folder are ever written.
        inside = bool(sub_dir) and os.path.abspath(sub_dir).startswith(
            os.path.abspath(root) + os.sep)
        tracks = [(url, path) for url, path in (job.get("tracks") or [])
                  if inside and os.path.dirname(os.path.abspath(path)) == os.path.abspath(sub_dir)]
        try:
            starts = [float(x) for x in (job.get("starts") or [])] or None
            origin = float(job.get("origin") or 0.0)
        except (TypeError, ValueError):
            starts, origin = None, 0.0
        with self._lock:
            self._dir = sub_dir if inside else None
            self._starts = starts
            self.origin = origin
            self.anchor = 0.0
        if not tracks:
            return
        self._stop = threading.Event()
        threading.Thread(target=self._fill, daemon=True,
                         args=(player, tracks, job.get("headers") or {},
                               job.get("delay"), self._stop, starts)).start()

    def stop(self):
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        with self._lock:
            self._dir = None
            self._starts = None

    def section_start(self, chapter, position):
        """Where the stream section playback is in starts: from Kodi's chapter
        (InputStream Adaptive reports its sections as chapters), else a guess
        from the position. None when this play has no section starts."""
        starts = self._starts
        if not starts:
            return None
        if 1 <= chapter <= len(starts):
            return starts[chapter - 1]
        here = [st for st in starts if st + self.SECTION_EDGE <= position]
        return here[-1] if here else 0.0

    def anchor_at_start(self, player, jump_to_come):
        """Set where Kodi's subtitle clock counts from as playback begins.

        Kodi times an external subtitle by a clock that, with InputStream
        Adaptive and Apple's streams, starts counting from the section a play
        opens in, and every seek moves it by the start of the section it
        lands in minus the start of the one it left (playing on into the next
        section does not), plus Apple's 10 s timestamp base. Measured on Kodi
        22 with a test file whose cues name their own time: +10 s with no
        seek; 0 -> recap (58.06 s) -48 s; 0 -> episode (154.5 s) -145 s; then
        episode -> recap -48 s; recap reached by playing on -> episode -87 s.
        With the pre-roll jump still to come the files are already timed for
        after it (the plugin's origin), so only the anchor is set."""
        if not self._starts:
            return
        try:
            chapter = int(xbmc.getInfoLabel("Player.Chapter") or 0)
            position = player.getTime()
        except (ValueError, RuntimeError):
            return
        self.anchor = 0.0 if jump_to_come else self.section_start(chapter, position)
        if not jump_to_come:
            self._retime(player, self.anchor)

    def after_seek(self, player, left_chapter, left_position):
        """A seek: move the anchor by where it landed minus where it left, and
        retime the files to it. The landing section is read once the seek
        has settled (Kodi's chapter, where a guess from the position near a
        boundary was wrong: Skip recap to 154.695 s landed in Tehran S1E2's
        episode section, which the guess placed in the recap)."""
        if not self._starts:
            return
        # A seek that lands in the last second or so of a section can be read
        # as the next one. InputStream Adaptive's own line for the seek in
        # Kodi's log is exact, but reading Kodi's log needs the user's consent.
        if xbmc.Monitor().waitForAbort(1):
            return
        try:
            chapter = int(xbmc.getInfoLabel("Player.Chapter") or 0)
            position = player.getTime()
        except (ValueError, RuntimeError):
            return
        landed = self.section_start(chapter, position)
        left = self.section_start(left_chapter, left_position)
        if landed is None or left is None:
            return
        self.anchor += landed - left
        # A subtitle opened before a seek into another section keeps Kodi's
        # old timing until it is opened again, even when its file needs no
        # retiming (the plugin's files are already timed for after the
        # pre-roll jump): its lines stayed off on Tehran S1E2 until it was.
        if not self._retime(player, self.anchor) and abs(landed - left) >= 0.5:
            self._reselect_current(player)

    def _retime(self, player, new):
        """Rewrite this play's tracks timed from new (from their copies timed
        from the stream's start, locally) and reopen the one shown. True if
        it did; False when they were already timed so."""
        with self._lock:
            sub_dir = self._dir
            if not sub_dir or abs(new - self.origin) < 0.5:
                return False
            self.origin = new
            done = 0
            try:
                names = [n for n in os.listdir(sub_dir) if n.endswith(".vtt.abs")]
            except OSError:
                names = []
            for name in names:
                path = os.path.join(sub_dir, name[:-4])
                try:
                    with open(path + ".abs", encoding="utf-8") as fh:
                        write_vtt(path, rebase_vtt(fh.read(), new))
                    done += 1
                except (OSError, ValueError):
                    continue
        kodiutils.log("Subtitles: retimed %d track(s) for Kodi's subtitle clock "
                      "(%.2f s from the stream's start)" % (done, new))
        self._reselect_current(player)
        return True

    @staticmethod
    def _reselect_current(player):
        """Reopen the subtitle shown, so Kodi reads its retimed file."""
        try:
            res = json.loads(xbmc.executeJSONRPC(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "Player.GetProperties",
                "params": {"playerid": 1,
                           "properties": ["currentsubtitle", "subtitleenabled"]}})))
            props = res.get("result") or {}
            cur = props.get("currentsubtitle") or {}
            if props.get("subtitleenabled") and "index" in cur:
                reopen_subtitle(player, int(cur["index"]))
        except Exception as exc:
            kodiutils.log("Subtitles: reselect after retiming failed: %s" % exc)

    def _fill(self, player, tracks, headers, delay, stop, starts=None):
        import concurrent.futures
        started = time.monotonic()
        api = AppleTVApi(AppleAuth())
        seg_pool = concurrent.futures.ThreadPoolExecutor(max_workers=self.SEGMENTS_AT_ONCE)
        done = 0
        try:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=self.TRACKS_AT_ONCE) as pool:
                futures = {pool.submit(api._subtitle_vtt, url, headers, delay,
                                       pool=seg_pool, stop=stop, starts=starts): path
                           for url, path in tracks}
                for fut in concurrent.futures.as_completed(futures):
                    if stop.is_set():
                        break
                    path = futures[fut]
                    try:
                        vtt = fut.result()
                    except Exception:
                        vtt = None
                    if not vtt:
                        continue
                    try:
                        with self._lock:
                            write_track(path, vtt, self.origin)
                    except Exception:
                        continue        # folder gone: a newer play replaced it
                    done += 1
                    self._reselect_if_showing(player, os.path.basename(path))
        finally:
            stop.set()
            seg_pool.shutdown(wait=False)
        kodiutils.log("Subtitles: filled %d of %d track(s) during playback in %.0fs"
                      % (done, len(tracks), time.monotonic() - started))

    @staticmethod
    def _reselect_if_showing(player, name):
        """Reopen the selected subtitle if it is this file: it was read while
        still empty. Matched as Kodi labels a file (the language, and the words
        left of the language code, then "External")."""
        try:
            res = json.loads(xbmc.executeJSONRPC(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "Player.GetProperties",
                "params": {"playerid": 1,
                           "properties": ["currentsubtitle", "subtitleenabled"]}})))
            props = res.get("result") or {}
            cur = props.get("currentsubtitle") or {}
            if not props.get("subtitleenabled") or "index" not in cur:
                return
            parts = name[:-4].split(".")
            forced = parts[-1] == "forced"
            if forced:
                parts = parts[:-1]
            code, words = parts[-1], " ".join(parts[:-1]).replace("-", " ")
            # Kodi 21 reports the language as ISO 639-2 ("eng") and names the
            # track "SDH External"; Kodi 22 reports "en" and "SDH (External)".
            langs = {code}
            for fmt in (xbmc.ISO_639_1, xbmc.ISO_639_2):
                try:
                    langs.add((xbmc.convertLanguage(code, fmt) or "").lower())
                except Exception:
                    pass
            if (cur.get("language") or "").lower() not in langs:
                return
            external = xbmc.getLocalizedString(21602)
            label = (cur.get("name") or "").replace("(%s)" % external, "")
            label = " ".join(label.replace(external, "").split())
            if label != words:
                return
            if "isforced" in cur and bool(cur.get("isforced")) != forced:
                return
            reopen_subtitle(player, int(cur["index"]))
            kodiutils.log("Subtitles: reloaded %s, filled after it was picked" % name)
        except Exception as exc:
            kodiutils.log("Subtitles: reselect check failed: %s" % exc)


# Seconds of playback before the pre-roll jump: none, it is made at the
# first tick (a wait was tried; it does not change Kodi's subtitle timing,
# which follows the section the jump lands in, see default.apply_preroll_skip)
PREROLL_DELAY = 0.0
# Past the feature's first section start, so the jump lands in it: exactly
# at Apple's stated pre-roll end it landed in the recap before (Tehran S1E2).
PREROLL_MARGIN = 1.0

UPNEXT_ID = "service.upnext"


def use_upnext():
    """Up Next (service.upnext) installed and enabled, and the setting on."""
    return (kodiutils.get_setting_bool("use_upnext", True)
            and xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % UPNEXT_ID))


def _upnext_episode(item):
    """An episode item as Up Next shows it. No episodeid / tvshowid: Up Next
    uses those for Kodi's own video library, which Apple's episodes aren't in."""
    art = item.get("art") or {}

    def num(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0
    return {
        "title": item.get("title") or "",
        "showtitle": item.get("show_title") or "",
        "season": num(item.get("season")),
        "episode": num(item.get("episode")),
        "plot": item.get("plot") or "",
        "firstaired": item.get("premiered") or "",
        "runtime": num(item.get("duration")),
        "playcount": 1 if item.get("watched") else 0,
        "rating": 0,
        "art": {
            "thumb": art.get("thumb") or art.get("fanart") or "",
            "tvshow.fanart": art.get("fanart") or "",
            "tvshow.poster": art.get("poster") or "",
            "tvshow.landscape": art.get("landscape") or art.get("fanart") or "",
        },
    }


def send_upnext(cur, nxt, play_url, marks):
    """Hand the next episode to Up Next, the way it reads an add-on's data
    (service.upnext 1.5.1, resources/lib/monitor.py and utils.py): a
    JSONRPC.NotifyAll from "<add-on id>.SIGNAL", message "upnext_data", data
    a one-item list holding the JSON base64-encoded. play_url is played with
    Player.Open; notification_offset, the credits' start in seconds, times
    Up Next's pop-up. True if sent."""
    data = {"current_episode": _upnext_episode(cur or {}),
            "next_episode": _upnext_episode(nxt),
            "play_url": play_url}
    if marks.get("credits"):
        data["notification_offset"] = int(marks["credits"])
    encoded = base64.b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
    try:
        xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll",
            "params": {"sender": "plugin.video.appletv.SIGNAL",
                       "message": "upnext_data", "data": [encoded]}}))
    except Exception as exc:
        kodiutils.log_error("Up Next: could not send the next episode: %s" % exc)
        return False
    kodiutils.log("Up Next: next episode S%02dE%02d %s%s" % (
        data["next_episode"]["season"], data["next_episode"]["episode"],
        data["next_episode"]["title"],
        ", pop-up at the credits (%ss)" % data["notification_offset"]
        if "notification_offset" in data else ""))
    return True


class SkipButtons(object):
    """Drives the Skip recap / Skip intro / Next episode buttons.

    The markers come from the master playlist Apple serves (parsed by the
    licence proxy into license_proxy.skip_markers()); the next episode is
    looked up from the show's episode list. Both reads are off the player's
    callback thread. A no-op when script.module.skipbuttons is not installed.
    """

    def __init__(self, player):
        self._ctl = None
        self._api = None
        self._next_url = None
        if SkipController is not None:
            show = lambda: kodiutils.get_setting_bool("autoplay_next", True)
            countdown = lambda: kodiutils.get_setting_bool("next_countdown", True)
            try:
                try:
                    self._ctl = SkipController(player, play_next=self._play_next,
                                               autoplay=show, countdown=countdown)
                except TypeError:
                    # An older Skip Buttons, without countdown=: the button
                    # always counts down.
                    self._ctl = SkipController(player, play_next=self._play_next,
                                               autoplay=show)
            except Exception as exc:
                kodiutils.log_error("Skip buttons unavailable: %s" % exc)

    def start(self, player):
        self._next_url = None
        marks = license_proxy.skip_markers()
        if not self._ctl and not use_upnext():
            return
        if not marks and not use_upnext():
            self._ctl.reset()
            return
        marks = marks or {}
        ctx = kodiutils.read_json(PLAYBACK_REPORT_CACHE, default={}) or {}
        # Only an episode has a next episode; asking for a film's 404s.
        content_id = (ctx.get("content_id")
                      if ctx.get("play_type") == "Episode" else None)
        threading.Thread(target=self._prepare, args=(marks, content_id),
                         daemon=True).start()

    def _prepare(self, marks, content_id):
        has_next = False
        upnext = False
        if content_id and kodiutils.get_setting_bool("autoplay_next", True):
            try:
                cur, nxt = self._lazy_api().next_episode(content_id)
                if nxt and nxt.get("id"):
                    self._next_url = (
                        "plugin://plugin.video.appletv/"
                        "?action=play&item_id=%s&item_type=Episode" % nxt["id"])
                    has_next = True
                    if use_upnext():
                        upnext = send_upnext(cur, nxt, self._next_url, marks)
            except Exception as exc:
                kodiutils.log("Skip buttons: next-episode lookup failed: %s" % exc)
        if not self._ctl:
            return
        try:
            # With Up Next handling the end of the episode, the credits are
            # left to its pop-up (Skip Buttons' credits=False); the Skip recap
            # and Skip intro buttons stay.
            self._ctl.reset(marks, has_next=has_next,
                            credits=bool(marks.get("credits")) and not upnext)
            kodiutils.log("Skip buttons: marks=%s next=%s%s"
                          % (marks, has_next, " (Up Next has the end)" if upnext else ""))
        except Exception as exc:
            kodiutils.log_error("Skip buttons reset failed: %s" % exc)

    def tick(self, player):
        if not self._ctl:
            return
        try:
            if player.isPlayingVideo():
                self._ctl.tick(player.getTime(), time.time())
        except Exception:
            pass

    def reset(self):
        # Rebuild the API per play from the current session (see WatchHistory).
        self._api = None
        if self._ctl:
            try:
                self._ctl.reset()
            except Exception:
                pass

    def _play_next(self):
        if self._next_url:
            xbmc.executebuiltin("PlayMedia(%s)" % self._next_url)

    def _lazy_api(self):
        if self._api is None:
            self._api = AppleTVApi(AppleAuth())
        return self._api


class Player(xbmc.Player):
    def __init__(self, history, seeker):
        super(Player, self).__init__()
        self.history = history
        self.seeker = seeker
        self.skip = SkipButtons(self)
        self.subs = SubtitleFiller()
        self._preroll = None
        self._chapter_seen = 0
        self._position_seen = 0.0

    def onAVStarted(self):
        # Only ours: every other player in Kodi is none of our business.
        try:
            if not self.getPlayingFile().startswith(license_proxy.stream_prefix()):
                return
        except Exception:
            return
        self._chapter_seen = 0          # this play's, from the first tick
        self._position_seen = 0.0
        self._preroll_arm()
        self.history.start(self)
        self.seeker.start(self)
        self.subs.start(self)
        # Where Kodi's subtitle clock counts from, once playback has settled:
        # the section a resume opened in, or the start (see anchor_at_start).
        jump_to_come = bool(self._preroll)
        threading.Timer(1.0, self.subs.anchor_at_start,
                        args=(self, jump_to_come)).start()
        # Resume and the pre-roll ident skip are both seeks Kodi makes as the
        # stream opens (resume point / StartOffset set by the plugin); nothing
        # is seeked from here once playback has begun.
        self.skip.start(self)

    def _preroll_arm(self):
        """Note this play's pre-roll jump, made by preroll_tick() once
        playback has run PREROLL_DELAY seconds (see default.apply_preroll_skip:
        a jump as the stream opens puts Kodi's subtitle timing off). One-shot:
        the plugin writes the point for each play, and it is cleared here."""
        self._preroll = None
        job = kodiutils.read_json(PREROLL_SKIP, default=None) or {}
        kodiutils.write_json(PREROLL_SKIP, {})
        try:
            start = float(job.get("start") or 0)
        except (TypeError, ValueError):
            return
        if start >= 2:
            self._preroll = (start, time.monotonic())

    def preroll_tick(self):
        if not self._preroll:
            return
        start, armed = self._preroll
        if time.monotonic() - armed < PREROLL_DELAY:
            return
        self._preroll = None
        try:
            now = self.getTime()
        except Exception:
            return
        if now >= start - 2:
            kodiutils.log("Pre-roll: already at %.1fs, no jump needed" % now)
            return
        try:
            self.seekTime(start + PREROLL_MARGIN)
            kodiutils.log("Pre-roll: jumped from %.1fs to %.1fs"
                          % (now, start + PREROLL_MARGIN))
        except Exception as exc:
            kodiutils.log_error("Pre-roll jump failed: %s" % exc)

    def onPlayBackSeek(self, time_ms, seek_offset):
        # The section the seek left is the one seen at the last tick; off the
        # callback thread, as retiming rewrites up to ~100 files.
        threading.Thread(target=self.subs.after_seek, daemon=True,
                         args=(self, self._chapter_seen, self._position_seen)).start()

    def section_tick(self):
        """Note the chapter (stream section) and position each second, so a
        seek knows the section it left."""
        try:
            if self.isPlayingVideo():
                self._chapter_seen = int(xbmc.getInfoLabel("Player.Chapter") or 0)
                self._position_seen = self.getTime()
        except (ValueError, RuntimeError):
            pass

    def onPlayBackStopped(self):
        self._preroll = None
        self.subs.stop()
        self.history.stop()
        self.seeker.reset()
        self.skip.reset()
        self._release_leases()

    def onPlayBackEnded(self):
        self._preroll = None
        self.subs.stop()
        self.history.stop()
        self.seeker.reset()
        self.skip.reset()
        self._release_leases()

    @staticmethod
    def _release_leases():
        # Off the player's callback thread: releasing posts to Apple, and a
        # slow network must not hang Kodi when a video closes.
        threading.Thread(target=release_leases, daemon=True).start()


def main():
    proxy = LicenseProxy()
    try:
        proxy.start()
    except Exception as exc:
        kodiutils.log_error("Failed to start licence proxy: %s" % exc)
        return

    history = WatchHistory()
    seeker = KeyPlaySeeker()
    player = Player(history, seeker)

    # One second, not five: catching up hops between short clips, so the
    # position has to be checked often enough to jump at the right moment.
    monitor = xbmc.Monitor()
    while not monitor.abortRequested():
        history.tick(player)
        seeker.tick(player)
        player.skip.tick(player)
        player.preroll_tick()
        player.section_tick()
        if monitor.waitForAbort(1):
            break
    # First: Kodi's exit waits for the threads still fetching subtitle tracks
    player.subs.stop()
    history.stop()
    # Kodi is quitting: a stream still playing gets no onPlayBackStopped whose
    # background release can finish, so release synchronously here with a short
    # timeout, which frees a live session left open when the app is closed.
    release_leases(timeout=4)
    proxy.stop()
    kodiutils.log("License proxy stopped")


if __name__ == "__main__":
    main()
