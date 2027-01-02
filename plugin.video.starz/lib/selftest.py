"""The test of the connection: does the addon work here, with this account?

Settings -> Test connection runs it. It drives the addon's own StarzAuth and
StarzApi, the calls the menus and playback make, and changes nothing: no My
List, no reminders, no progress reports, no new sign-in. The report holds
counts, HTTP codes and the names of exception types only - no titles,
account or profile names and no addresses - so it can be pasted into a bug
report. The full errors go to the Kodi log. No dialogs in here.

Playing needs a signed-in Starz subscription. Without one the login step
fails ("not signed in") and only the background service, the location, the
public catalogue and the TV schedule are tested. Signed in, it also reads the
account's access, devices, Continue Watching, My List, watch history and
recommendations, and checks that the chosen profile still exists. Only when
chosen, it plays a movie muted for a few seconds to test the Widevine licence,
then closes the Starz session at 0 (no resume point, no progress reports).
"""

import json
import platform
import time

import requests
import xbmc
import xbmcaddon
import xbmcgui

from lib import kodiutils
from lib.api import AUTH_API, PLAYING_FILE, TIMEOUT
from lib.channels import CHANNELS
from lib.license_relay import relay_url, TEST_LICENCE, TEST_PLAY, TEST_RELEASE

ADDON_ID = "plugin.video.starz"
DEVICE_LIMIT = 6        # devices Starz allows on one account


class Canceled(Exception):
    pass


class Skipped(Exception):
    """A step that could not run here, for a reason that is no failure"""


class Problem(Exception):
    """A failure found by the test itself. Its text is short and holds no private data"""


def reason(exc):
    """What the report may say about a failure: the type, a status and Starz's error code"""
    if isinstance(exc, Problem):
        return str(exc)
    parts = [type(exc).__name__]
    status = getattr(exc, "status", None)
    response = getattr(exc, "response", None)
    if status is None and isinstance(response, requests.Response):
        status = response.status_code
    if isinstance(status, int):
        parts.append("HTTP %d" % status)
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        parts.append("code %d" % code)
    return ", ".join(parts)


def _detail(exc):
    """What the log may hold of an error: the test's own text, or the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    if isinstance(exc, Problem):
        return str(exc)
    return getattr(getattr(exc, "response", None), "status_code", None) or ""


class Report(object):
    """The lines of the result"""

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
        except Exception as exc:
            # An error's own text can hold addresses and tokens: neither shown nor logged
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


def run(on_step, auth, api, with_stream=False):
    """Returns (number of failures, text). on_step(name) shows the progress, it returns False to stop

    auth and api are the addon's own StarzAuth and StarzApi."""
    report = Report(on_step)
    report.note("%s %s" % (ADDON_ID, version_of(ADDON_ID)))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, InputStream Helper %s" % (
        version_of("inputstream.adaptive"), version_of("script.module.inputstreamhelper")))
    report.note("Widevine: needed, every title is encrypted")
    report.note("")
    try:
        report.step("Background service", check_service)
        report.step("Location", lambda: check_location(api))
        report.step("Login", lambda: check_login(auth))
        # The account checks run whenever there is a session, even if Login
        # failed for another reason (e.g. the chosen profile was deleted).
        signed_in = auth.signed_in
        movies = report.step("Catalogue", lambda: check_catalogue(api))
        if movies:
            report.step("Title details", lambda: check_details(api, movies[0]))
        if signed_in:
            report.step("Account access", lambda: check_access(auth))
            report.step("Devices", lambda: check_devices(api))
            watching = report.step("Continue Watching", lambda: check_continue(api))
            report.step("My List", lambda: check_my_list(auth))
            seen = report.step("Watch history", lambda: check_history(auth))
            report.step("Recommended For You", lambda: check_recommended(api, auth))
            # Ending the play sets the title's position on the account, so only
            # a movie without one is played.
            untouched = []
            if watching is not None and seen is not None:
                untouched = [m for m in movies or [] if m not in watching and m not in seen]
            if untouched and with_stream:
                report.step("Playback and licence", lambda: check_playback(api, untouched[0]))
            elif movies and with_stream:
                report.note("--  Playback and licence: not tested (no movie without a saved position found)")
            elif movies:
                # A play opens a Starz play session, which counts as one of
                # the account's streams while it lasts: asked first.
                report.note("--  Playback and licence: not tested (not chosen)")
        else:
            report.note("--  Account access, devices, Continue Watching, My List, "
                        "watch history, Recommended For You, playback: need a sign-in")
        report.step("TV schedule", lambda: check_schedule(api))
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_service():
    """The background service runs the licence relay that playback hands to
    InputStream Adaptive; it starts with Kodi, so a fresh install needs a
    restart before anything plays"""
    if not relay_url():
        raise Problem("the background service is not running, restart Kodi")
    return True, "running (licence relay up)"


def check_location(api):
    """User/geolocation, with the app token as the add-on sends it: Starz
    refuses to play behind a VPN or outside its countries. The country itself
    stays out of the report"""
    resp = api.http.get(AUTH_API + "User/geolocation", headers=api.auth.app_headers(),
                        timeout=TIMEOUT)
    resp.raise_for_status()
    geo = resp.json() or {}
    if geo.get("isKnownProxy"):
        raise Problem("Starz sees a VPN or proxy and will not play")
    if geo.get("isAllowedAccess") is False or geo.get("isAllowedCountry") is False:
        raise Problem("Starz does not stream to this location")
    return True, "allowed, no VPN or proxy seen"


def check_login(auth):
    """The saved session, still accepted, and the profile it uses still there.
    Reading the profiles is the first thing the menus do"""
    if not auth.signed_in:
        raise Problem("not signed in, playback needs a Starz account")
    profiles = auth.profiles()
    if not profiles:
        raise Problem("no profiles on the account")
    if not auth.profile_id:
        return True, "signed in, %d profiles, none chosen yet" % len(profiles)
    if auth.profile_id not in [p.get("id") for p in profiles]:
        # A deleted profile gets no parental limits and no recommendations
        raise Problem("the chosen profile no longer exists, use Switch profile")
    return True, "signed in, %d profiles, the chosen one exists" % len(profiles)


def check_access(auth):
    """User/access: "None" for an account that may watch (sign-in HAR)"""
    acc = auth.request("GET", AUTH_API + "User/access").json() or {}
    if acc.get("message"):
        raise Problem("Starz limits this account, see the log")
    if acc.get("result") not in (None, "None", "", "Allowed", "Ok", "OK"):
        raise Problem("Starz limits this account (%s)" % acc.get("result"))
    return True, "allowed"


def check_devices(api):
    """User/devices: Starz allows DEVICE_LIMIT; at the limit, playback asks
    to log one out"""
    count = len(api.devices())
    if count >= DEVICE_LIMIT:
        return True, "%d of %d, at the limit (playback offers to log one out)" % (count, DEVICE_LIMIT)
    return True, "%d of %d" % (count, DEVICE_LIMIT)


def check_catalogue(api):
    """The rows and the whole catalogue, which Starz serves without a sign-in.
    Returns playable movie ids: Coming Soon titles are listed but Starz
    refuses to play them"""
    rows = api.page_rows("HOME")
    movies = api._catalogue("movie")
    series = api._catalogue("series")
    if not movies and not series:
        raise Problem("the catalogue is empty")
    ids = [str(c.get("contentId")) for c in movies
           if c.get("contentId") and not c.get("comingSoon")]
    return ids, "%d home rows, %d movies, %d series" % (len(rows), len(movies), len(series))


def check_details(api, content_id):
    detail = api.title_detail(content_id)
    if not detail.get("contentId"):
        raise Problem("no details in the answer")
    return detail, "details arrive, %d actors" % len(detail.get("actors") or [])


def check_continue(api):
    """Only read: an empty list is normal for a new account. Returns the ids"""
    items = api.continue_watching()
    return {str(i.get("id") or i.get("contentId")) for i in items}, "%d titles" % len(items)


def check_my_list(auth):
    """User/Queue, read directly: an empty list is normal"""
    entries = auth.request("GET", AUTH_API + "User/Queue").json() or []
    return True, "%d titles" % len(entries)


def check_history(auth):
    """User/history, read directly: StarzApi.history() hides its errors so a
    listing never breaks, which would hide them here too"""
    entries = auth.request("GET", AUTH_API + "User/history").json() or []
    return {str(e.get("contentId")) for e in entries}, "%d entries (the watched marks)" % len(entries)


def check_recommended(api, auth):
    """The recommender, for the chosen profile"""
    if not auth.profile_id:
        raise Problem("no profile chosen, use Switch profile")
    return True, "%d titles" % len(api._recommended_contents())


PLAY_URL = "plugin://%s/?action=play&content_id=%%s&selftest=1" % ADDON_ID
PLAY_SECONDS = 2    # of picture, to show the licence decrypts
START_WAIT = 20     # for the picture to start once the licence is in
LICENCE_WAIT = 40   # for the play to resolve and the licence to be asked
RELEASE_WAIT = 15   # for the service to close the session after the stop


def _read(name):
    try:
        return json.loads(xbmcgui.Window(10000).getProperty(name) or "null")
    except ValueError:
        return None


def _fresh(name, since):
    """The test property `name` if it was written after `since`"""
    value = _read(name) or {}
    return value if value.get("t", 0) >= since else None


def _wait(monitor, seconds, done):
    """done()'s first truthy answer within `seconds`, else None"""
    end = time.time() + seconds
    while time.time() < end:
        result = done()
        if result:
            return result
        if monitor.waitForAbort(0.5):
            break
    return None


def _moved_on(player):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing (Kodi can report a position ahead of
    where playback settles while it starts)"""
    lowest = [None]

    def done():
        if not player.isPlayingVideo():
            return False
        now = player.getTime()
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def _close_unstarted(api):
    """A play whose picture never started (e.g. the licence was refused) is
    never taken over by the service, which only follows a play once Kodi
    shows it. Its Starz session is then still open: close it here, at 0."""
    info = kodiutils.read_json(PLAYING_FILE, default=None)
    if not info or not info.get("selftest"):
        return
    kodiutils.delete_file(PLAYING_FILE)
    if not info.get("session_id"):
        return
    try:
        api.report_play("stop", info.get("report_id") or info["content_id"], info["session_id"], 0)
    except Exception as exc:
        xbmc.log("[%s] test, Play/stop: %s %s" % (ADDON_ID, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)


def check_playback(api, content_id):
    """Plays the title muted for a few seconds, the way Apple TV's test does:
    the play itself (Play, Play/start, the manifest), the Widevine licence
    (only a playing stream's module can ask for one, through the service's
    relay), the picture moving on, then the Starz session closed again
    (Play/stop at 0, so no resume point is left). The play carries
    selftest=1: no dialogs, no title info, no progress, no next episode."""
    if not relay_url():
        raise Skipped("the background service is not running, restart Kodi")
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("Kodi is playing something, not interrupted")
    home = xbmcgui.Window(10000)
    for name in (TEST_PLAY, TEST_LICENCE, TEST_RELEASE):
        home.clearProperty(name)
    monitor = xbmc.Monitor()
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    started = time.time()
    licence = None
    try:
        # A typed item: Kodi 22 refuses an untyped one
        item = xbmcgui.ListItem("Test connection", path=PLAY_URL % content_id)
        item.getVideoInfoTag().setMediaType("movie")
        item.setProperty("IsPlayable", "true")
        player.play(PLAY_URL % content_id, item)

        def resolved_or_licence():
            play = _fresh(TEST_PLAY, started)
            if play and not play.get("ok"):
                return {"refused": play}
            lic = _fresh(TEST_LICENCE, started)
            return {"licence": lic} if lic else None
        got = _wait(monitor, LICENCE_WAIT, resolved_or_licence)
        if not got:
            raise Problem("no licence asked within %d s (did the play start?)" % LICENCE_WAIT)
        if "refused" in got:
            detail = got["refused"].get("detail")
            if detail == "parental PIN needed":
                # Working as it should: this profile's limits ask for the PIN
                raise Skipped("the test title is above this profile's parental limit "
                              "(Starz asks for the PIN)")
            raise Problem("Starz refused the play: %s" % detail)
        licence = got["licence"]
        if not licence.get("ok"):
            raise Problem("licence refused: %s" % licence.get("detail"))
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player)):
            raise Problem("licence OK (%s), but the picture did not move on" % licence.get("detail"))
    finally:
        stopped = time.time()
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        if not muted:
            xbmc.executebuiltin("Mute")
        _close_unstarted(api)
    release = _wait(monitor, RELEASE_WAIT, lambda: _fresh(TEST_RELEASE, stopped))
    if not release:
        raise Problem("played, but closing the Starz session was not confirmed")
    if not release.get("ok"):
        raise Problem("played, but closing the Starz session failed: %s" % release.get("detail"))
    return True, "licence OK (%s), played %d s, Starz session closed" % (
        licence.get("detail"), PLAY_SECONDS)


def check_schedule(api):
    code = CHANNELS[0][0]
    programmes = api.schedule(code, 0)
    if not programmes:
        raise Problem("no programmes today")
    return True, "%d programmes today on the first channel" % len(programmes)
