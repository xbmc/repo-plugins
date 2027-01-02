"""Settings > Test connection: does the add-on work here, with this account or as a guest?

Uses the add-on's own client (lib/api.py) and the saved sign-in. It changes
nothing: no list is created, renamed or changed, no position is reported (a
stream address is asked for and its manifest read once). Only when chosen
(asked first, default.py) it also plays the title muted for a few seconds
through the add-on's own play route; that play is marked as a test
(kodiutils.SELFTEST_PLAY), so the route sends no heartbeat, queues no next
episode and asks no resume question. The report holds counts, HTTP codes and error types only, no titles,
channel names, e-mail, tokens or addresses; the full errors go to Kodi's log.
No dialogs here.
"""

import platform
import time

import xbmc
import xbmcaddon
import xbmcgui

from .api import BadLogin, LoginRequired, NotEntitled

ADDON_ID = "plugin.video.shoutfactorytv"
LOCKED = ("DENIED", "GRANTED_ON_SUBSCRIPTION", "GRANTED_ON_PURCHASE")
GUIDE_HOURS = 3
SEARCH_WORD = "the"
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = "plugin://plugin.video.shoutfactorytv/?action=play&id=%s&selftest=1"
START_WAIT = 30     # seconds for the play route to resolve and the picture to start
PLAY_SECONDS = 4    # of picture, moving on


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


def run(on_step, api, with_playback=False):
    """api: the add-on's ShoutTV with the saved settings and state (the caller
    saves api.state afterwards, as every other action does).
    with_playback: also play the title for a few seconds.
    Returns (number of failures, text). on_step(name) shows the progress, it returns False to stop."""
    report = Report(on_step)
    report.note("Shout! TV %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, Widevine: not needed (clear HLS)" % version_of("inputstream.adaptive"))
    report.note("IPTV Manager %s" % version_of("service.iptv.manager"))
    report.note("")
    canceled = False
    video = stream = None
    try:
        # Needs no account: the web app's key and the search
        report.step("Service", lambda: check_service(api))
        report.step("Search", lambda: check_search(api))
        if report.step("Login", lambda: check_login(api)):
            rows = report.step("Home rows", lambda: check_rows(api))
            if rows:
                video = report.step("Details", lambda: check_details(api, rows))
                if video:
                    stream = report.step("Stream address", lambda: check_stream(api, video))
            channels = report.step("Live channels", lambda: check_channels(api))
            if channels:
                report.step("Live stream address", lambda: check_live_stream(api, channels))
            report.step("TV guide", lambda: check_guide(api))
        # Last: it plays the title whose stream address answered
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif stream:
            report.step("Playback", lambda: check_playback(video, on_step))
        else:
            report.note("--  Playback: not tested (no stream address)")
    except Canceled:
        report.note("Canceled")
        canceled = True
    report.note("")
    if report.failed:
        report.note("%d failed, the log of Kodi has the details" % report.failed)
    elif not canceled:
        report.note("No problem found")
    return report.failed, "\n".join(report.lines)


# ---------------------------------------------------------------- steps

def check_service(api):
    if not api.api_key():
        raise Problem("no API key from the web app")
    return True, "Shout! TV answers"


def check_search(api):
    items, _more = api.search(SEARCH_WORD)
    if not items:
        raise Problem("no search results")
    return True, "%d results" % len(items)


def check_login(api):
    try:
        api.ensure_login()          # the saved token, renewed only when it is old, as for any other page
    except BadLogin:
        raise Problem("Shout! TV refuses the e-mail or password in the settings")
    except LoginRequired:
        raise Problem("the login has ended, log in again in the settings")
    return True, "signed in" if api.signed_in() else "guest, no account"


def check_rows(api):
    rows = api.home()
    if not rows:
        raise Problem("no home rows")
    titles = sum(len(r["items"]) for r in rows)
    if not titles:
        raise Problem("the home rows are empty")
    return rows, "%d rows, %d titles" % (len(rows), titles)


def _open(api, level):
    """Whether what has this accessLevel plays here: for a guest not what needs an account."""
    return level not in LOCKED and (api.signed_in() or level != "GRANTED_ON_SIGN_IN")


def _free(api, items, kind):
    return next((i for i in items if i.get("type") == kind and i.get("id")
                 and _open(api, i.get("accessLevel"))), None)


def check_details(api, rows):
    """A show's seasons and episodes (or else a film from a row): returns the video to try."""
    items = [i for r in rows for i in r["items"]]
    show = _free(api, items, "VOD_SERIES")
    if show:
        _info, seasons = api.series(show["id"])
        if not seasons:
            raise Problem("a show without seasons")
        sid = seasons[0].get("id") or seasons[0].get("seasonId")
        _info, episodes, _more, _last = api.season(sid)
        episode = _free(api, episodes, "VOD") or (episodes[0] if episodes else None)
        if not episode:
            raise Problem("a season without episodes")
        return episode, "show: %d seasons, %d episodes in the first" % (len(seasons), len(episodes))
    film = _free(api, items, "VOD")
    if not film:
        raise Problem("no free show or film in the home rows")
    return film, "a film from a row"


def _get_manifest(api, url):
    """One GET of a manifest, nothing is played."""
    resp = api.s.get(url, timeout=20)
    if resp.status_code >= 400:
        raise Problem("HTTP %d" % resp.status_code)
    if not resp.text.lstrip().startswith("#EXTM3U"):
        raise Problem("the answer is not an HLS manifest")
    return True, "HLS manifest, %d" % resp.status_code


def check_stream(api, video):
    try:
        _info, url, subs, _markers = api.vod(video["id"])
    except NotEntitled:
        raise Problem("the title is not playable on this account" if api.signed_in() else "the title needs an account")
    done, text = _get_manifest(api, url)
    return done, "%s, %d subtitle languages" % (text, len(subs))


def check_channels(api):
    channels = api.channels()
    if not channels:
        raise Problem("no live channels")
    return channels, "%d channels" % len(channels)


def check_live_stream(api, channels):
    channel = next((c for c in channels if _open(api, c.get("access"))), channels[0])
    _info, url = api.live(channel["id"])
    return _get_manifest(api, url)


def check_guide(api):
    guide = api.guide(hours=GUIDE_HOURS)
    programmes = sum(len(p) for p in guide.values())
    if not programmes:
        raise Problem("no programmes")
    return True, "%d channels, %d programmes in %d hours" % (len(guide), programmes, GUIDE_HOURS)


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


def check_playback(video, on_step=None):
    """Plays the title muted for a few seconds through the add-on's own play
    route (default.py, action=play), then stops it. The play is marked as a
    test, so the route reports nothing to Shout! TV and queues nothing."""
    from . import kodiutils
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("skipped, Kodi is playing something")
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(10000)
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    home.setProperty(kodiutils.SELFTEST_PLAY, "1")
    try:
        url = PLAY_URL % video["id"]
        # A typed item: Kodi 22 refuses an untyped one
        item = xbmcgui.ListItem(path=url, offscreen=True)
        item.getVideoInfoTag().setMediaType("video")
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
    isa = "InputStream Adaptive" if kodiutils.get_setting_bool("use_isa", True) else "Kodi's own player"
    return True, "played %d s (HLS, %s)" % (PLAY_SECONDS, isa)
