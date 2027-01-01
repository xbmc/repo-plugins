"""The test of the connection (Settings > Test connection): does the add-on
work here, with these settings?

It uses the add-on's own API functions and changes nothing (no follows, no
listens registered, nothing saved). When chosen (the add-on asks first), it
also plays the station of the stream step for a few seconds, muted, through
the add-on's own play route; while it plays, the home window property
kodiutils.SELFTEST_PLAY is set, and the play route then registers no listen
with iHeart and hands nothing to the now-playing service or Lyrics View (see
default.play). The report holds counts, HTTP codes and
the type names of errors only: no station or podcast names, no e-mail, no
city, no addresses. The full errors go to Kodi's log. No dialogs here."""

import platform
import time

import xbmc
import xbmcaddon
import xbmcgui

from lib import iptv
from lib import kodiutils as ku
from lib.api import IHeart, stream_url

ADDON_ID = "plugin.audio.iheart"
PLAY_URL = "plugin://plugin.audio.iheart/?action=play&id=%s"   # default.url_for(action="play", id=...)
START_WAIT = 30     # seconds for the station to start playing
PLAY_SECONDS = 4    # of audio, from the lowest position seen
STOP_WAIT = 5


class Canceled(Exception):
    pass


class Problem(Exception):
    """A failure whose short text is the test's own wording (no private
    data): it is shown in the report as it is."""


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
            shown = str(exc) if isinstance(exc, Problem) else type(exc).__name__
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, shown))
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
    """Returns (number of failures, text). on_step(name) shows the
    progress; it returns False to stop. with_playback: also play the
    station of the stream step for a few seconds, muted (asked first)."""
    report = Report(on_step)
    report.note("iHeartRadio %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("Lyrics View %s, IPTV Manager %s" % (version_of("script.module.lyricsview"),
                                                       version_of("service.iptv.manager")))
    report.note("")
    # The saved session as the add-on keeps it; this test never saves it.
    api = IHeart(ku.read_json("state.json", {}) or {}, ku.get_setting("email"), ku.get_setting("password"))
    played = None   # (station, stream kind) for the playback step
    try:
        report.step("Login", lambda: check_login(api))
        market = report.step("Location", lambda: check_location(api))
        stations = report.step("Live stations", lambda: check_stations(api, market))
        if stations:
            station = report.step("Station details", lambda: check_station(api, stations[0]))
            if station:
                kind = report.step("Station stream", lambda: check_stream(api, station))
                if kind:
                    played = (station, kind)
                report.step("Station guide", lambda: check_guide(api, station))
        report.step("Genres", lambda: check_count(api.genres(), "genres"))
        categories = report.step("Podcast categories", lambda: check_count(api.podcast_categories(), "categories"))
        if categories:
            podcasts = report.step("Podcasts", lambda: check_count(api.podcast_category(categories[0]["id"]),
                                                                    "podcasts"))
            if podcasts:
                episodes = report.step("Episodes", lambda: check_count(api.episodes(podcasts[0]["id"])[0],
                                                                        "episodes"))
                if episodes:
                    report.step("Episode audio address", lambda: check_episode(api, episodes[0]))
        if not with_playback:
            report.note("--  Playback: not tested (not chosen)")
        elif played:
            report.step("Playback", lambda: check_playback(played[0], played[1], on_step))
        else:
            report.note("--  Playback: not tested (no station stream)")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_login(api):
    """The saved session, or the one the add-on makes (an anonymous one
    without an e-mail in settings); a followed-stations call proves iHeart
    accepts it."""
    api.ensure_session()
    follows = api.followed_station_ids()
    who = "signed in" if api.signed_in else "not signed in, anonymous"
    return True, "%s, %d followed stations" % (who, len(follows))


def check_location(api):
    """The city for Live radio near you: the one chosen in settings, else by
    internet address. Not placed is no failure: the add-on offers choosing
    a city then."""
    market = ku.get_setting("home_market")
    if market:
        return market, "city chosen in settings"
    nearby = api.markets(nearby=True)
    if nearby:
        return nearby[0]["marketId"], "found by internet address"
    return None, "not found by internet address, the add-on offers choosing a city"


def check_stations(api, market):
    """Live radio near you, else the stations of the first city of the
    list (By city), as when the user picks one."""
    if not market:
        cities = api.markets()
        if not cities:
            raise RuntimeError("no cities")
        market = cities[0]["marketId"]
    found, total = api.stations(market=market)
    if not found:
        raise RuntimeError("no stations")
    return found, "%d of %d stations" % (len(found), total)


def check_station(api, st):
    full = api.station(st["id"])
    streams = [k for k, v in (full.get("streams") or {}).items() if v]
    if not streams:
        raise RuntimeError("the station has no streams")
    return full, "%d stream addresses" % len(streams)


def check_stream(api, st):
    """The address play() would hand to Kodi, and its first bytes: an HLS
    playlist or audio. Not played."""
    url = stream_url(st, prefer_hls=ku.get_setting_bool("use_hls", False))
    if not url:
        raise RuntimeError("no stream address")
    r = api.s.get(url, stream=True, timeout=20, headers={"Accept": "*/*"})
    try:
        r.raise_for_status()
        head = next(r.iter_content(4096), b"")
        kind = r.headers.get("Content-Type", "").split(";")[0].strip()
    finally:
        r.close()
    if not head:
        raise RuntimeError("the stream sends nothing")
    if head.lstrip().startswith(b"#EXTM3U"):
        return "HLS", "HLS manifest, %d" % r.status_code
    if kind.startswith("audio/") or kind in ("application/octet-stream", "video/mp2t"):
        return "direct stream", "%s audio, %d" % (kind or "unknown", r.status_code)
    raise RuntimeError("not audio: %s" % (kind or "no type"))


def check_guide(api, st):
    """What IPTV Manager's guide shows for the station (programmes from its
    song history; talk stations have none)."""
    now = int(time.time())
    start, stop = (now // 86400 - 1) * 86400, (now // 86400 + 1) * 86400
    songs = api.track_history(st["id"])
    programmes = iptv.station_guide(st, songs, start, stop)
    if not programmes:
        raise RuntimeError("no programmes")
    return True, "%d songs, %d programmes" % (len(songs), len(programmes))


def check_count(items, what):
    if not items:
        raise RuntimeError("no %s" % what)
    return items, "%d %s" % (len(items), what)


def check_episode(api, ep):
    e = api.episode(ep["id"])
    if not e.get("mediaUrl"):
        raise RuntimeError("no audio address")
    return True, "found"


def _wait(monitor, seconds, done, on_step=None):
    """Polls done() every half second; returns its first true value, or
    None. Kodi's exit, or Cancel in the progress dialog, stops it."""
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
    lowest it has been while playing (a live stream's clock moves on too)."""
    lowest = [None]

    def done():
        if not player.isPlayingAudio():
            return False
        try:
            now = player.getTime()
        except RuntimeError:
            return False
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(st, kind, on_step=None):
    """Plays the station muted for a few seconds through the add-on's own
    play route (what its list items play), then stops it. Not when Kodi is
    already playing something: that is not interrupted."""
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("skipped, Kodi is playing something")
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(10000)
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    home.setProperty(ku.SELFTEST_PLAY, "1")
    url = PLAY_URL % st["id"]
    try:
        # A typed item: Kodi 22 refuses an untyped one ("ListItem type must
        # be audio or video type").
        item = xbmcgui.ListItem(path=url, offscreen=True)
        item.getMusicInfoTag().setMediaType("song")
        item.setProperty("IsPlayable", "true")
        player.play(url, item)
        if not _wait(monitor, START_WAIT, player.isPlayingAudio, on_step):
            raise Problem("did not start within %d s" % START_WAIT)
        if not _wait(monitor, START_WAIT, _moved_on(player), on_step):
            raise Problem("started, but the position did not move on")
    finally:
        if player.isPlaying():
            player.stop()
        try:
            _wait(monitor, STOP_WAIT, lambda: not player.isPlaying())
        except Canceled:
            pass
        home.clearProperty(ku.SELFTEST_PLAY)
        if not muted:
            xbmc.executebuiltin("Mute")
    return True, "played %d s (%s)" % (PLAY_SECONDS, kind)
