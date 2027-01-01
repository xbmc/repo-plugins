"""The test of the connection (Settings > Test connection): does the add-on
work here, with these settings?

It uses the add-on's own API functions and changes nothing. It is kept light
(one page of videos, one video, the live channels: no long lists). The report
holds counts, HTTP codes and the type names of errors only: no titles, no
addresses. The full errors go to Kodi's log. No dialogs here.

When chosen (default.py asks first), it also plays that one video muted for
a few seconds through the add-on's own play route -- kept light too: the
video already looked up, not the live channel as well, and only local
objects that go when the test ends. NASA+ has no account or watch history
and the add-on reports nothing, so there is nothing to keep from being
saved; the play is still marked as the test (PLAY_PROPERTY), and a few
seconds leave no Kodi resume point or watched mark."""

import platform
import time

import requests
import xbmc
import xbmcaddon
import xbmcgui

from lib import kodiutils as ku
from lib.api import CHANNEL_TITLE, NasaPlus

ADDON_ID = "plugin.video.nasa"


class Canceled(Exception):
    pass


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


PLAY_PROPERTY = ADDON_ID + ".selftest_play"   # on the Home window while the test plays
START_WAIT = 30         # seconds for the test play to start
PLAY_SECONDS = 4        # seconds it has to move on
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = "plugin://plugin.video.nasa/?action=play&id=%s&selftest=1"


def reason(exc):
    """What the report says about a failure: our own short reasons, an HTTP
    code, or the type of the error."""
    if type(exc) is RuntimeError:
        return "%s" % exc
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return "%s %s" % (type(exc).__name__, code) if code else type(exc).__name__


def _detail(exc):
    """What the log may hold of an error: the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    return getattr(getattr(exc, "response", None), "status_code", None) or ""


class Report(object):
    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or
        None when it failed."""
        if not self.on_step(name):
            raise Canceled
        start = time.monotonic()
        try:
            result, text = function()
        except Canceled:
            raise
        except Skipped as exc:
            self.lines.append("--  %s: %s" % (name, exc))
            return None
        except Exception as exc:  # noqa: BLE001  every failure is a line of the report
            # An error's own text can hold addresses and tokens: neither shown nor logged.
            xbmc.log("[%s] test, %s: %s %s" % (ADDON_ID, name, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)
            self.failed += 1
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, reason(exc)))
            return None
        spent = time.monotonic() - start
        self.lines.append("[COLOR limegreen]OK[/COLOR]  %s: %s (%.1f s)" % (name, text, spent))
        return result


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo("version")
    except RuntimeError:
        return "not installed"


def run(on_step, with_playback=False, canceled=None):
    """Returns (number of failures, text). on_step(name) shows the
    progress; it returns False to stop. with_playback: also play a title
    muted for a few seconds (asked first, in default.py); canceled() is the
    progress dialog's Cancel, checked while it plays."""
    report = Report(on_step)
    report.note("NASA+ %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s (used: %s), requests %s" % (
        version_of("inputstream.adaptive"), "yes" if ku.get_setting_bool("use_isa", False) else "no",
        version_of("script.module.requests")))
    report.note("Widevine: not needed (clear HLS)")
    report.note("")
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    api = NasaPlus(log=log)
    play_url = None
    try:
        videos = report.step("Videos", lambda: check_videos(api))
        if videos:
            video = report.step("Video details", lambda: check_details(api, videos[0]))
            if video and report.step("Video stream", lambda: check_stream(api, video["meta"]["video-url"])):
                play_url = PLAY_URL % videos[0]["id"]
        channels = report.step("Live channels", lambda: check_live(api))
        if channels:
            report.step("Live stream", lambda: check_stream(api, channels[0]["url"]))
        report.step("Scheduled events", lambda: check_events(api))
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif play_url:
            how = "HLS, %s" % ("InputStream Adaptive" if ku.get_setting_bool("use_isa", False) else "Kodi's player")
            report.step("Playback", lambda: check_playback(play_url, "video", how, canceled))
        else:
            report.note("--  Playback: not tested (no video stream)")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed
                else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_videos(api):
    items, more = api.videos(1)                 # one page only
    if not items:
        raise RuntimeError("no videos")
    return items, "%d on the first page%s" % (len(items), ", more pages" if more else "")


def check_details(api, video):
    v = api.video(video["id"])
    if not (v.get("meta") or {}).get("video-url"):
        raise RuntimeError("no video address in the details")
    return v, "details arrive"


def check_stream(api, url):
    """The address the add-on hands Kodi (one variant, Maximum quality
    setting) and one GET of it; not played."""
    heights = (0, 1080, 720, 480)
    url = api.stream_url(url, heights[min(3, max(0, ku.get_setting_int("max_quality", 0)))])
    r = api.s.get(url, timeout=20)
    if r.status_code != 200:
        raise requests.HTTPError("playlist", response=r)
    if not r.text.startswith("#EXTM3U"):
        raise RuntimeError("the answer is not an HLS playlist")
    return True, "HLS %s, %d" % ("master" if "#EXT-X-STREAM-INF" in r.text else "playlist", r.status_code)


def check_live(api):
    channels = api.live()
    if not channels:
        raise RuntimeError("no live channels")
    if channels[0]["title"] != CHANNEL_TITLE:
        raise RuntimeError("the 24/7 channel is not listed")
    return channels, "the 24/7 channel and %d events on now" % (len(channels) - 1)


def check_events(api):
    # None scheduled is a normal answer: count only
    return True, "%d coming up" % len(api.events())


# -- playback (only when chosen) ----------------------------------------------

def _wait(monitor, seconds, done, canceled=None):
    """Polls done() every half second; returns its first true value, or
    None. Kodi closing, or the progress dialog's Cancel, ends it."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = done()
        if value:
            return value
        if monitor.waitForAbort(0.5) or (canceled is not None and canceled()):
            raise Canceled
    return None


def _position(player):
    try:
        return player.getTime()
    except RuntimeError:        # not playing (any more)
        return None


def _moved_on(player, playing):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing (Kodi can report a position ahead of
    where playback then starts)."""
    lowest = [None]

    def done():
        if not playing():
            return False
        now = _position(player)
        if now is None:
            return False
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(url, media_type, how, canceled=None):
    """Plays url (the add-on's own play route, as its list items do) muted
    for PLAY_SECONDS, then stops it. PLAY_PROPERTY is set on the Home window
    while it plays, so the play route knows it is the test (see default.py
    for what it skips then)."""
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("skipped, Kodi is playing something")
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(10000)
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    home.setProperty(PLAY_PROPERTY, "1")
    try:
        # A typed item: Kodi 22 refuses an untyped one ("ListItem type must
        # be audio or video type").
        item = xbmcgui.ListItem(path=url, offscreen=True)
        item.getVideoInfoTag().setMediaType(media_type)
        item.setProperty("IsPlayable", "true")
        player.play(url, item)
        del item
        if not _wait(monitor, START_WAIT, player.isPlayingVideo, canceled):
            raise RuntimeError("did not start within %d s" % START_WAIT)
        if not _wait(monitor, PLAY_SECONDS + 10, _moved_on(player, player.isPlayingVideo), canceled):
            raise RuntimeError("started, but the position did not move on")
    finally:
        if player.isPlaying():
            player.stop()
        try:
            _wait(monitor, 5, lambda: not player.isPlaying())
        except Canceled:
            pass
        home.clearProperty(PLAY_PROPERTY)
        if not muted:
            xbmc.executebuiltin("Mute")
    return True, "played %d s (%s)" % (PLAY_SECONDS, how)
