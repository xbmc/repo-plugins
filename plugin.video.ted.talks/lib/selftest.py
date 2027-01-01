"""The test of the connection (Settings > Test connection): does the add-on
work here, with these settings?

It uses the add-on's own API functions and changes nothing (no account, no
watch history). The report holds counts, HTTP codes and the type names of
errors only: no talk titles, no speakers, no addresses. The full errors go to
Kodi's log. No dialogs here.

When chosen (default.py asks first), it also plays that talk muted for a
few seconds through the add-on's own play route, marked as the test
(PLAY_PROPERTY): the route then plays the original language without asking
which dubbed version, and never hands the talk to the YouTube add-on (the
test plays a talk TED streams itself). TED has no account or watch history
here and the add-on reports nothing; a few seconds leave no Kodi resume
point or watched mark."""

import platform
import time

import requests
import xbmc
import xbmcaddon
import xbmcgui

from lib import kodiutils as ku
from lib.api import Ted, kind, pick_streams

ADDON_ID = "plugin.video.ted.talks"
CERTIFI_NEEDED = "2026.11.20"   # addon.xml's script.module.certifi
TALKS_TO_TRY = 5                # newest talks looked at for one TED itself streams


class Canceled(Exception):
    pass


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


PLAY_PROPERTY = ADDON_ID + ".selftest_play"   # on the Home window while the test plays
START_WAIT = 30         # seconds for the test play to start
PLAY_SECONDS = 4        # seconds it has to move on
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = "plugin://plugin.video.ted.talks/?action=play&slug=%s&selftest=1"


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
    report.note("TED Talks %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s (used: %s), requests %s" % (
        version_of("inputstream.adaptive"), "yes" if ku.get_setting_bool("use_isa", True) else "no",
        version_of("script.module.requests")))
    report.note("certifi %s (needs %s), YouTube %s" % (version_of("script.module.certifi"), CERTIFI_NEEDED,
                                                       version_of("plugin.video.youtube")))
    report.note("Widevine: not needed (clear HLS and MP4)")
    report.note("")
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    lang = (xbmc.getLanguage(xbmc.ISO_639_1) or "en").lower() if ku.get_setting_bool("own_language") else "en"
    api = Ted(log=log, language=lang)
    play_url = None
    try:
        talks = report.step("Newest talks", lambda: check_newest(api))
        report.step("Topics", lambda: check_topics(api))
        if talks:
            found = report.step("Talk details", lambda: check_details(api, talks))
            if found and report.step("Talk stream", lambda: check_stream(api, found[1])):
                play_url = PLAY_URL % found[0]
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif play_url:
            hls, mp4 = pick_streams(found[1])
            how = ("HLS, InputStream Adaptive" if ku.get_setting_bool("use_isa", True) and hls
                   else "%s, Kodi's player" % ("MP4" if mp4 else "HLS"))
            report.step("Playback", lambda: check_playback(play_url, "video", how, canceled))
        else:
            report.note("--  Playback: not tested (no talk stream)")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed
                else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_newest(api):
    talks, cursor = api.newest()
    talks = [t for t in talks if t.get("slug")]
    if not talks:
        raise RuntimeError("no talks")
    return talks, "%d on the first page%s" % (len(talks), ", more pages" if cursor else "")


def check_topics(api):
    topics = api.topics()
    if not topics:
        raise RuntimeError("no topics")
    return topics, "%d topics" % len(topics)


def check_details(api, talks):
    """(slug, player data) of the first talk TED streams itself (the newest
    can be on YouTube only until TED's own copy is ready), and with picture
    (an audio-only podcast is skipped: the test play waits for video)."""
    youtube = audio = 0
    for talk in talks[:TALKS_TO_TRY]:
        if "audio only" in kind(talk).lower():
            audio += 1
            continue
        player = api.player(talk["slug"])
        hls, mp4 = pick_streams(player)
        if hls or mp4:
            skipped = ["%d on YouTube only" % youtube] if youtube else []
            skipped += ["%d audio only" % audio] if audio else []
            return (talk["slug"], player), "player data arrives%s" % (
                ", %s skipped" % ", ".join(skipped) if skipped else "")
        youtube += 1
    raise RuntimeError("none of the newest %d talks has a TED stream" % min(len(talks), TALKS_TO_TRY))


def check_stream(api, player):
    """The address play() would hand Kodi, and one GET of it; not played."""
    hls, mp4 = pick_streams(player)
    use_hls = ku.get_setting_bool("use_isa", True) and hls
    url = hls if use_hls else (mp4 or hls)
    r = api.s.get(url, timeout=20, stream=True)
    try:
        if r.status_code != 200:
            raise requests.HTTPError("stream", response=r)
        if url == mp4:
            return True, "MP4, %d" % r.status_code
        body = r.text
    finally:
        r.close()
    if not body.startswith("#EXTM3U"):
        raise RuntimeError("the answer is not an HLS playlist")
    return True, "HLS %s, %d" % ("master" if "#EXT-X-STREAM-INF" in body else "playlist", r.status_code)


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
