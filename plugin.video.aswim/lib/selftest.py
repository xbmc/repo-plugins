"""The test of the connection (Settings > Test connection): does the add-on
work here, with these settings?

It uses the add-on's own API functions and changes nothing: the saved state
(the TV-provider sign-in) is read, never saved, and only a FREE episode is
asked for, so no provider token is requested. The report holds counts, HTTP
codes and the type names of errors only: no show or episode names, no
provider, no addresses. The full errors go to Kodi's log. No dialogs here.

When chosen (default.py asks first), it also plays that free episode muted
for a few seconds through the add-on's own play route, marked as the test
(PLAY_PROPERTY) so the route asks for no provider token, signs nothing out
and saves no state while it plays."""

import copy
import platform
import time

import requests
import xbmc
import xbmcaddon
import xbmcgui

from lib import kodiutils as ku
from lib.api import AdultSwim, VideoGone
from lib.tve import Tve

ADDON_ID = "plugin.video.aswim"
STATE_FILE = "state.json"
SHOWS_TO_TRY = 15       # shows looked at for one with a free episode


class Canceled(Exception):
    pass


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


PLAY_PROPERTY = ADDON_ID + ".selftest_play"   # on the Home window while the test plays
START_WAIT = 30         # seconds for the test play to start
PLAY_SECONDS = 4        # seconds it has to move on
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = "plugin://plugin.video.aswim/?action=play&id=%s&selftest=1"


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
    report.note("Adult Swim %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s (used: %s), requests %s" % (
        version_of("inputstream.adaptive"), "yes" if ku.get_setting_bool("use_isa", True) else "no",
        version_of("script.module.requests")))
    report.note("Widevine: not needed (AES-128 HLS)")
    report.note("")
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    # A copy of the saved state: this test never saves it.
    api = AdultSwim(state=copy.deepcopy(ku.read_json(STATE_FILE, {}) or {}), log=log)
    play_url = None
    try:
        report.step("TV provider sign-in", lambda: check_signin(api))
        shows = report.step("Shows", lambda: check_shows(api))
        if shows:
            episodes = report.step("Free episodes", lambda: check_episodes(api, shows))
            if episodes:
                episode = report.step("Episode details", lambda: check_details(api, episodes))
                if episode and report.step("Episode stream", lambda: check_stream(api, episode)):
                    # The same FREE episode, through the play route its list
                    # item uses (never a locked one: no provider token)
                    play_url = PLAY_URL % episode["id"]
        streams = report.step("Live streams", lambda: check_live(api))
        if streams:
            report.step("Live stream address", lambda: check_live_stream(api, streams[0]))
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif play_url:
            how = "HLS, %s" % ("InputStream Adaptive" if ku.get_setting_bool("use_isa", True) else "Kodi's player")
            report.step("Playback", lambda: check_playback(play_url, "episode", how, canceled))
        else:
            report.note("--  Playback: not tested (no episode stream)")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed
                else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_signin(api):
    # Reads the saved sign-in only: no call to Adobe, no new token.
    tve = Tve(api.state, api.page_scripts, log=api.log)
    return tve.signed_in(), "signed in" if tve.signed_in() else "not signed in, free episodes only"


def check_shows(api):
    shows = api.shows()
    if not shows:
        raise RuntimeError("no shows")
    return shows, "%d shows" % len(shows)


def check_episodes(api, shows):
    """The free episodes of the first show that has some (free only, even
    when signed in: a locked one would ask for a provider token)."""
    for looked, show in enumerate(shows[:SHOWS_TO_TRY], 1):
        episodes = api.episodes(show["url"], free_only=True)
        if episodes:
            return episodes, "%d in one show (%d shows looked at)" % (len(episodes), looked)
    raise RuntimeError("no free episode in the first %d shows" % min(len(shows), SHOWS_TO_TRY))


def check_details(api, episodes):
    """The NGTV media of a free episode (one still listed but removed is
    skipped)."""
    gone = 0
    for episode in episodes[:3]:
        try:
            media = api.media(api.media_id(episode["id"]))
        except VideoGone:
            gone += 1
            continue
        variants = ((media.get("media") or {}).get("desktop") or {})
        if not variants:
            raise RuntimeError("no stream variants")
        return episode, "%d stream variants%s" % (len(variants), ", %d gone skipped" % gone if gone else "")
    raise RuntimeError("the episodes looked at are gone")


def check_stream(api, episode):
    # token_params=None: a free episode only, never a provider token.
    url, _media, headers = api.stream(episode["id"], None)
    return manifest(api.s, url, headers)


def check_live(api):
    streams = api.live_streams()
    if not streams:
        raise RuntimeError("no live streams")
    return streams, "%d streams" % len(streams)


def check_live_stream(api, stream):
    return manifest(api.s, api.live_url(stream["stream"]))


def manifest(session, url, headers=None):
    """One GET of a playlist, as the player would make it; not played."""
    r = session.get(url, headers=headers, timeout=20)
    if r.status_code != 200:
        raise requests.HTTPError("playlist", response=r)
    if not r.text.startswith("#EXTM3U"):
        raise RuntimeError("the answer is not an HLS playlist")
    return True, "HLS %s, %d" % ("master" if "#EXT-X-STREAM-INF" in r.text else "playlist", r.status_code)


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
