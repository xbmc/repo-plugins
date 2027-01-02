"""The test of the connection (Settings > Test connection).

Checks, with the add-on's own functions and the sign-in already saved, that
Apple Music answers here: the sign-in, the web token, the catalogue (charts,
search, a song's details), a song's stream address, and live radio with its
guide. Signed in, it also reads a page of your library, your playlists,
Recently Played and a song's lyrics, and plays a song muted for a few
seconds: the only way to test the Widevine licence, which only a playing
stream can ask for. The play is marked as a test, so it is not reported to
Apple (Recently Played, recommendations and Replay stay as they were), and no
Autoplay is queued. Nothing else is changed: no library or rating edits, no
renewed sign-in.

The report holds counts, HTTP codes and error type names only -- no titles,
names, e-mails, tokens or addresses -- so it can go into a bug report. The
full errors go to Kodi's log.
"""

import json
import platform
import re
import time
from urllib.parse import urlencode

import xbmc
import xbmcaddon
import xbmcgui

from . import kodiutils
from .api import Api, media_user_token
from .proxy import TEST_LICENCE

# The Reporter in service.py counts no play while this is set
TEST_PLAYING = "plugin.audio.applemusic.test.playing"
LICENCE_WAIT = 45   # seconds: resolving the song and its licence
PLAY_SECONDS = 2    # of sound, to show the licence decrypts
START_WAIT = 20     # seconds from the licence for the sound to start

ADDON_ID = "plugin.audio.applemusic"
FLAVOR = "28:ctrp256"   # default.FLAVOR, the AAC 256 asset a play uses
SEARCH_TERM = "love"   # any common word: the search has to find something


class Canceled(Exception):
    pass


class Problem(Exception):
    """A failure whose short text is the test's own, clean wording: it is
    shown in the report as it is."""


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


def _code(exc):
    """What the report shows for an error: our own text, else the error's
    type and the HTTP code when it has one (never Apple's message)."""
    if isinstance(exc, Problem):
        return str(exc)
    m = re.search(r"HTTP (\d{3})", str(exc))
    return "%s, HTTP %s" % (type(exc).__name__, m.group(1)) if m else type(exc).__name__


def _detail(exc):
    """What the log may hold of an error: the test's own text, or the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    if isinstance(exc, Problem):
        return str(exc)
    return getattr(getattr(exc, "response", None), "status_code", None) or ""


class Report:
    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or None when it failed"""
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
        except Exception as exc:  # pylint: disable=broad-except
            # An error's own text can hold addresses and tokens: neither shown nor logged
            xbmc.log("[%s] test, %s: %s %s" % (ADDON_ID, name, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)
            self.failed += 1
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, _code(exc)))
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
    """Returns (number of failures, text). on_step(name) shows the progress, it returns False to stop"""
    report = Report(on_step)
    report.note("Apple Music %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, InputStream Helper %s" % (
        version_of("inputstream.adaptive"), version_of("script.module.inputstreamhelper")))
    report.note("Widevine: needed for full tracks (not for previews)")
    report.note("")
    api = Api()
    # A refused user token would make the add-on sign in again on its own:
    # the test must not, so it reports the refusal instead.
    api.refresh_user_token = lambda: False
    try:
        signed_in = report.step("Sign-in", check_sign_in)
        if signed_in:
            # Full tracks and live radio cannot work with a refused token
            signed_in = report.step("Sign-in accepted", lambda: check_account(api))
        token = report.step("Web token", lambda: check_token(api))
        if token:
            songs = report.step("Charts", lambda: check_charts(api))
            report.step("Search", lambda: check_search(api))
            if signed_in:
                report.step("Your library", lambda: check_library(api))
                report.step("Your playlists", lambda: check_playlists(api))
                report.step("Recently Played", lambda: check_recent(api))
            if songs:
                if signed_in:
                    report.step("Lyrics", lambda: check_lyrics(api, songs))
                song = report.step("Details of a song", lambda: check_song(api, songs[0]))
                if song:
                    full = None
                    if signed_in:
                        full = report.step("Stream address (full track)", lambda: check_full_track(api, song))
                    report.step("Stream address (preview)", lambda: check_preview(api, song))
                    if full and with_playback:
                        report.step("Playback and licence", lambda: check_playback(song))
                    elif full:
                        # A play takes the account's stream: asked first
                        report.note("--  Playback and licence: not tested (not chosen)")
            stations = report.step("Live radio", lambda: check_radio(api))
            if stations:
                report.step("Radio guide", lambda: check_guide(api, stations))
                if signed_in:
                    report.step("Live radio stream", lambda: check_live(api, stations))
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed
                else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_sign_in():
    if not media_user_token():
        raise Problem("not signed in (sign in for full tracks; without it only 30-second previews play)")
    if kodiutils.get_setting("media_user_token", "").strip():
        source = "token in the settings"
    elif ((kodiutils.read_json("session.json", {}) or {}).get("tokens") or {}).get("media_user_token"):
        source = "this add-on's sign-in"
    else:
        source = "the Apple TV add-on's sign-in"
    return True, "signed in, %s" % source


def check_account(api):
    """The saved user token is still accepted: a read of the account's
    storefront (its value is not shown)."""
    data = api.get("/v1/me/storefront", user=True).get("data") or []
    if not data:
        raise Problem("no storefront in the answer")
    return True, "Apple accepts it"


def check_token(api):
    if not api.token():
        raise Problem("no developer token")
    return True, "found"


def check_charts(api):
    results = api.charts()
    songs = [s for chart in results.get("songs", []) for s in chart.get("data", [])]
    albums = sum(len(c.get("data", [])) for c in results.get("albums", []))
    if not songs:
        raise Problem("no songs in the charts")
    return songs, "%d songs, %d albums" % (len(songs), albums)


def check_search(api):
    results = api.search(SEARCH_TERM)
    counts = {k: len((v or {}).get("data", [])) for k, v in results.items()}
    if not sum(counts.values()):
        raise Problem("nothing found")
    return True, "%d results in %d kinds" % (sum(counts.values()), len(counts))


def check_song(api, song):
    res = api.song(song["id"])
    attrs = res.get("attributes") or {}
    if not attrs.get("name") or not attrs.get("durationInMillis"):
        raise Problem("no name or length in the answer")
    return res, "details arrive"


def _get_status(api, address, what):
    """One GET of an address, without reading more than its start."""
    resp = api.s.get(address, timeout=30, stream=True)
    try:
        head = next(resp.iter_content(256), b"") if resp.status_code == 200 else b""
    finally:
        resp.close()
    if resp.status_code != 200:
        raise Problem("%s, HTTP %s" % (what, resp.status_code))
    return head, resp.headers.get("Content-Type", "").split(";")[0] or "no type"


def check_full_track(api, song):
    """The add-on's webPlayback call (what a play asks first); its asset's
    playlist is fetched once. No licence is asked and no play is reported."""
    data = api.web_playback(song["id"], False)
    assets = (data.get("songList") or [{}])[0].get("assets") or []
    asset = next((a for a in assets if a.get("flavor") == FLAVOR), None)
    if not asset or not asset.get("URL"):
        raise Problem("no AAC 256 asset (%d assets)" % len(assets))
    head, _kind = _get_status(api, asset["URL"], "playlist")
    if not head.startswith(b"#EXTM3U"):
        raise Problem("the playlist is not HLS")
    return True, "HLS playlist, 200"


def check_preview(api, song):
    preview = (((song.get("attributes") or {}).get("previews") or [{}])[0] or {}).get("url")
    if not preview:
        raise Problem("the song has no preview")
    _head, kind = _get_status(api, preview, "preview")
    return True, "%s, 200" % kind


def _apple_stations(api):
    return [r for r in api.radio_page_live()
            if ((r.get("attributes") or {}).get("stationProviderName") or "Apple Music") == "Apple Music"]


def check_radio(api):
    stations = _apple_stations(api)
    if not stations:
        raise Problem("no live stations")
    return stations, "%d Apple Music stations" % len(stations)


def check_guide(api, stations):
    """The schedules IPTV Manager's guide is built from."""
    shows = 0
    with_guide = 0
    for res in stations:
        events = [e for e in ((res.get("relationships") or {}).get("events") or {}).get("data", [])
                  if e.get("attributes")]
        if not events:
            sid = ((res.get("attributes") or {}).get("playParams") or {}).get("id") or res.get("id", "")
            events = api.station_schedule(sid)
        if events:
            with_guide += 1
            shows += len(events)
    if not shows:
        raise Problem("no schedule for any station")
    return True, "%d of %d stations, %d shows" % (with_guide, len(stations), shows)


def check_live(api, stations):
    pp = (stations[0].get("attributes") or {}).get("playParams") or {}
    master, _key_server = api.live_asset(pp)
    if not master:
        raise Problem("no stream address")
    head, _kind = _get_status(api, master, "stream")
    return True, ("HLS manifest, 200" if head.startswith(b"#EXTM3U") else "stream, 200")


def check_library(api):
    data = api.get("/v1/me/library/songs", {"limit": 25}, user=True)
    return True, "%d songs on the first page" % len(data.get("data") or [])


def check_playlists(api):
    data = api.get("/v1/me/library/playlists", {"limit": 25}, user=True)
    return True, "%d playlists on the first page" % len(data.get("data") or [])


def check_recent(api):
    data = api.get("/v1/me/recent/played", {"limit": 10}, user=True)
    return True, "%d items" % len(data.get("data") or [])


def check_lyrics(api, songs):
    """The lyrics of the first chart song that has some (lyrics_ttml reads a
    refusal as "no lyrics", so the request is checked here)."""
    for song in songs[:5]:
        try:
            data = api.get(api.cat("/songs/%s/lyrics" % song["id"]), user=True)
        except Exception as exc:  # pylint: disable=broad-except
            if "HTTP 404" in str(exc):
                continue        # this song has none
            raise
        attrs = ((data.get("data") or [{}])[0] or {}).get("attributes") or {}
        if attrs.get("ttml") or attrs.get("ttmlLocalizations"):
            return True, "lyrics arrive"
    raise Skipped("none of the first chart songs has lyrics")


def _read_licence():
    try:
        return json.loads(xbmcgui.Window(10000).getProperty(TEST_LICENCE) or "null")
    except ValueError:
        return None


def _wait(monitor, seconds, done):
    """Polls done() every half second; returns its first true value, or None."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = done()
        if value:
            return value
        if monitor.waitForAbort(0.5):
            raise Canceled
    return None


def _moved_on(player):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing."""
    lowest = [None]

    def done():
        if not player.isPlaying():
            return False
        now = player.getTime()
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(song):
    """Plays the song's full track muted for a few seconds: its licence (only
    a playing stream's Widevine module can ask for one), then the sound moving
    on. Not reported to Apple and no Autoplay; skipped when Kodi is playing."""
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("Kodi is playing something, not interrupted")
    home = xbmcgui.Window(10000)
    home.clearProperty(TEST_LICENCE)
    home.setProperty(TEST_PLAYING, "1")
    monitor = xbmc.Monitor()
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    started = time.time()
    address = "plugin://%s/?%s" % (ADDON_ID, urlencode(
        {"action": "play", "id": song["id"], "cid": song["id"], "lib": 0, "selftest": 1}))
    try:
        # A typed item, as the add-on's own song entries are: Kodi 22 refuses
        # an untyped one ("ListItem type must be audio or video type")
        item = xbmcgui.ListItem(song.get("attributes", {}).get("name") or "Test connection", path=address)
        item.getMusicInfoTag().setMediaType("song")
        item.setProperty("IsPlayable", "true")
        player.play(address, item)
        licence = _wait(monitor, LICENCE_WAIT,
                        lambda: (_read_licence() or {}).get("t", 0) >= started and _read_licence())
        if not licence:
            raise Problem("no licence asked within %d s (did the full track start?)" % LICENCE_WAIT)
        if not licence.get("ok"):
            raise Problem("licence refused: %s" % licence.get("detail"))
        # PLAY_SECONDS past the lowest position seen: a first reading can be
        # ahead of where playback settles (seen in Apple TV's test)
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player)):
            raise Problem("licence OK, but the sound did not move on")
    finally:
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        home.clearProperty(TEST_PLAYING)
        if not muted:
            xbmc.executebuiltin("Mute")
    return True, "licence OK, played %d s" % PLAY_SECONDS
