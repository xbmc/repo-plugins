"""Background service: give the stream slot back when playback stops.

Friendly TV counts concurrent streams per account and a slot stays taken
until something posts its poll key to ``stream/session/end``. The plugin
process exits as soon as it hands a url to Kodi, so it cannot be the thing
that does that -- it is already gone by the time the viewer stops watching.
This is.

Without it an account locks itself out of its own subscription after a few
plays, with "you are watching on too many devices" and no device actually
watching.
"""

import time

import xbmc

from lib import api, auth, hosts, kodiutils, parse, playback, progress

# Kodi's exit waits for a request this service still has running: short limits
# here. The plugin runs on its own and keeps the longer ones.
api.TIMEOUT = auth.TIMEOUT = hosts.TIMEOUT = 5

# How long to let the player settle before believing its clock,
# and how many times to look. Kept short: this is a log line, and
# nothing else waits on it.
WHERE_TRIES = 5
WHERE_WAIT = 1

# How long after it is written a stream context can still be the play that
# is starting. The gap it has to cover is the plugin handing Kodi a url and
# Kodi having the stream open: about two and a half seconds on the hardware
# this was tested on, DRM and manifest included. Generous by a wide margin,
# and the point is only to be far shorter than "some later video".
ADOPT_WINDOW = 120

# How far short of the end a play may stop and still count as having
# finished. onPlayBackEnded is also what Kodi reports when a stream simply
# stops -- a manifest that runs out, a dropped connection -- and jumping to
# the next episode because this one broke is worse than not jumping at all.
NEAR_END_MS = 120000

# How often to look for a slot left behind by a play that failed. The tick
# itself runs every two seconds, and reading the file that often for the
# whole of an idle Kodi session would be work for nothing: a leftover slot
# is not urgent, only eventual.
REAP_EVERY = 30


class Player(xbmc.Player):
    """The playing player, and whether the last play reached its end.

    Kodi gives "it finished" and "the viewer stopped it" as two different
    callbacks, and nothing a Monitor polls can tell them apart afterwards --
    both simply leave isPlayingVideo() false. Autoplay has to know which it
    was: starting the next episode because someone pressed stop is the one
    behaviour that would make the feature worth turning off.
    """

    def __init__(self):
        super(Player, self).__init__()
        self.ended = False

    def onAVStarted(self):
        self.ended = False

    def onPlayBackEnded(self):
        self.ended = True

    def onPlayBackStopped(self):
        self.ended = False

    def onPlayBackError(self):
        self.ended = False


class Service(xbmc.Monitor):
    def __init__(self):
        super(Service, self).__init__()
        self._playing_key = ""
        self._reporter = None
        self._paused = False
        self._last_position = None
        self._next_report = 0.0
        self._next_poll = 0.0
        self._poll_every = 0.0
        self._context = {}
        self._declined = ""
        # Tracked here rather than in the reporter: autoplay needs it even
        # when progress reporting is switched off.
        self._last_seen = (None, 0)
        self._next_reap = 0.0

    def run(self):
        kodiutils.log("service starting; %s" % kodiutils.platform())
        player = Player()
        while not self.abortRequested():
            try:
                self._tick(player)
            except Exception as exc:
                # A raise here would end the service for the rest of the
                # Kodi session, and with it every future slot release.
                kodiutils.log_error("service tick failed: %s" % exc)
            if self.waitForAbort(2):
                break
        # Kodi closing mid-stream still leaves a slot held. Nothing follows
        # it: the player is going away, and PlayMedia into a closing Kodi is
        # at best ignored.
        self._release()
        kodiutils.log("service stopping")

    def _tick(self, player):
        if not player.isPlayingVideo():
            if self._playing_key:
                self._release(player)
            else:
                self._reap_orphan()
            return

        # Re-read every tick rather than only when nothing is held. Zapping
        # straight from one title to another never stops the player, so a
        # stop event is not what announces the second play -- this file
        # changing is.
        context = kodiutils.read_json(playback.CONTEXT_FILE, default={}) or {}
        key = context.get("poll_key") or ""

        if key and key != self._playing_key and self._adoptable(player,
                                                                context):
            if self._playing_key:
                # The previous play's slot is still taken: nothing released
                # it, because the player never stopped. Give it back before
                # taking this one, or the account pays for both and locks
                # itself out with "too many devices".
                kodiutils.log("a new play began while a slot was still held; "
                              "giving the old one back first")
                self._release()
            self._adopt(player, context)
            return

        if self._playing_key:
            seen = self._clock(player)
            if seen[0] is not None:
                self._last_seen = seen
            self._keep_alive()
            self._follow(player)

    def _adopt(self, player, context):
        """Start following the play this context describes."""
        self._playing_key = context.get("poll_key") or ""
        self._context = context
        self._declined = ""
        self._last_seen = (None, 0)
        kodiutils.log("holding a stream slot for %s"
                      % (context.get("path") or "?"))
        self._begin_polling(context)
        self._begin_reporting(context)
        self._report_position(player, context)

    def _adoptable(self, player, context):
        """Is this context describing the video that is playing right now?

        Two things have to hold, because the file alone cannot say. It is
        written before Kodi opens the stream and only deleted when a slot is
        given back, so a play that failed in between leaves one behind -- and
        adopting that on the next video of any kind is how progress for the
        wrong title got reported, and how an unrelated local file came to be
        followed by a Friendly TV episode.
        """
        mine = _mine(player)
        if mine is False:
            why = "the player is not playing this addon"
        else:
            age = time.time() - _float(context.get("written_at"))
            why = ("written %ds ago, too long before this video to be its own"
                   % age) if age > ADOPT_WINDOW else ""
        if not why:
            return True
        # Once per leftover, not once every two seconds.
        key = context.get("poll_key") or ""
        if self._declined != key:
            self._declined = key
            kodiutils.log("not adopting the slot noted for %s: %s"
                          % (context.get("path") or "?", why))
        return False

    def _reap_orphan(self):
        """Give back a slot a play took but never used.

        ``page/stream`` establishes the session before Kodi opens the stream,
        so a play that dies in between -- a Widevine failure, a manifest Kodi
        will not parse -- leaves the slot held with nothing left running to
        release it, and the account keeps paying for it until the backend
        reaps it. Only done while no video is playing, so there is no play
        this can take down, and only once the file is too old to be a play
        that is still starting up.
        """
        now = time.time()
        if now < self._next_reap:
            return
        self._next_reap = now + REAP_EVERY
        context = kodiutils.read_json(playback.CONTEXT_FILE, default={}) or {}
        key = context.get("poll_key") or ""
        if not key:
            return
        age = now - _float(context.get("written_at"))
        if age <= ADOPT_WINDOW:
            return
        kodiutils.log("releasing a slot left behind by %s (noted %ds ago, "
                      "nothing playing)" % (context.get("path") or "?", age))
        try:
            api.Api().end_session(key)
        except (api.ApiError, auth.AuthError) as exc:
            kodiutils.log("could not release the abandoned slot: %s" % exc)
        # Deleted either way: a slot the service cannot end is one it must
        # stop trying to end, or this runs every two seconds forever.
        kodiutils.delete_file(playback.CONTEXT_FILE)

    # -- what comes next ----------------------------------------------------

    def _play_next(self, context):
        """Start whatever the service says follows this, if anything.

        The web player asks the same question during playback, naming what
        is playing:

            GET /service/api/v2/next/videos?path=<playing path>&count=1

        so the next episode is the service's answer rather than something
        worked out from season listings and S/E numbers -- which matters for
        an episode reached from the guide or a recording, where there is no
        series page to walk.

        Live is excluded: a channel does not end, and the one time it looks
        like it has is when something went wrong.
        """
        path = (context or {}).get("path") or ""
        if not path or context.get("is_live"):
            return
        if not kodiutils.get_setting_bool("autoplay_next", True):
            return

        # Kodi reports a stream that broke the same way it reports one that
        # finished, so "it ended" is not on its own enough. Where the player
        # said how far it got, playback has to have reached the end for this
        # to be an episode finishing rather than a stream failing. Where it
        # would not say, the benefit of the doubt: _clock answers None for an
        # answer it cannot trust, and a multi-period manifest often does.
        where, total = self._last_seen
        if where is not None and total > 0 and total - where > NEAR_END_MS:
            kodiutils.log("not playing anything after %s: it stopped %s "
                          "short of the end, which is a stream that failed "
                          "rather than one that finished"
                          % (path, _hms((total - where) / 1000.0)))
            return

        # A Kodi playlist has its own idea of what comes next, and PlayMedia
        # would talk over it.
        try:
            queued = xbmc.PlayList(xbmc.PLAYLIST_VIDEO).size()
        except Exception:
            queued = 0
        if queued > 1:
            kodiutils.log("not playing anything after %s: Kodi has %d items "
                          "queued and picks the next one itself"
                          % (path, queued))
            return
        client = api.Api()
        try:
            cards = client.next_videos(path, count=1)
        except (api.ApiError, auth.AuthError) as exc:
            kodiutils.log("could not ask what follows %s: %s" % (path, exc))
            return
        if not cards:
            kodiutils.log("nothing follows %s" % path)
            return

        item = parse.card(cards[0], client)
        nxt = item.get("path") or ""
        if not nxt or not item.get("playable"):
            kodiutils.log("what follows %s is not playable: %r"
                          % (path, nxt or "no path"))
            return
        label = item.get("episode_title") or item.get("title") or ""
        kodiutils.log("playing next: %s (%s)" % (label or "?", nxt))
        xbmc.executebuiltin("PlayMedia(%s)" % kodiutils.play_url(nxt, label))

    # -- keeping the slot alive ---------------------------------------------

    def _begin_polling(self, context):
        """Start the keepalive clock for the play that has just begun.

        The stream response carries its own cadence in
        ``sessionInfo.pollIntervalInMillis``; the captured value is 180000,
        and the web player polls on exactly that. It is read from the
        context rather than hard-coded, so a stream that asks for a
        different rate gets it.
        """
        interval = int(context.get("poll_interval_ms") or 0) / 1000.0
        self._poll_every = interval if interval > 0 else 0.0
        # The web player's first poll comes one interval in, not at once:
        # the stream request has just established the session.
        self._next_poll = time.time() + self._poll_every if self._poll_every else 0.0
        if not self._poll_every:
            kodiutils.log("no poll interval for this stream; not polling")

    def _keep_alive(self):
        """Post the poll key when its interval is up. Never raises."""
        if not self._poll_every or not self._playing_key:
            return
        now = time.time()
        if now < self._next_poll:
            return
        self._next_poll = now + self._poll_every
        try:
            said = api.Api().poll_session(self._playing_key)
        except (api.ApiError, auth.AuthError) as exc:
            # Nothing to do about it: the stream is already playing, and the
            # service has no way to renew a slot the backend has reclaimed.
            # Said out loud because it is the first thing to look at if a
            # long play dies partway through.
            kodiutils.log("stream keepalive refused: %s" % exc)
            return
        kodiutils.log("stream keepalive: %s" % (said or "no message"))

    # -- reporting progress ------------------------------------------------

    def _begin_reporting(self, context):
        """Open a reporting session for the play that has just started."""
        self._reporter = None
        self._paused = False
        self._last_position = None
        self._next_report = 0.0
        if not progress.enabled():
            return
        try:
            reporter = progress.Reporter(context)
        except Exception as exc:
            kodiutils.log("could not start progress reporting: %s" % exc)
            return
        if not reporter.usable:
            kodiutils.log("nothing to report progress against for %s "
                          "(no analytics id or no user id)"
                          % (context.get("path") or "?"))
            return
        self._reporter = reporter
        reporter.send(progress.EV_START, state="idle")
        reporter.send(progress.EV_BUFFERING, state="buffering")
        reporter.send(progress.EV_PLAYING, state="playing")

    def _follow(self, player):
        """Report pauses, resumes, and where playback has got to.

        Position is only reported once the running time can contain it, for
        the same reason `_report_position` waits: asked too early, a
        multi-period manifest answers with a number that is not a position.
        """
        if not self._reporter:
            return
        where, total = self._clock(player)
        if where is None:
            return
        self._last_position = where

        paused = _is_paused()
        if paused != self._paused:
            self._paused = paused
            self._reporter.send(
                progress.EV_PAUSED if paused else progress.EV_RESUMED,
                state="paused" if paused else "playing",
                position_ms=where, total_ms=total)
            self._next_report = time.time() + progress.POSITION_INTERVAL
            return

        if paused:
            return
        now = time.time()
        if now >= self._next_report:
            self._next_report = now + progress.POSITION_INTERVAL
            self._reporter.send(progress.EV_POSITION, state="playing",
                                position_ms=where, total_ms=total)

    def _end_reporting(self):
        """Playback stopped, and where it got to.

        The service's own stop event, captured by leaving a video with the
        back button: the player goes back to "idle" and reports the position
        it left off at.
        """
        reporter, self._reporter = self._reporter, None
        if not reporter or self._last_position is None:
            return
        reporter.send(progress.EV_STOPPED, state="idle",
                      position_ms=self._last_position)

    @staticmethod
    def _clock(player):
        """(position_ms, total_ms), or (None, 0) while the answer is nonsense."""
        try:
            where, total = player.getTime(), player.getTotalTime()
        except Exception:
            return None, 0
        if total <= 0 or not 0 <= where <= total:
            return None, 0
        return int(where * 1000), int(total * 1000)

    def _report_position(self, player, context):
        """Say where playback actually began, once it is under way.

        The addon can log what it *asked* for, but not what ISA did with it,
        and for a start-over those are exactly the thing in question: a live
        manifest opened at its window start looks identical, from the plugin
        side, to one opened at the live edge. The player knows. On a live
        stream the position is measured within the timeshift window, so a
        start-over that worked reads near zero and one that did not reads
        near the window's length.
        """
        # The slot is claimed the moment Kodi says it is playing video, which
        # is before the demuxer has settled: asked then, a multi-period DASH
        # answered getTime() with 384109 seconds, and the log read "playback
        # began at 106:41:49 of 0:50:03". So the answer is used only once it
        # is one the running time can contain.
        for attempt in range(WHERE_TRIES):
            if attempt and self.waitForAbort(WHERE_WAIT):
                return
            try:
                where, total = player.getTime(), player.getTotalTime()
            except Exception as exc:
                kodiutils.log("could not read the play position: %s" % exc)
                return
            if total > 0 and 0 <= where <= total:
                kodiutils.log("playback began at %s of %s%s"
                              % (_hms(where), _hms(total),
                                 "  (start over)" if context.get("from_start")
                                 else ""))
                return
        kodiutils.log("the player did not report a usable position "
                      "(%s of %s); not reporting one" % (where, total))

    def _release(self, player=None):
        self._end_reporting()
        self._poll_every = 0.0
        self._next_poll = 0.0
        context, self._context = self._context, {}
        key, self._playing_key = self._playing_key, ""
        if not key:
            return
        try:
            api.Api().end_session(key)
        except (api.ApiError, auth.AuthError) as exc:
            # Nothing to retry against: the session may already have been
            # reaped server-side, and a slot left behind times out on its own.
            kodiutils.log("could not release the stream slot: %s" % exc)
        # Only if the file still describes the play just released. Zapping
        # from one title to another leaves it describing the *new* play, and
        # deleting that one is what used to leak the second slot entirely:
        # the old key was ended, the new file was removed, and nothing was
        # left to tell the service the second slot was ever taken.
        noted = kodiutils.read_json(playback.CONTEXT_FILE, default={}) or {}
        if (noted.get("poll_key") or "") == key:
            kodiutils.delete_file(playback.CONTEXT_FILE)
        # Only now, with the slot given back, is it safe to start another:
        # the account's concurrent-stream count is what this service exists
        # to protect, and an autoplay that jumped the queue would spend the
        # very slot it is about to need.
        if player is not None and getattr(player, "ended", False):
            self._play_next(context)


def _mine(player):
    """Is Kodi playing this addon's own item?

    True, False, or None where Kodi does not say. A resolved plugin item can
    report either the plugin url it came from or the stream url it was
    resolved to, and the second is indistinguishable from any other stream,
    so "not ours" is only ever claimed for something positively different --
    a local file, or another addon's path. Guessing the other way would risk
    releasing the slot of a play that is still running.
    """
    try:
        playing = player.getPlayingFile() or ""
    except Exception:
        # Kodi raises if playback stopped between the check and this call.
        return None
    if not playing:
        return None
    if kodiutils.ADDON_ID in playing:
        return True
    if playing.startswith(("http://", "https://")):
        return None
    return False


def _float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_paused():
    try:
        return bool(xbmc.getCondVisibility("Player.Paused"))
    except Exception:
        return False


def _hms(seconds):
    seconds = int(seconds or 0)
    return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)


if __name__ == "__main__":
    Service().run()
