"""The test of the connection (Settings > Test connection).

Checks, with the add-on's own functions and the sign-in already saved, that
Apple TV answers here: the sign-in and subscription, the web tokens, the
brand tabs, the Apple TV+ shelves, a title's details, search, live sports,
a show's next episode, and a stream address -- a trailer's, which plays
without an account, and a title's own when signed in. Signed in, it also
reads Continue Watching and a page of the iTunes library, fetches one of the
title's subtitle tracks, and plays the title muted for a few seconds: the only
way to test the Widevine licence, which only a playing stream can ask for.
The play is marked as a test, so nothing is reported to Apple (watch history,
Continue Watching and resume points stay as they were), and stopping it
releases the stream slot the licence took, which is checked too.
Nothing else is changed: no watchlist or watched edits.

The report holds counts, HTTP codes and error type names only -- no titles,
names, e-mails, tokens or addresses -- so it can go into a bug report. The
full errors go to Kodi's log.
"""

import json
import platform
import re
import time
from urllib.parse import urljoin

import xbmc
import xbmcaddon
import xbmcgui

from .api import (AppleTVApi, CONTINUE_WATCHING_SLUG, MLS_CHANNEL,
                  TRAILER_SHELF_PREFIX, WEB_HOME)
from .auth import AppleAuth
from .license_proxy import TEST_LICENCE, TEST_RELEASE

ADDON_ID = "plugin.video.appletv"
SEARCH_TERM = "the"   # any common word: the search has to find something
TITLE_TYPES = ("Movie", "Show")


class Canceled(Exception):
    pass


class Problem(Exception):
    """A failure whose short text is the test's own, clean wording: it is
    shown in the report as it is."""


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""

PLAY_URL = ("plugin://plugin.video.appletv/?action=play&item_id=%s"
            "&item_type=Movie&selftest=1")
LICENCE_WAIT = 60   # seconds: resolving, the pre-roll jump and the licence
PLAY_SECONDS = 2    # of picture, to show the licence decrypts
RELEASE_WAIT = 15
START_WAIT = 20     # seconds from the licence for the picture to start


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
    """Returns (number of failures, text). on_step(name) shows the progress, it returns False to stop"""
    report = Report(on_step)
    report.note("Apple TV %s" % version_of(ADDON_ID))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, InputStream Helper %s" % (
        version_of("inputstream.adaptive"), version_of("script.module.inputstreamhelper")))
    report.note("Widevine: needed")
    report.note("")
    try:
        auth = AppleAuth()
        api = AppleTVApi(auth)
        signed_in = auth.is_authenticated()
        report.step("Sign-in", lambda: check_sign_in(signed_in))
        boot = report.step("Web tokens", lambda: check_tokens(api))
        if boot:
            if signed_in:
                signed_in = report.step("Apple TV+ subscription", lambda: check_subscription(api))
            report.step("Brand tabs", lambda: check_channels(api))
            titles = report.step("Apple TV+ shelves", lambda: check_shelves(api))
            report.step("Search", lambda: check_search(api))
            report.step("Live sports (MLS)", lambda: check_sports(api))
            if signed_in:
                report.step("Continue Watching", lambda: check_continue_watching(api))
                report.step("iTunes library", lambda: check_library(api))
            if titles:
                report.step("Next episode of a show", lambda: check_next_episode(api, titles))
                title = report.step("Details of a title", lambda: check_details(api, titles))
                if title:
                    report.step("Trailer stream address", lambda: check_trailer(api, title))
                if signed_in:
                    stream = report.step("Stream address", lambda: check_stream(api, titles))
                    if stream:
                        report.step("Subtitles", lambda: check_subtitles(api, stream))
                        if with_playback:
                            report.step("Playback and licence", lambda: check_playback(stream))
                        else:
                            # A play takes one of the account's streams: asked first
                            report.note("--  Playback and licence: not tested (not chosen)")
                else:
                    report.note("--  Stream address, subtitles, playback and licence: "
                                "need a sign-in with Apple TV+, not tested")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed
                else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_sign_in(signed_in):
    if signed_in:
        return True, "signed in"
    return True, "not signed in, anonymous (browsing and trailers only)"


def check_tokens(api):
    boot = api._bootstrap()  # pylint: disable=protected-access
    if not boot.get("developer_token"):
        raise Problem("no developer token from tv.apple.com")
    if not boot.get("utsk"):
        raise Problem("no session token (utsk) from tv.apple.com")
    return boot, "found"


def check_subscription(api):
    """The saved account is still accepted, and has Apple TV+ (the end date
    and who pays are not shown)."""
    if not api._media_user_token():  # pylint: disable=protected-access
        raise Problem("signed in, but no media-user-token: sign in again")
    status = api.subscription_status()
    if not status:
        raise Problem("Apple does not answer for the account: sign in again")
    if not (status.get("tv") or {}).get("expireDate"):
        raise Problem("no Apple TV+ subscription on the account")
    return True, "active"


def check_channels(api):
    """Apple's own list of brand tabs (the add-on falls back to a built-in
    list when this fails, so the menu would hide the problem)."""
    found = api._fetch_channels()  # pylint: disable=protected-access
    if not found:
        raise Problem("Apple lists no brand tabs")
    return True, "%d tabs" % len(found)


def check_shelves(api):
    shelves = api.get_originals_shelves()
    if not shelves:
        raise Problem("no shelves")
    items = [i for s in shelves for i in s.get("items") or []]
    titles = [i for i in items if i.get("type") in TITLE_TYPES and i.get("id")]
    if not titles:
        raise Problem("no movies or shows on the shelves")
    return titles, "%d shelves, %d items" % (len(shelves), len(items))


def check_search(api):
    found = api.search(SEARCH_TERM)
    if not found:
        raise Problem("nothing found")
    return True, "%d results" % len(found)


def check_sports(api):
    shelves = api.get_channel_shelves(MLS_CHANNEL)
    if not shelves:
        raise Problem("no shelves")
    items = sum(len(s.get("items") or []) for s in shelves)
    games = sum(1 for s in shelves for i in s.get("items") or [] if i.get("type") == "SportingEvent")
    return True, "%d shelves, %d items, %d games" % (len(shelves), items, games)


def check_details(api, titles):
    """The first title whose page Apple answers with a description."""
    for title in titles[:3]:
        if (api.get_title_info(title["id"], title["type"]) or {}).get("plot"):
            return title, "details arrive"
    raise Problem("no description on %d titles" % min(3, len(titles)))


def _headers(api, mut=None):
    """The headers the player sends for a manifest."""
    headers = {"authorization": "Bearer " + (api._bootstrap().get("developer_token") or ""),  # pylint: disable=protected-access
               "Origin": WEB_HOME}
    if mut:
        headers["media-user-token"] = mut
    return headers


def _manifest(api, address, mut=None):
    """One GET of a master playlist, with the headers the player sends.
    Returns its text."""
    resp = api.session.get(address, headers=_headers(api, mut), timeout=30)
    if resp.status_code != 200:
        raise Problem("manifest, HTTP %s" % resp.status_code)
    if not resp.text.lstrip().startswith("#EXTM3U"):
        raise Problem("the manifest is not HLS")
    return resp.text, "HLS manifest, 200"


def check_trailer(api, title):
    """The address a trailer plays from (get_extra_playback's lookup, without
    the playback files it writes)."""
    # pylint: disable=protected-access
    data, mut = api._detail_json(title["id"], title["type"])
    if data is None:
        raise Problem("no title page")
    for item in api._extra_shelf_items(data, TRAILER_SHELF_PREFIX):
        assets = api._playable_assets(item) if isinstance(item, dict) else None
        if assets:
            return True, _manifest(api, api._prepared_from_assets(assets, mut)["manifest"], mut)[1]
    raise Problem("no trailer with a stream")


def check_stream(api, titles):
    """A title's own stream address (get_playback's lookup, without the
    playback files it writes): the first movie the account may watch."""
    # pylint: disable=protected-access
    for title in [t for t in titles if t["type"] == "Movie"][:3]:
        assets = api._prepare_playback(title["id"], "Movie")
        if assets and assets.get("manifest"):
            text, shown = _manifest(api, assets["manifest"], assets.get("user_token"))
            return {"id": title["id"], "manifest": assets["manifest"], "text": text,
                    "mut": assets.get("user_token")}, shown
    raise Problem("no movie with a stream for this account")


def check_continue_watching(api):
    """Apple's account-wide Continue Watching shelf answers for the account
    (the add-on's list reads a refusal as empty, so the request is checked)."""
    data = api._vz_json("/shelves/%s" % CONTINUE_WATCHING_SLUG, {}, quiet=True)  # pylint: disable=protected-access
    if data is None:
        raise Problem("Apple refused or did not answer: sign in again")
    shelf = (data.get("data") or {}).get("shelf")
    if not isinstance(shelf, dict):
        raise Problem("Apple sent no Continue Watching shelf")
    return True, "%d items on the first page" % len(shelf.get("items") or [])


def check_library(api):
    """A page of the films the account owns (none is fine: it is only a
    refusal that fails)."""
    count = api.purchases_probe()
    if count is None:
        raise Problem("Apple refused the library: sign in again")
    return True, "%d films on the first page" % count


def check_next_episode(api, titles):
    """A show's first episode, then the add-on's own next-episode lookup (the
    Next episode button and Up Next use it)."""
    for show in [t for t in titles if t["type"] == "Show"][:3]:
        episodes = api.get_show_episodes(show["id"], max_pages=1)
        numbered = []
        for ep in episodes:
            try:
                numbered.append(((int(ep["season"]), int(ep["episode"])), ep["id"]))
            except (KeyError, TypeError, ValueError):
                continue
        if len(numbered) < 2:
            continue
        _cur, nxt = api.next_episode(min(numbered)[1])
        if nxt and nxt.get("id"):
            return True, "found"
        raise Problem("no next episode after a show's first")
    raise Problem("no show with two episodes on the shelves")


def check_subtitles(api, stream):
    """One of the title's subtitle tracks, fetched and merged as a play does
    (no file is written)."""
    tracks = [ln for ln in stream["text"].splitlines()
              if ln.startswith("#EXT-X-MEDIA:") and "TYPE=SUBTITLES" in ln]
    if not tracks:
        raise Skipped("this title has no subtitles")
    uri = (re.search(r'URI="([^"]+)"', tracks[0]) or (None, ""))[1]
    if not uri:
        raise Problem("a subtitle track has no address")
    vtt = api._subtitle_vtt(urljoin(stream["manifest"], uri),  # pylint: disable=protected-access
                            _headers(api, stream["mut"]))
    if not vtt or "-->" not in vtt:
        raise Problem("a subtitle track came back without cues")
    return True, "%d tracks, one fetched" % len(tracks)


def _read(name):
    try:
        return json.loads(xbmcgui.Window(10000).getProperty(name) or "null")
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
        if not player.isPlayingVideo():
            return False
        now = player.getTime()
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(stream):
    """Plays the title muted for a few seconds: the licence (only a playing
    stream's Widevine module can ask for one), the picture moving on, then the
    stream slot the licence took being released when it stops."""
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("Kodi is playing something, not interrupted")
    home = xbmcgui.Window(10000)
    home.clearProperty(TEST_LICENCE)
    home.clearProperty(TEST_RELEASE)
    monitor = xbmc.Monitor()
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    started = time.time()
    try:
        # A typed item: Kodi 22 refuses an untyped one ("ListItem type must
        # be audio or video type"), as Apple Music's test play found
        item = xbmcgui.ListItem("Test connection", path=PLAY_URL % stream["id"])
        item.getVideoInfoTag().setMediaType("movie")
        item.setProperty("IsPlayable", "true")
        player.play(PLAY_URL % stream["id"], item)
        licence = _wait(monitor, LICENCE_WAIT,
                        lambda: (_read(TEST_LICENCE) or {}).get("t", 0) >= started
                        and _read(TEST_LICENCE))
        if not licence:
            raise Problem("no licence asked within %d s (did the play start?)" % LICENCE_WAIT)
        if not licence.get("ok"):
            raise Problem("licence refused: %s" % licence.get("detail"))
        # Moved on PLAY_SECONDS from the lowest position seen: while the
        # pre-roll jump settles, Kodi can report a position ahead of where
        # playback then starts (the picture took 5 s to start after the
        # licence in a test on Kodi 22, so the wait is generous).
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player)):
            raise Problem("licence OK (%s), but the picture did not move on"
                          % licence.get("detail"))
    finally:
        stopped = time.time()
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        if not muted:
            xbmc.executebuiltin("Mute")
    release = _wait(monitor, RELEASE_WAIT,
                    lambda: (_read(TEST_RELEASE) or {}).get("t", 0) >= stopped
                    and _read(TEST_RELEASE))
    if not release:
        raise Problem("played, but the stream slot's release was not confirmed")
    if not release.get("ok"):
        raise Problem("played, but releasing the stream slot failed: %s" % release.get("detail"))
    return True, "licence OK (%s), played %d s, stream slot released" % (
        licence.get("detail"), PLAY_SECONDS)

