"""The test of the connection (Settings > Test connection).

Checks, with the add-on's own functions and the sign-in already saved, that
YouTube TV answers here: the sign-in and that it is accepted, the guide, the
Library, the Browse tab, search, a show's page (whose header says whether it
is recorded and has a reminder), a live channel's stream address, and one
caption track of a recorded title. Asked first, it also plays a live channel
muted for a few seconds: the only way to test the Widevine licence, which
only a playing stream can ask for, and the heartbeat that keeps a stream
entitled. That play is marked as a test, so the service reports nothing for
it -- no position reports, no Up Next, autoplay or Skip Buttons -- and no
subtitles are fetched for it. Nothing on the account is changed: no library,
reminder or history edits.

The report holds counts, statuses, HTTP codes and error type names only --
no titles, channel names, e-mails, tokens or addresses -- so it can go into
a bug report. The full errors go to Kodi's log.
"""

import json
import platform
import re
import time

import xbmc
import xbmcaddon
import xbmcgui

from . import api, auth, epg, kodiutils, oauth, sabr_bridge, subtitles
from .epg import Item
from .license_proxy import TEST_HEARTBEAT, TEST_LICENCE, TEST_PLAY

ADDON_ID = "plugin.video.youtubetv"
SEARCH_TERM = "news"   # a common word: the search has to find something
PLAY_URL = ("plugin://plugin.video.youtubetv/?action=play&video_id=%s"
            "&label=Test+connection&selftest=1")
LICENCE_WAIT = 60     # seconds: the player call, the bridge and the licence
START_WAIT = 20       # seconds from the licence for the picture to start
PLAY_SECONDS = 2      # of picture, to show the licence decrypts
HEARTBEAT_WAIT = 80   # 15 s into a live play, 60 s into a film's
CAPTION_TRIES = 4     # recorded titles asked for their caption tracks
FILM_TRIES = 6        # Library titles opened looking for a film to play


class Canceled(Exception):
    pass


class Problem(Exception):
    """A failure whose short text is the test's own, clean wording: it is
    shown in the report as it is."""


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


class Report(object):
    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or
        None when the step failed or was skipped."""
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
        except Exception as exc:  # noqa: BLE001 -- every failure is reported
            # The full error to the log only: it can hold private data.
            kodiutils.log_error("test, %s: %s %s"
                                % (name, type(exc).__name__, exc))
            self.failed += 1
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s"
                              % (name, shown(exc)))
            return None
        self.lines.append("[COLOR limegreen]OK[/COLOR]  %s: %s (%.1f s)"
                          % (name, text, time.monotonic() - start))
        return result


def shown(exc):
    """What the report may say of a failure: the test's own words, or the
    error's type with the HTTP code its message names, nothing else."""
    if isinstance(exc, Problem):
        return str(exc)
    code = re.search(r"\bHTTP (\d{3})\b", str(exc))
    return "%s%s" % (type(exc).__name__, " (HTTP %s)" % code.group(1)
                     if code else "")


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo("version")
    except RuntimeError:
        return "not installed"


def run(on_step, with_playback=False):
    """Returns (number of failures, text). on_step(name) shows the
    progress; it returns False to stop."""
    report = Report(on_step)
    report.note("YouTube TV %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"),
                                     platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, InputStream Helper %s" % (
        version_of("inputstream.adaptive"),
        version_of("script.module.inputstreamhelper")))
    report.note("Widevine: needed")
    report.note("")
    try:
        if report.step("Sign-in", check_sign_in):
            home = report.step("Sign-in accepted (Home)", check_home)
            if home:
                client, home_items = home
                stations = report.step("Live guide",
                                       lambda: check_guide(client))
                library = report.step("Library",
                                      lambda: check_library(client))
                page, titles = library or ({}, [])
                report.step("Browse tab", lambda: check_networks(client))
                report.step("Search", lambda: check_search(client))
                film = None
                if stations:
                    report.step("A show's page",
                                lambda: check_show_page(client, stations))
                    channel = report.step(
                        "Stream address (live channel)",
                        lambda: check_stream(client, stations))
                else:
                    # No channel to play -- an account with films it has
                    # bought and no membership, say: a film is played
                    # instead.
                    film = report.step("A film in the Library",
                                       lambda: check_film(client, page,
                                                          titles or []))
                    channel = film and report.step(
                        "Stream address (film)",
                        lambda: check_stream_of(client, film))
                report.step("Subtitles", lambda: check_subtitles(
                    client, home_items, titles or [], film))
                if channel and with_playback:
                    report.step("Playback, licence and heartbeat",
                                lambda: check_playback(channel))
                elif channel:
                    # A play takes one of the account's streams: asked first.
                    report.note("--  Playback, licence and heartbeat: not "
                                "tested (not chosen)")
        else:
            report.note("--  Everything else needs a sign-in, not tested")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed
                if report.failed else "No problem found")
    return report.failed, "\n".join(report.lines)


# -- the steps ---------------------------------------------------------------

def check_sign_in():
    if not auth.signed_in():
        raise Problem("not signed in (choose Login on the add-on's menu)")
    source = oauth.credentials_source()
    return True, "signed in, Google API project from %s" % (
        source or "nowhere (the token cannot be renewed)")


def check_home():
    """One read that needs the account. A refused token is not renewed
    silently into a pass: the refresh happens as on any call, and if
    Google refuses it, the read is refused and fails here."""
    try:
        client = api.Api()
        page = client.home()
    except auth.AuthError:
        raise Problem("refused (sign in again)")
    rows = epg.any_rows(page, least=1)
    items = [item for row in rows for item in row.items] or \
        epg.parse_items(page)
    if not items:
        raise Problem("Home came back empty")
    return (client, items), "Home has %d row(s)" % len(rows)


def _purchase_prompts(response):
    """How many channels offer YouTube TV's purchase prompt for what is on
    now (unpluggedInitiateInlinePurchaseCommand) instead of a stream: a
    channel outside the plan, or every channel when the membership is not
    active (on a box, 2026-12-30: 246 of 246)."""
    now = time.time() * 1000
    count = 0
    for row in epg.walk(response, "epgRowRenderer"):
        for block in epg.walk(row, "epgAiringRenderer"):
            if not isinstance(block, dict):
                continue
            begin = epg._int(block.get("beginTimeMs"))
            end = epg._int(block.get("endTimeMs"))
            if begin and end and begin <= now < end:
                command = (block.get("navigationEndpoint") or {})
                count += "unpluggedInitiateInlinePurchaseCommand" in command
                break
    return count


def check_guide(client):
    response = client.epg(hours=2)
    stations = epg.parse_epg(response)
    if not stations:
        raise Problem("the guide listed no channels")
    live = [s for s in stations if s.now and s.now.video_id]
    if not live:
        offered = _purchase_prompts(response)
        if offered * 2 >= len(stations):
            # Nothing plays and most channels offer a purchase: an account
            # without a YouTube TV membership, which is not a fault
            # (2026-12-30, an account with bought films and no membership:
            # 240 of 267; the rest offered nothing at all).
            raise Skipped("no YouTube TV membership: %d of %d channels offer "
                          "a purchase; a film is tested instead"
                          % (offered, len(stations)))
        if offered:
            raise Problem("%d channel(s), none playable now: %d offer a "
                          "purchase instead (is the YouTube TV membership "
                          "active?)" % (len(stations), offered))
        raise Problem("%d channel(s), none with something on now to play"
                      % len(stations))
    return live, "%d channel(s), %d playable now" % (len(stations), len(live))


def check_library(client):
    """A refusal fails; an empty Library is fine."""
    page = client.library()
    items = epg.parse_items(page)
    return (page, items), "%d item(s) on the first page" % len(items)


def check_networks(client):
    items = epg.parse_items(client.networks())
    if not items:
        raise Problem("the Browse tab listed nothing")
    return True, "%d item(s)" % len(items)


def check_search(client):
    items = epg.parse_search(client.search(SEARCH_TERM))
    if not items:
        raise Problem("a search for a common word found nothing")
    return True, "%d result(s)" % len(items)


def check_show_page(client, stations):
    """A show's own page, whose header the context menu reads for the one
    library and reminder action that applies."""
    for station in stations:
        show_id = station.now.show_id
        if not show_id:
            continue
        page = client.browse(show_id)
        if not epg.title_header(page):
            continue
        recording = epg.dvr_state(page)
        reminder = epg.reminder_state(page)
        return True, "library state %s, reminder %s" % (
            "read" if recording is not None else "not said",
            reminder or "not offered")
    raise Skipped("no channel's programme names its show")


FILM_FILTERS = ("Purchased", "Movies")


def _film_tiles(client, page):
    """The tiles under the Library's Purchased and Movies filters, where
    every one is a film; a filter not selected arrives with only a token
    (epg.library_filters)."""
    tiles = []
    for section in epg.library_filters(page) or []:
        if section.title not in FILM_FILTERS:
            continue
        items = list(section.items)
        if not items and section.token:
            items = epg.parse_items(client.continuation(section.token))
        tiles.extend(items)
    return tiles


def check_film(client, page, library):
    """A film in the Library that plays: its page's first playable copy,
    as choosing it plays it (route_play_movie). The Purchased and Movies
    filters first -- the first page is mostly shows and sports (a box,
    2026-12-30: no film among its first fourteen)."""
    films = _film_tiles(client, page)
    candidates = [(item, True) for item in films] + \
        [(item, False) for item in library]
    tried = 0
    for item, known_film in candidates:
        if item.playable and known_film:
            return item.video_id, "found"
        if not item.browse_id or tried >= FILM_TRIES:
            continue
        if not known_film and getattr(item, "content_type", "") not in (
                "", "MOVIE"):
            continue
        tried += 1
        title_page = client.browse(item.browse_id)
        header = epg.title_header(title_page) or {}
        if not known_film and header.get("contentType") != "MOVIE":
            continue     # a show, a team: its page says so
        found = [i for tab in epg.browse_tabs(title_page, least=1)
                 for i in tab.items if i.playable] or \
            [i for i in epg.parse_items(title_page) if i.playable]
        if found:
            return found[0].video_id, "found under %s" % (
                "a film filter" if known_film else "the first page")
    raise Skipped("no film that plays in the Library")


def check_stream_of(client, video_id):
    """One title's player answer, as check_stream reads a channel's."""
    try:
        response = client.player(video_id, api.new_cpn())
    except api.NotPlayable:
        raise Problem("the film is not playable on this account")
    return video_id, _stream_answer(response)


def _stream_answer(response):
    """What check_stream says of a playable player answer."""
    status = (response.get("playabilityStatus") or {}).get("status")
    if status != "OK":
        raise Problem("not playable: %s" % (status or "no status"))
    streaming = response.get("streamingData") or {}
    formats = streaming.get("adaptiveFormats") or []
    address = streaming.get("serverAbrStreamingUrl")
    if not address:
        raise Problem("playable, but no SABR address in the answer")
    if not formats:
        raise Problem("playable, but no formats in the answer")
    if not sabr_bridge.solve_n(address):
        raise Problem("the address could not be signed: %s"
                      % sabr_bridge.last_failure().split(":")[0][:60])
    return "SABR, %d format(s), DRM %s, signed" % (
        len(formats), "yes" if streaming.get("drmParams") else "no")


def check_stream(client, stations):
    """A live channel's player answer: playable, with a SABR address, the
    formats the bridge serves and the DRM parameters the licence needs.
    Nothing is played and no licence is asked for."""
    last = None
    for station in stations[:5]:
        try:
            response = client.player(station.now.video_id, api.new_cpn())
        except api.NotPlayable as exc:
            # Around the hour a channel's "now" can be the airing that has
            # just ended ("We're processing this video"): the next one.
            now = station.now
            start = getattr(now, "start_ms", 0) or 0
            end = getattr(now, "end_ms", 0) or 0
            kodiutils.log(
                "test: a live channel is not playable: %s -- its airing "
                "started %s min ago and ends in %s min, marked on air: %s; "
                "%d airing(s) listed" % (
                    exc,
                    int((time.time() * 1000 - start) / 60000) if start else "?",
                    int((end - time.time() * 1000) / 60000) if end else "?",
                    getattr(now, "on_air", "?"),
                    len(getattr(station, "airings", None) or [])))
            last = "NotPlayable"
            continue
        status = (response.get("playabilityStatus") or {}).get("status")
        if status != "OK":
            last = status or "no status"
            continue
        # Signed as a play signs it (_stream_answer): YouTube answers an
        # address whose n was not put through the player's own transform
        # with a 403, so a player release that breaks the solver breaks
        # every play (e03ac44d, 2026-12-30) and is caught here.
        return station.now.video_id, _stream_answer(response)
    raise Problem("%d channel(s) tried, none playable (%s)"
                  % (min(len(stations), 5), last))


def _recorded(client, home, library):
    """Playable titles that may carry captions, without repeats: the
    Library's own, the episodes on its first shows' pages (its first page
    is mostly shows), then Home's (Resume watching holds recorded episodes;
    its live tiles are passed over by check_subtitles)."""
    found = [item for item in library if item.playable]
    for show in [item for item in library if not item.playable
                 and item.browse_id][:CAPTION_TRIES]:
        page = client.browse(show.browse_id)
        episodes = [item for tab in epg.browse_tabs(page, least=1)
                    for item in tab.items if item.playable]
        found.extend((episodes or [item for item in epg.parse_items(page)
                                   if item.playable])[:2])
    found += [item for item in home if item.playable]
    seen, unique = set(), []
    for item in found:
        if item.video_id not in seen:
            seen.add(item.video_id)
            unique.append(item)
    return unique


def check_subtitles(client, home, library, film=None):
    """One caption track of a recorded title, fetched as a play fetches it
    (no file is written). Live channels carry no captions, so a title that
    turns out to be live is passed over."""
    titles = _recorded(client, home, library)
    if film:
        titles = [Item(video_id=film)] + titles
    live = unplayable = 0
    for item in titles[:CAPTION_TRIES * 2]:
        try:
            response = client.player(item.video_id, api.new_cpn())
        except api.NotPlayable:
            unplayable += 1      # an expired recording, say: passed over
            continue
        chosen = subtitles.choose(subtitles.tracks(response))
        if not chosen:
            live += bool((response.get("videoDetails") or {}).get("isLive"))
            continue
        import requests
        reply = requests.get(subtitles.vtt_url(chosen[0][1]["baseUrl"]),
                             timeout=subtitles.TIMEOUT,
                             headers={"User-Agent": api.UA,
                                      "Origin": api.ORIGIN})
        body = reply.content or b""
        if reply.status_code != 200 or not body.lstrip(
                b"\xef\xbb\xbf \r\n").startswith(b"WEBVTT"):
            raise Problem("a caption track came back HTTP %d, not WebVTT"
                          % reply.status_code)
        if b"-->" not in body:
            raise Problem("a caption track came back without cues")
        return True, "%d language(s), one fetched, %d cues" % (
            len(chosen), body.count(b"-->"))
    if not titles:
        raise Skipped("no recorded title found on Home or in the Library")
    raise Skipped("none of %d title(s) on Home and in the Library has "
                  "captions (%d live, which never do; %d not playable)"
                  % (min(len(titles), CAPTION_TRIES * 2), live, unplayable))


# -- the play ----------------------------------------------------------------

def _read(name):
    try:
        return json.loads(xbmcgui.Window(10000).getProperty(name) or "null")
    except ValueError:
        return None


def _wait(monitor, seconds, done):
    """Polls done() every half second; returns its first true value, or
    None."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = done()
        if value:
            return value
        if monitor.waitForAbort(0.5):
            raise Canceled
    return None


def _since(name, started):
    """A done() for _wait: the property, once written after ``started``."""
    def done():
        value = _read(name) or {}
        return value if value.get("t", 0) >= started else None
    return done


def _moved_on(player):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing (measured from the lowest, as a live
    play can report a position ahead of where it settles)."""
    lowest = [None]

    def done():
        if not player.isPlayingVideo():
            return False
        now = player.getTime()
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(video_id):
    """Plays the live channel (or the film) muted: the licence (only a
    playing stream's Widevine module can ask for one), the picture moving
    on, and the first heartbeat being acknowledged. A bought film licensed
    for SD only is played again at 480p by the service when its first play
    cannot decrypt (license_proxy._note_sd_only); the picture moving on
    covers that second play too."""
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("Kodi is playing something, not interrupted")
    home = xbmcgui.Window(10000)
    for name in (TEST_LICENCE, TEST_HEARTBEAT, TEST_PLAY):
        home.clearProperty(name)
    monitor = xbmc.Monitor()
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    started = time.time()
    try:
        url = PLAY_URL % video_id
        # A typed item: Kodi 22 refuses an untyped one ("ListItem type must
        # be audio or video type").
        item = xbmcgui.ListItem("Test connection", path=url)
        item.getVideoInfoTag().setMediaType("video")
        item.setProperty("IsPlayable", "true")
        player.play(url, item)
        licence = _wait(monitor, LICENCE_WAIT, lambda: (
            _since(TEST_LICENCE, started)() or _since(TEST_PLAY, started)()))
        refused = _since(TEST_PLAY, started)()
        if refused:
            raise Problem("the play did not start: %s" % refused.get("detail"))
        if not licence:
            raise Problem("no licence asked within %d s (did the play start?)"
                          % LICENCE_WAIT)
        if not licence.get("ok"):
            raise Problem("licence refused: %s" % licence.get("detail"))
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player)):
            raise Problem("licence OK (%s), but the picture did not move on"
                          % licence.get("detail"))
        beat = _wait(monitor, HEARTBEAT_WAIT, _since(TEST_HEARTBEAT, started))
        if not beat:
            raise Problem("licence OK, played %d s, but no heartbeat within "
                          "%d s" % (PLAY_SECONDS, HEARTBEAT_WAIT))
        if not beat.get("ok"):
            raise Problem("licence OK, played %d s, but the heartbeat was "
                          "refused: %s" % (PLAY_SECONDS, beat.get("detail")))
    finally:
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        if not muted:
            xbmc.executebuiltin("Mute")
    return True, "licence OK (%s), played %d s, heartbeat %s" % (
        licence.get("detail"), PLAY_SECONDS, beat.get("detail"))
