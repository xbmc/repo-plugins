"""The test of the connection: does the add-on work here, with this account?

Settings -> Test connection runs it. It drives the add-on's own lib/ code
(auth, api, parse, playback), the calls the menus and playback make, and
changes nothing: no favourites, no recordings, no progress. The streams it
asks for are given straight back, as the smoke test does, so it does not leave
one of the account's stream slots held.

One step does play, briefly and on purpose: a licence can only be asked for by
a playing stream, so the last step plays a channel muted for a couple of
seconds and stops it. It is asked for before it runs, and skipped rather than
interrupting anything Kodi is already playing. The report holds counts, HTTP
codes and the names of exception types only - no titles, channel or account
names and no addresses - so it can be pasted into a bug report.

The log holds no more than the report does. An error's own text can carry a
signed address or a token, so `_detail` keeps it out of the log just as
`_reason` keeps it out of the report, and what is left is the step's own
words or an HTTP status. Nothing here is worth reading the log for; the rest
of the add-on still logs normally. No dialogs in here.

Playing needs a signed-in Friendly TV account. Without one the login step
fails ("not signed in") and only what the service shows a guest is tested:
Home, the live channel line-up and the guide.
"""

import platform
import time

import requests
import xbmc
import xbmcaddon
import xbmcgui

from . import api as api_mod
from . import auth, kodiutils, parse, playback

ADDON_ID = "plugin.video.frndlytv"
PLAY_SECONDS = 2    # of picture, to show the licence really decrypted it
START_WAIT = 30     # resolving, Widevine, the manifest and the first picture
RELEASE_WAIT = 20   # the service's own tick, then stream/session/end
GUIDE_CHANNELS = 12
GUIDE_HOURS = 3


class Canceled(Exception):
    pass


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


class Problem(Exception):
    """A failure found by the test itself. Its text is short and holds no private data"""


def _reason(exc):
    """What the report may say about a failure: the type, and a code when there is one"""
    if isinstance(exc, Problem):
        return str(exc)
    code = getattr(exc, "code", None)
    response = getattr(exc, "response", None)
    if isinstance(response, requests.Response):
        code = response.status_code
    return "%s, code %d" % (type(exc).__name__, code) if isinstance(code, int) and code else type(exc).__name__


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
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, _reason(exc)))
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
    report.note("%s %s" % (ADDON_ID, version_of(ADDON_ID)))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("InputStream Adaptive %s, InputStream Helper %s" % (
        version_of("inputstream.adaptive"), version_of("script.module.inputstreamhelper")))
    report.note("Widevine: needed, every channel is encrypted")
    report.note("")
    try:
        session = auth.Session()
        client = api_mod.Api(session)
        signed_in = report.step("Login", lambda: check_login(session, client))
        ready = signed_in or report.step("Guest session", lambda: check_guest(session))
        if ready:
            if signed_in:
                report.step("Add-on packages", lambda: check_packages(client))
                report.step("Linked devices", lambda: check_devices(client))
            else:
                report.note("--  Add-on packages, linked devices: need a sign-in")
            report.step("Widevine setup", check_widevine)
            rows = report.step("Home", lambda: check_home(client))
            if rows:
                report.step("Details of a title", lambda: check_details(client, rows))
            channels = report.step("Live channels", lambda: check_channels(client))
            report.step("TV guide", lambda: check_guide(client))
            if signed_in and channels:
                report.step("Stream address", lambda: check_stream(client, channels[0]))
                if with_playback:
                    report.step("Playback and licence",
                                lambda: check_playback(client, channels[0]))
                else:
                    # A play takes one of the account's streams: asked first
                    report.note("--  Playback and licence: not tested (not chosen)")
            elif not signed_in:
                report.note("--  Stream address: needs a sign-in")
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, the log of Kodi has the details" % report.failed if report.failed else "No problem found")
    return report.failed, "\n".join(report.lines)


def check_login(session, client):
    """The saved session, still accepted; with only the saved details, the sign-in every menu makes"""
    if not session.signed_in:
        email = kodiutils.get_setting("username")
        password = kodiutils.get_setting("password")
        if not email or not password:
            raise Problem("not signed in, playback needs a Friendly TV account")
        session.sign_in(email, password)
    # Read only: the streams the account has open, the count the service limits
    open_streams = client.active_sessions()
    return True, "signed in, %d streams open on the account" % len(open_streams)


def check_packages(client):
    """What the account holds, and the add-on channels the service offers.

    Api.packages is the one call whose failure is otherwise silent: it catches
    its own errors and answers ``known: False``, which the add-on reads as
    "cannot say" rather than as "no add-ons", and uses to decide whether
    hiding an add-on title is safe at all. A step that only watched for an
    exception would call that a pass, so the flag is what is checked.

    The answer is cached for a day, so the report says when it came from the
    cache -- otherwise an OK here could be read as the two calls having been
    made, when nothing left Kodi.
    """
    cached = kodiutils.read_json(api_mod.PACKAGES_FILE, default=None) or {}
    from_cache = time.time() - cached.get("fetched_at", 0) < api_mod.CONFIG_MAX_AGE
    packs = client.packages()
    if not packs.get("known"):
        raise Problem("could not read the account's packages")
    active = packs.get("active") or []
    held = [p for p in active if p.get("is_addon")]
    # Counts only: which add-ons an account pays for is its own business.
    return True, "%d package(s), %d add-on(s) held, %d offered%s" % (
        len(active), len(held), len(packs.get("addons") or {}),
        ", from the day's cache" if from_cache else "")


def check_devices(client):
    """The list Settings -> Linked devices shows, read and not changed."""
    devices = client.linked_devices()
    if not devices:
        raise Problem("the list is empty, and this device should be in it")
    return True, "%d signed in to the account" % len(devices)


def check_guest(session):
    """The session the service gives a device before it signs in"""
    if not session.anonymous_token():
        raise Problem("no guest session")
    return True, "guest session id"


def check_widevine():
    """That the DRM is spelled the way this InputStream Adaptive reads it.

    Not a licence request. The Widevine challenge is minted by the CDM inside
    ISA, not here, so there is nothing this could send that would show the
    licence server answers -- a made-up challenge would be refused whether the
    server is well or not, which is worse than not asking.

    What it does check is the thing that actually broke. ISA has two spellings
    and the boundary is 22.1.5: above it a JSON ``drm`` object, below it the
    ``license_type``/``license_key`` pair. The add-on first shipped with that
    threshold at 21, and ISA 21 does not warn about the property it cannot
    read -- it reaches the encrypted stream with no key system and dies with
    "InitializePeriod: Unhandled encrypted stream", which reads like a DRM
    fault rather than a configuration one. The whole failure is offline and
    needs no account, so it is caught here with a stand-in licence address.
    """
    item = xbmcgui.ListItem(path="https://example.invalid/stream.mpd")
    playback._configure_isa(item, "mpd", "https://example.invalid/licence")  # pylint: disable=protected-access

    # Worked out here from the version, not asked of isa_has_json_drm(),
    # which is the very function _configure_isa uses to decide: asking one
    # function both questions makes it agree with itself and prove nothing.
    # Put the threshold back to 21 as it first shipped and that version of
    # this step still passes. 22.1.5 is the boundary two Kodi logs settled.
    wants_json = kodiutils.isa_version_parts() >= (22, 1, 5)

    as_json = item.getProperty("inputstream.adaptive.drm")
    as_pair = item.getProperty("inputstream.adaptive.license_type")
    if wants_json and not as_json:
        raise Problem("this ISA reads the JSON drm property, and it is not set")
    if not wants_json and not as_pair:
        raise Problem("this ISA reads license_type, and it is not set")
    # Only ever one of them, so a log can never be ambiguous about which ISA
    # was given -- and so a future edit cannot quietly set both.
    if as_json and as_pair:
        raise Problem("both DRM spellings are set at once")
    return True, "%s, for ISA %s" % (
        "JSON drm object" if wants_json else "license_type and license_key",
        kodiutils.isa_version() or "unknown")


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
    """True once the position is PLAY_SECONDS past the lowest seen playing.

    Measured from the lowest rather than the first: a live channel opens
    inside its timeshift window and Kodi can report a position ahead of
    where playback then settles.
    """
    lowest = [None]

    def done():
        if not player.isPlayingVideo():
            return False
        now = player.getTime()
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(client, channel):
    """Plays a channel muted for a couple of seconds.

    The only way to test the Widevine licence. The challenge is minted by the
    CDM inside ISA and only a playing stream asks for one, so nothing short of
    playing shows the licence server answers -- and a picture that moves on is
    that proof, because Friendly TV encrypts every channel: undecrypted, there
    is no picture to move.

    It plays through the add-on's own plugin url, so what is covered is the
    whole path a viewer takes -- the stream request, the DRM properties, ISA,
    the licence, and the background service taking the stream slot and giving
    it back, which is checked through the account's own open-stream count
    rather than taken on trust.

    Muted, stopped after a couple of seconds, and skipped rather than
    interrupting anything Kodi is already playing.
    """
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped("Kodi is playing something, not interrupted")
    monitor = xbmc.Monitor()
    before = len(client.active_sessions())
    muted = xbmc.getCondVisibility("Player.Muted")
    if not muted:
        xbmc.executebuiltin("Mute")
    url = kodiutils.play_url(channel["path"], "Test connection")
    try:
        # A typed item: Kodi 22 refuses an untyped one ("ListItem type must
        # be audio or video type").
        item = xbmcgui.ListItem("Test connection", path=url)
        item.getVideoInfoTag().setMediaType("video")
        item.setProperty("IsPlayable", "true")
        player.play(url, item)
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player)):
            raise Problem("no moving picture within %d s; the stream or its "
                          "licence did not come through"
                          % (START_WAIT + PLAY_SECONDS))
    finally:
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        if not muted:
            xbmc.executebuiltin("Mute")

    # The service releases on its own tick, not the moment playback stops.
    if not _wait(monitor, RELEASE_WAIT,
                 lambda: len(client.active_sessions()) <= before):
        raise Problem("played, but the stream slot was still open %d s after "
                      "stopping" % RELEASE_WAIT)
    return True, "%d s of decrypted picture, stream slot released" % PLAY_SECONDS


def check_home(client):
    rows = client.home_rows()
    if not rows:
        raise Problem("no rows on Home")
    cards = sum(len(row.get("cards") or []) for row in rows)
    return rows, "%d rows, %d titles" % (len(rows), cards)


def check_details(client, rows):
    """The page of the first title on Home that is not a live channel"""
    cards = [card for row in rows for card in row.get("cards") or [] if card.get("path")]
    if not cards:
        raise Problem("no title with a page")
    card = next((c for c in cards if not c.get("is_live")), cards[0])
    if not client.details([card["path"]]):
        raise Problem("no details in the answer")
    return True, "details arrive"


def check_channels(client):
    raw = client.live_channels()
    playable = [card for card in (parse.card(c, client) for c in raw) if card and card.get("path")]
    if not playable:
        raise Problem("no channel with a stream path, of %d" % len(raw))
    return playable, "%d channels, %d playable" % (len(raw), len(playable))


def check_guide(client):
    channels = client.guide_channels()
    ids = [c.get("id") for c in channels if c.get("id")][:GUIDE_CHANNELS]
    if not ids:
        raise Problem("no guide channels")
    now = int(time.time() * 1000)
    rows = client.guide(ids, now, now + GUIDE_HOURS * 3600 * 1000)
    programmes = sum(len((row or {}).get("programs") or []) for row in rows)
    if not programmes:
        raise Problem("no programmes for %d channels" % len(ids))
    return True, "%d channels, %d programmes in the next %d h for %d" % (
        len(channels), programmes, GUIDE_HOURS, len(ids))


def check_stream(client, channel):
    """The add-on's own stream request and pick, then one GET of the manifest.

    The licence server is not asked, nothing is played, and the stream slot is
    given straight back."""
    response = client.stream(channel["path"])
    poll_key = (response.get("sessionInfo") or {}).get("streamPollKey") or ""
    try:
        status = response.get("streamStatus") or {}
        if status.get("hasAccess") is False:
            raise Problem("the subscription does not include the first channel")
        picked = playback._pick(response.get("streams"))  # pylint: disable=protected-access
        if not picked:
            raise Problem("no playable stream")
        manifest = requests.get(picked["url"], timeout=api_mod.TIMEOUT,
                                headers={"User-Agent": auth.USER_AGENT, "Origin": auth.ORIGIN,
                                         "Referer": auth.ORIGIN + "/"})
        manifest.raise_for_status()
        head = manifest.text.lstrip()[:200]
        if "<MPD" in head or head.startswith("<?xml"):
            kind = "DASH"
        elif head.startswith("#EXTM3U"):
            kind = "HLS"
        else:
            raise Problem("not a manifest, HTTP %d" % manifest.status_code)
        licence = (picked.get("keys") or {}).get("licenseKey")
        return True, "%s manifest, %d, %s" % (
            kind, manifest.status_code, "Widevine licence address, not asked" if licence else "no licence")
    finally:
        if poll_key:
            try:
                client.end_session(poll_key)
            except Exception as exc:  # The slot times out by itself; the log says why
                xbmc.log("[%s] test, giving the stream slot back: %s %s"
                         % (ADDON_ID, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)
