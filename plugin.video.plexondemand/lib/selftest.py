"""Settings > Test connection: does the add-on work here, with this login?

Uses the add-on's own API classes, changes nothing on the account (no
progress, watchlist or rating calls, no new sign-in): the manifests are only
asked for once. Only when chosen (asked first, default.py) it also plays the
title muted for a few seconds through the add-on's own play route; that play
is marked as a test (kodiutils.SELFTEST_PLAY), so service.py reports nothing
to Plex (no timeline, no scrobble) and starts no next episode. The report holds counts, HTTP codes and
error types only, no titles, channel names, account names, tokens or
addresses; the full errors go to Kodi's log. No dialogs here.
"""

import platform
import time

import xbmc
import xbmcaddon
import xbmcgui

ADDON_ID = "plugin.video.plexondemand"
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = "plugin://plugin.video.plexondemand/?action=play&rk=%s&selftest=1"
START_WAIT = 30     # seconds for the play route to resolve and the picture to start
PLAY_SECONDS = 4    # of picture, moving on
GUIDE_CHANNELS = 8          # enough to use the worker threads, quick enough to wait for
GUIDE_HOURS = 3


class Canceled(Exception):
    pass


class Problem(RuntimeError):
    """A failure with a short, fixed reason that is safe to show."""


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


def _detail(exc):
    """What the log may hold of an error: the test's own text, or the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    if isinstance(exc, Problem):
        return str(exc)
    return getattr(getattr(exc, "response", None), "status_code", None) or ""


class Report(object):

    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or None when it failed."""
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
        except Exception as exc:
            # An error's own text can hold addresses and tokens: neither shown nor logged
            xbmc.log("[%s] test, %s: %s %s" % (ADDON_ID, name, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)
            self.failed += 1
            # A Problem's reason is a fixed text; anything else shows its type only
            reason = str(exc) if isinstance(exc, Problem) else type(exc).__name__
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, reason))
            return None
        spent = time.monotonic() - start
        self.lines.append("[COLOR limegreen]OK[/COLOR]  %s: %s (%.1f s)" % (name, text, spent))
        return result


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo("version")
    except RuntimeError:
        return "not installed"


def run(on_step, with_playback=False):
    """Returns (number of failures, text). on_step(name) shows the progress, it
    returns False to stop. with_playback: also play the title for a few seconds."""
    report = Report(on_step)
    report.note("Plex On Demand %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, Widevine: needed for DRM titles" % version_of("inputstream.adaptive"))
    report.note("IPTV Manager %s" % version_of("service.iptv.manager"))
    report.note("")
    try:
        api = report.step("Login", check_login)
        meta = stream = None
        if api:
            rows = report.step("Home rows", lambda: check_rows(api))
            if rows:
                items = report.step("Titles in a row", lambda: check_row(api, rows))
                if items:
                    meta = report.step("Details", lambda: check_details(api, items))
                    if meta:
                        stream = report.step("Stream address", lambda: check_stream(api, meta))
            # Not after a failed login: a refused token would be dropped by the first Live TV call
            live = report.step("Live TV channels", check_channels)
            if live:
                live_api, channels = live
                report.step("Live TV stream address", lambda: check_live_stream(live_api, channels[0]))
                report.step("TV guide", lambda: check_guide(live_api, channels))
        # Last: it plays the title whose stream address answered
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif stream:
            report.step("Playback", lambda: check_playback(meta))
        else:
            report.note("--  Playback: not tested (no stream address)")
    except Canceled:
        report.note("Canceled")
        canceled = True
    else:
        canceled = False
    report.note("")
    if report.failed:
        report.note("%d failed, the log of Kodi has the details" % report.failed)
    elif not canceled:
        report.note("No problem found")
    return report.failed, "\n".join(report.lines)


# ---------------------------------------------------------------- steps

def check_login():
    from .api import PlexVodApi
    api = PlexVodApi()
    if api.auth.signed_in():
        # Read-only: asks plex.tv whether the saved token is still accepted
        import requests
        try:
            api.auth.account(api.auth.token())
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", 0)
            raise Problem("the saved sign-in is refused (HTTP %s), sign in again" % status)
        return api, "signed in"
    if not api.auth.token():
        raise Problem("no anonymous token")
    return api, "not signed in, anonymous"


def check_rows(api):
    rows = api.hubs()
    if not rows:
        raise Problem("no home rows")
    return rows, "%d rows" % len(rows)


def check_row(api, rows):
    """The first row with titles in it (a few rows can be empty on a given day)."""
    for row in rows[:5]:
        items, _total = api.hub_items(row["key"])
        if items:
            return items, "%d titles" % len(items)
    raise Problem("the first rows are empty")


def check_details(api, items):
    """Full details of one playable title: a movie, or else a show's first episode."""
    from . import playback
    movie = next((m for m in items if m.get("type") == "movie" and m.get("ratingKey")), None)
    if movie:
        meta, kind = api.metadata(movie["ratingKey"]), "movie"
    else:
        show = next((m for m in items if m.get("ratingKey")), None)
        if not show:
            raise Problem("no title with an id")
        seasons, _t = api.children(show["ratingKey"])
        if not seasons:
            raise Problem("a show without seasons")
        episodes, _t = api.children(seasons[0]["ratingKey"])
        if not episodes:
            raise Problem("a season without episodes")
        meta, kind = api.metadata(episodes[0]["ratingKey"]), "episode"
    _media, part, proto, drm = playback._pick(meta)
    if not part:
        raise Problem("no stream the add-on can play")
    return meta, "%s, %s%s" % (kind, "Widevine " if drm else "", proto.upper())


def _manifest_text(resp):
    head = resp.text[:200].lstrip()
    if head.startswith("#EXTM3U"):
        return "HLS manifest"
    if "<MPD" in head or head.startswith("<?xml"):
        return "DASH manifest"
    raise Problem("the answer is not a manifest")


def _get_manifest(api, url):
    """One GET of a manifest with the add-on's own headers, nothing is played."""
    resp = api.session.get(url, headers=api.headers(), timeout=20)
    if resp.status_code == 451:
        raise Problem("HTTP 451, Plex refuses this title from a VPN or proxy address")
    if resp.status_code >= 400:
        raise Problem("HTTP %d" % resp.status_code)
    return True, "%s, %d" % (_manifest_text(resp), resp.status_code)


def check_stream(api, meta):
    from . import playback
    _media, part, _proto, _drm = playback._pick(meta)
    return _get_manifest(api, playback._abs(api, part["key"]))


def _wait(monitor, seconds, done, on_step=None):
    """Polls done() every half second; returns its first true value, or None.
    Kodi stopping, or Cancel on the progress dialog, raises Canceled."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = done()
        if value:
            return value
        if monitor.waitForAbort(0.5) or (on_step and not on_step("Playback")):
            raise Canceled
    return None


def _moved_on(player):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing (a position can jump back as it starts)."""
    lowest = [None]

    def done():
        if not player.isPlayingVideo():
            return False
        try:
            now = player.getTime()
        except RuntimeError:
            return False
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(meta, on_step=None):
    """Plays the title muted for a few seconds through the add-on's own play
    route (default.play: playback.build and InputStream Adaptive), then stops
    it. The play is marked as a test, so nothing of it reaches Plex."""
    from . import kodiutils, playback
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("skipped, Kodi is playing something")
    _media, _part, proto, drm = playback._pick(meta)
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(10000)
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    home.setProperty(kodiutils.SELFTEST_PLAY, "1")
    try:
        url = PLAY_URL % meta["ratingKey"]
        # A typed item: Kodi 22 refuses an untyped one
        item = xbmcgui.ListItem(path=url, offscreen=True)
        item.getVideoInfoTag().setMediaType("episode" if meta.get("type") == "episode" else "movie")
        item.setProperty("IsPlayable", "true")
        player.play(url, item)
        if not _wait(monitor, START_WAIT, player.isPlayingVideo, on_step):
            raise Problem("did not start within %d s" % START_WAIT)
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player), on_step):
            raise Problem("started, but the position did not move on")
    finally:
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        home.clearProperty(kodiutils.SELFTEST_PLAY)
        if not muted:
            xbmc.executebuiltin("Mute")
    return True, "played %d s (%s%s, InputStream Adaptive)" % (
        PLAY_SECONDS, "Widevine " if drm else "", proto.upper())


def check_channels():
    from .live import ALL, LiveApi
    api = LiveApi()
    channels = api.channels(ALL)
    if not channels:
        raise Problem("no channels")
    groups = len(api.filters())
    return (api, channels), "%d channels, %d groups" % (len(channels), groups)


def check_live_stream(api, channel):
    return _get_manifest(api, api.stream_url(channel["id"]))


def check_guide(api, channels):
    """The guide the way IPTV Manager gets it: in worker threads."""
    from . import iptv
    some = [c for c in channels if c.get("gridKey")][:GUIDE_CHANNELS]
    if not some:
        raise Problem("no channel has a guide key")
    guide = iptv.epg(api, some, hours=GUIDE_HOURS)["epg"]
    with_programmes = sum(1 for progs in guide.values() if progs)
    programmes = sum(len(progs) for progs in guide.values())
    if not programmes:
        raise Problem("no programmes")
    return True, "%d of %d channels have programmes, %d programmes in %d hours" % (
        with_programmes, len(some), programmes, GUIDE_HOURS)
