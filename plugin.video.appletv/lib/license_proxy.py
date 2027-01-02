"""Local Widevine license proxy for Apple's JSON-wrapped licence exchange.

InputStream Adaptive can only POST a raw Widevine challenge and read a raw
licence back. Apple's licence server (``.../wa/fpsRequest``) instead expects the
challenge wrapped in a JSON envelope and returns the licence wrapped too::

    request : {"streaming-request":{"version":1,"streaming-keys":[
                 {"lease-action":"start","id":1,"challenge":"<b64 challenge>",
                  "key-system":"com.widevine.alpha","uri":"skd://...",
                  "adamId":"...","isExternal":true}]}}
    response: {"streaming-response":{"streaming-keys":[
                 {"license":"<b64 licence>","id":1, ...}]}}

This tiny localhost HTTP server sits between ISA and Apple: ISA posts the raw
challenge here, we wrap it, add the auth headers, forward it to Apple, unwrap the
licence and hand the raw bytes back to ISA. The per-playback context (tokens,
skd uri, adamId) is read from a file written by the plugin just before playback.
"""

import base64
import hmac
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlparse, parse_qs, unquote

import requests

from . import kodiutils

FPS_URL = "https://play-edge.itunes.apple.com/WebObjects/MZPlayLocal.woa/wa/fpsRequest"
CONTEXT_FILE = "playback_context.json"
BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 57812

# A per-session secret every proxy request must carry (query parameter "k").
# The proxy is bound to localhost, but "localhost" still includes every other
# process on the box AND any web page open in a browser there: a page can issue
# a cross-origin GET to http://127.0.0.1:<port>/manifest?m=1&u=<attacker-url>
# and the proxy would fetch that url with the account's Apple bearer +
# media-user-token attached, leaking them. The secret is minted by the service
# (start()) and published in license_proxy.json, which only same-user local code
# can read -- a remote web page cannot -- so a forged request cannot guess it
# and is rejected. Set in the service process; read from the file in the plugin.
_SECRET = None

# Apple publishes per-episode markers in the master playlist as
# EXT-X-SESSION-DATA tags (com.apple.hls.*). Parsed each time the master is
# served -- one play at a time, so module globals suffice -- into:
#   _SKIP_MARKERS : the Skip Intro / Skip Recap / Next-episode button points
#   _START_MARKERS: where to begin playback (skip the intro ident; Apple resume)
# Reset to {} for a master that carries none.
_SKIP_MARKERS = {}
_START_MARKERS = {}


def _session_data(text):
    out = {}
    for m in re.finditer(
            r'#EXT-X-SESSION-DATA:DATA-ID="(com\.apple\.hls\.[^"]+)",'
            r'VALUE="([^"]*)"', text):
        out[m.group(1)] = m.group(2)
    return out


def _num(data, key):
    try:
        return float(data[key])
    except (KeyError, ValueError, TypeError):
        return None


def _parse_skip_markers(data):
    marks = {}
    try:
        count = int(float(data.get("com.apple.hls.skip.count", "0")))
    except (ValueError, TypeError):
        count = 0
    for i in range(count):
        typ = (data.get("com.apple.hls.skip.%d.type" % i) or "").lower()
        start = _num(data, "com.apple.hls.skip.%d.start" % i)
        target = _num(data, "com.apple.hls.skip.%d.target" % i)
        # skipbuttons jumps to the second value, so pass the skip target as the
        # "end"; drop a marker under a second as noise.
        if typ in ("intro", "recap") and start is not None \
                and target is not None and target - start >= 1:
            marks[typ] = (start, target)
    credits = _num(data, "com.apple.hls.up-next.start")
    if credits is not None and credits > 60:
        marks["credits"] = credits
    return marks


def _parse_start_markers(data):
    marks = {}
    # Where content proper begins (after Apple's intro ident bumper): the
    # explicit resume-after-summary time, else the pre-roll's own length.
    pre = _num(data, "com.apple.hls.video-summary-resume-time")
    if pre is None:
        pre = _num(data, "com.apple.hls.pre-roll.duration")
    if pre is not None and pre >= 2:
        marks["pre_roll_end"] = pre
    watched = _num(data, "com.apple.hls.watched.time")
    if watched is not None:
        marks["watched_time"] = watched
    dur = _num(data, "com.apple.hls.feature.duration")
    if dur:
        marks["duration"] = dur
    return marks


def skip_markers():
    """The last master's skip markers, as skipbuttons wants:
    {"intro": (start, target), "recap": (start, target), "credits": start}."""
    return dict(_SKIP_MARKERS)


def start_markers():
    """Where to start playback for the last master, in seconds:
    {"pre_roll_end", "watched_time", "duration"}. pre_roll_end skips Apple's
    intro ident; watched_time is Apple's own resume position."""
    return dict(_START_MARKERS)


def start_markers_from_master(text):
    """Parse the start markers out of a master playlist's text directly.

    The plugin already fetches the master before playback (to collect the
    Widevine keys), so it can learn the pre-roll length up front and hand Kodi
    a start offset -- a seek on open -- instead of the service seeking after
    playback has begun."""
    try:
        return _parse_start_markers(_session_data(text or ""))
    except Exception:
        return {}


def _context():
    return kodiutils.read_json(CONTEXT_FILE, default={}) or {}


def _is_live(ctx):
    """A live event names its key parameters service-id/reference-id.

    Apple licenses a live event's keys per tier-band, not per tier, and for at
    least some events (an F1 session was captured doing exactly this) the low
    band's content key is simply not granted -- the key server answers -1004 --
    while the HD band (720/1080 H.264) is. The web client plays that HD band, so
    the addon has to reach it too rather than sit on the SD tier it uses for
    on-demand titles.
    """
    fp = ctx.get("fps_params") or {}
    return bool(fp.get("service-id") or fp.get("reference-id"))


# The device's Widevine security level, probed once per service run. "L1" means
# hardware-backed Widevine (decrypt + decode inside the TEE): Apple's licence
# server grants the HD tiers there, so the height cap can be lifted
# automatically. Software Widevine reports "L3" and stays on the SD tier the
# web player uses. Probed via Kodi's own xbmcdrm (MediaDrm on Android); on
# systems without a DRM stack the probe fails harmlessly and reports unknown.
_WV_LEVEL = None
WIDEVINE_UUID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"


def widevine_level():
    global _WV_LEVEL
    if _WV_LEVEL is not None:
        return _WV_LEVEL
    level = ""
    try:
        import xbmcdrm
        session = xbmcdrm.CryptoSession(
            WIDEVINE_UUID, "AES/CBC/NoPadding", "HmacSHA256")
        level = (session.GetPropertyString("securityLevel") or "").strip()
    except Exception as exc:
        kodiutils.log("Widevine level probe unavailable: %s" % exc)
    _WV_LEVEL = level or "unknown"
    kodiutils.log("Widevine security level: %s" % _WV_LEVEL)
    return _WV_LEVEL


def encrypted_height_cap(live):
    """The height ceiling the manifest proxy applies to the encrypted path.

    Shared with api.py's key collection so a key is only collected from a tier
    that will actually be served. The two MUST agree: when they diverged (key
    collection capped at 360/540 while the proxy served the L1 1080 tier) an L1
    device asked to decrypt a tier whose key was never collected -> kNoKey.

        on-demand  L3 -> max_height (default 540)
        on-demand  L1 -> 1080 when the cap is in the SD range (<=540)
        live          -> live_max_height (default 1080), the single licensed band
    """
    if live:
        return kodiutils.get_setting_int("live_max_height", 1080)
    max_h = kodiutils.get_setting_int("max_height", 540)
    # Hardware (L1) Widevine is granted the HD tiers, so lift an SD-range cap
    # (the 540 default, or a 360 saved by an older build) to the 1080 tier.
    if max_h and max_h <= 540 and widevine_level() == "L1":
        max_h = 1080
    return max_h


def hdcp_allowed():
    """Which HDCP-LEVEL tiers the current Widevine level can actually play.

    Apple tags every master-playlist variant with HDCP-LEVEL -- NONE (no output
    protection), TYPE-0 (HDCP 1.x) or TYPE-1 (HDCP 2.2) -- and flags the tier's
    content key output-restricted to match. A CDM that cannot attest the
    required protected path gets kNoKey on that key, so the playable ceiling is
    the highest tier whose HDCP-LEVEL the CDM can satisfy:

        L3 software CDM   -> NONE            (~540p, the desktop/mobile ceiling)
        L1 hardware CDM   -> NONE + TYPE-0   (up to 1080p SDR)

    TYPE-1 (4K and HDR/Dolby Vision) needs HDCP 2.2 on the display and is left
    out even on L1 -- those tiers are HEVC/DV, already gated by avc_only/sdr_only.

    Measured against a captured master playlist (2026-08-30, tvs.vds.4105):
    HDCP=NONE topped out at 862x466, TYPE-0 carried 564/704/1038, TYPE-1 carried
    2076 -- and both desktop L3 and Firefox-on-Android played the 466 tier, the
    top of NONE.
    """
    if widevine_level() == "L1":
        return {"NONE", "TYPE-0"}
    return {"NONE"}


# Widevine keys discovered while serving variant playlists, keyed by key id.
# A title has a separate key per variant/rendition and the master playlist can
# list hundreds of them, so the set collected up front is not complete: record
# every key the proxy actually serves, and the licence handler can then always
# match the exact key a challenge asks for. Both handlers run in the service
# process, so a module-level dict is shared between them.
_DISCOVERED_KEYS = {}
# The last master manifest served, so a new play (a different master url) can
# clear keys discovered for the previous one -- a live event rotates its keys
# per play, and a stale one standing in gives -1002/-1004.
_LAST_MASTER = None
# Streaming leases taken this playback: each successful licence request, kept so
# it can be released on stop. The web client releases a lease by re-sending the
# very same request with lease-action changed from "start" to "stop" (the
# challenge and key params are otherwise identical, and Apple accepts the
# replay), which frees the session against the account's concurrent-stream
# limit. Filled and drained in the service process.
_ACTIVE_LEASES = []

# The master the plugin fetched to build the subtitles, for the proxy to serve
# the player too. Apple builds each master fetch with its own pre-roll (ident,
# promos, recap; a promo slot is filled per request, and lengths were seen to
# change between fetches), each with its own playlist addresses, while one
# address always returns the same playlist. Video and subtitles from two
# fetches can therefore have different timelines, putting every subtitle late
# or early by the difference (#147: about 50 s on Tehran S1E2); from one
# fetch they match.
SHARED_MASTER = "shared_master.json"
SHARED_MASTER_AGE = 300     # seconds: the player asks within the play's start


def share_master(url, text):
    try:
        kodiutils.write_json(SHARED_MASTER, {"url": url, "text": text, "t": time.time()})
    except Exception as exc:
        kodiutils.log_error("Could not keep the master for the player: %s" % type(exc).__name__)


def _shared_master(url):
    """The plugin's master for this address, if it is fresh; else None."""
    data = kodiutils.read_json(SHARED_MASTER, default=None) or {}
    if data.get("url") != url or time.time() - float(data.get("t") or 0) > SHARED_MASTER_AGE:
        return None
    return data.get("text") or None


def pre_roll_seconds(text):
    """The pre-roll's length a master states, in seconds; 0.0 if none."""
    m = re.search(r'DATA-ID="com\.apple\.hls\.pre-roll\.duration",VALUE="([0-9.]+)"', text or "")
    return float(m.group(1)) if m else 0.0


def pre_roll_total(text):
    """The pre-roll's length Apple states in a master (com.apple.hls.
    pre-roll.duration), as text for the log; "none" if it states none."""
    m = re.search(r'DATA-ID="com\.apple\.hls\.pre-roll\.duration",VALUE="([0-9.]+)"', text or "")
    return ("%s s" % m.group(1)) if m else "none"

# Test connection plays a title for a few seconds and reads how its licence
# and the release of its stream slot went: the proxy runs in the service, so
# the result is handed over in a home-window property, as JSON
# {"ok": bool, "detail": short text, "t": time}. Only codes and counts, never
# Apple's own text.
TEST_LICENCE = "plugin.video.appletv.test.licence"
TEST_RELEASE = "plugin.video.appletv.test.release"


def note_for_test(name, ok, detail):
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(name, json.dumps(
            {"ok": bool(ok), "detail": detail, "t": time.time()}))
    except Exception:
        pass

# Apple refuses a content key with status -1004. For a stream we are entitled to
# and have already capped to the HD band (the SD band's own -1004 is handled by
# not requesting it), the remaining cause is the account's concurrent-stream
# limit -- the web client shows its own "too many devices" error in exactly this
# spot. To ISA the refusal is just a failed DRM session, so the user is told
# plainly. Throttled: ISA requests a key per stream, so a limited account would
# otherwise fire the notice several times for one play.
STREAM_LIMIT_STATUS = -1004
_LAST_LIMIT_NOTICE = 0.0

# An iTunes purchase's key is refused with -1020 when the streaming-keys object
# carries fields Apple's own client does not send (svcId, isExternal, guid). The
# proxy now sends the lean body Apple sends (adamId only, plus rental-id for a
# rental), which is what clears it. A -1020 that survives that means a bad or
# missing store session, or the title is not owned on this Apple ID -- shown to
# the user plainly rather than as a generic DRM error. Throttled like the
# stream-limit notice. (See docs/itunes-library.md.)
ITUNES_KEYBAG_STATUS = -1020
_LAST_ITUNES_NOTICE = 0.0


def _warn_stream_limit():
    global _LAST_LIMIT_NOTICE
    now = time.monotonic()
    if now - _LAST_LIMIT_NOTICE < 20:
        return
    _LAST_LIMIT_NOTICE = now
    try:
        kodiutils.notify(kodiutils.localize(32097), time_ms=8000)
    except Exception as exc:
        kodiutils.log_error("Could not show streaming-limit notice: %s" % exc)


def _warn_itunes_keybag():
    global _LAST_ITUNES_NOTICE
    now = time.monotonic()
    if now - _LAST_ITUNES_NOTICE < 20:
        return
    _LAST_ITUNES_NOTICE = now
    try:
        kodiutils.notify(kodiutils.localize(32103), time_ms=9000)
    except Exception as exc:
        kodiutils.log_error("Could not show iTunes DRM notice: %s" % exc)


def release_leases(timeout=15):
    """Tell Apple each lease taken this playback has stopped. Best effort.

    Mirrors the web client's stop: the start request sent back with
    lease-action "stop". Run when playback ends, and again on shutdown for a
    stream still playing when Kodi quits, so a closed live stream does not keep
    counting against the concurrent-stream limit until it times out. A short
    timeout is used on shutdown so it cannot hold Kodi's quit up for long.
    """
    leases, _ACTIVE_LEASES[:] = list(_ACTIVE_LEASES), []
    results = []
    for lease in leases:
        try:
            key = dict(lease["key"])
            key["lease-action"] = "stop"
            envelope = {"streaming-request": {"version": 1,
                                              "streaming-keys": [key]}}
            resp = requests.post(lease["url"], data=json.dumps(envelope),
                                 headers=lease["headers"], timeout=timeout)
            kodiutils.log("Lease released (%s) -> HTTP %s"
                          % (key.get("service-id") or key.get("svcId") or "vod",
                             resp.status_code))
            results.append("HTTP %s" % resp.status_code)
        except Exception as exc:
            kodiutils.log_error("Lease release failed: %s" % type(exc).__name__)
            results.append(type(exc).__name__)
    if results:
        # One note for the play's slots (video and audio have one each)
        note_for_test(TEST_RELEASE, all(r == "HTTP 200" for r in results),
                      ", ".join(results))


def variant_unwanted(tag, max_h, sdr_only, avc_only, allowed_hdcp=None):
    """Drop variants the CDM will refuse or the player cannot show.

    Apple keys each quality tier separately and the higher tiers demand output
    protection this system cannot provide: the CDM reports the key as output
    restricted (OnSessionKeysChange status 3) and the DRM session fails. Dolby
    Vision variants are dropped as well because Kodi decodes them as plain
    HEVC, which renders with badly shifted colours.

    Shared with the key collector, which must read its keys from the very
    variants that survive here -- a key belonging to a tier that is never
    played is of no use.
    """
    # HDCP-driven ceiling. Apple tags each variant with the output protection
    # its key demands (HDCP-LEVEL); a tier the CDM cannot satisfy comes back
    # kNoKey and stalls the DRM session, so drop it here rather than let ISA
    # pick it. Only when the attribute is actually present -- a manifest without
    # HDCP-LEVEL falls back to the height cap below, so this never nukes a
    # manifest that does not carry the tag. See hdcp_allowed().
    if allowed_hdcp is not None:
        hdcp = re.search(r'HDCP-LEVEL=([A-Z0-9-]+)', tag)
        if hdcp and hdcp.group(1) not in allowed_hdcp:
            return True
    res = re.search(r'RESOLUTION=\d+x(\d+)', tag)
    if max_h and res and int(res.group(1)) > max_h:
        return True
    codecs = re.search(r'CODECS="([^"]+)"', tag)
    if sdr_only:
        video_range = re.search(r'VIDEO-RANGE=([A-Z]+)', tag)
        if video_range and video_range.group(1) != "SDR":
            return True
        if codecs and re.search(r'\bdv(h[e1]|av)', codecs.group(1)):
            return True
    if avc_only and codecs:
        # Encrypted video is decoded by the CDM, whose decoder handles H.264
        # only: an HEVC variant makes ISA report "ToCdmVideoCodec: Unknown
        # video codec 5". Apple publishes H.264 alongside HEVC at every tier.
        video_codec = codecs.group(1).split(",")[0]
        if not video_codec.startswith("avc"):
            return True
    return False


def kid_from_data_uri(uri):
    """Extract the 16-byte Widevine key id (hex) from a key's data: URI PSSH."""
    try:
        if "base64," not in uri:
            return None
        pssh = base64.b64decode(
            kodiutils.b64_padded(unquote(uri.split("base64,", 1)[1])))
        # WidevinePsshData: key_id is field 2 -> tag 0x12, length 0x10 (16).
        i = pssh.find(b"\x12\x10")
        if i >= 0 and len(pssh) >= i + 18:
            return pssh[i + 2:i + 18].hex()
    except Exception:
        pass
    return None


def _strip_key_info(uri):
    """A key's data: URI without Apple's non-standard keyInfo= parameter.

    Apple emits data:text/plain;keyInfo=<blob>;base64,<pssh>. keyInfo= is not
    a data URI parameter: RFC 2397 allows only the media type and its own
    parameters before the ";base64" marker. inputstream.adaptive reads that
    header strictly, so the extra parameter is carried into what it decodes
    and the PSSH it extracts is malformed -- it asks for a licence with a key
    id it never managed to read.

    Only the PSSH is of any use to ISA, so the parameter is dropped from the
    copy it is served. Anything else in the URI, the payload included, is
    passed through exactly as Apple sent it.
    """
    head, sep, payload = uri.partition("base64,")
    if not sep:
        return uri
    return re.sub(r";keyInfo=[^;]*", "", head) + sep + payload


def _license_key_ids(licence):
    """Best-effort list of the key ids a Widevine licence carries.

    Used for diagnostics only: in the License protobuf each key entry starts
    with field 1 (tag 0x0a) holding a 16-byte id, so collect those. Apple's key
    ids end in ASCII padding, which makes the real ones easy to recognise.
    """
    ids = []
    pos = 0
    while len(ids) < 8:
        pos = licence.find(b"\x0a\x10", pos)
        if pos < 0:
            break
        candidate = licence[pos + 2:pos + 18]
        if len(candidate) == 16:
            hexed = candidate.hex()
            if hexed not in ids:
                ids.append(hexed)
        pos += 2
    return ids


def _patch_tenc_kid(data, kid_hex):
    """Replace an all-zero default_KID in every tenc box with the real key id.

    tenc payload: version(1) flags(3) reserved(1) reserved/blocks(1)
    default_isProtected(1) default_Per_Sample_IV_Size(1) default_KID(16),
    so the key id starts 12 bytes after the 'tenc' fourcc.
    """
    try:
        kid = bytes.fromhex(kid_hex)
    except (ValueError, TypeError):
        return data, 0
    if len(kid) != 16:
        return data, 0

    out = bytearray(data)
    patched = 0
    pos = 0
    while True:
        pos = out.find(b"tenc", pos)
        if pos < 0:
            break
        start = pos + 12
        if start + 16 <= len(out) and out[start:start + 16] == b"\x00" * 16:
            out[start:start + 16] = kid
            patched += 1
        pos += 4
    return bytes(out), patched


def _encode_url(url):
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_url(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # silence default stderr logging

    def _authorized(self, query):
        """Reject any request that does not carry this session's secret.

        Closes the localhost boundary: only code that can read
        license_proxy.json (same-user local processes -- the plugin) knows the
        secret, so a forged request from a web page or another app is refused
        before any Apple credential is attached or any url is fetched.
        """
        want = _SECRET
        if not want:
            # Secret not yet minted (should not happen once start() ran): fail
            # closed rather than serve an unauthenticated request.
            return False
        got = query.get("k", [""])[0]
        return hmac.compare_digest(str(got), str(want))

    # -- manifest proxy: add the KEYID that Apple omits -------------------

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/manifest", "/init"):
            self.send_response(404)
            self.end_headers()
            return
        query = parse_qs(parsed.query)
        if not self._authorized(query):
            self.send_response(403)
            self.end_headers()
            return
        try:
            target = _decode_url(query.get("u", [""])[0])
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        if parsed.path == "/init":
            self._serve_init(target, query.get("kid", [""])[0])
            return

        ctx = _context()
        is_master = "u=" in parsed.query and parse_qs(parsed.query).get("m", ["0"])[0] == "1"
        is_clear = parse_qs(parsed.query).get("c", ["0"])[0] == "1"
        # A master for a url not seen before means a new play: drop the keys
        # discovered for the last one so a live event's rotated keys cannot
        # linger. The master is served before any variant, so this clears
        # before this play's keys are collected.
        global _LAST_MASTER
        if is_master and target != _LAST_MASTER:
            _DISCOVERED_KEYS.clear()
            # A new play: any leases still recorded belong to a stream that was
            # not released (Kodi killed playback without a stop event); drop
            # them so they are not released against the wrong session.
            _ACTIVE_LEASES[:] = []
            _LAST_MASTER = target
        headers = {
            "User-Agent": ctx.get("user_agent") or "Mozilla/5.0",
            "Origin": "https://tv.apple.com",
            "Referer": "https://tv.apple.com/",
        }
        # The top-level manifest is token-authenticated by header; the variant
        # playlists are authenticated by the token in their URL and the web
        # player sends no auth headers for them.
        if is_master:
            if ctx.get("bearer"):
                headers["authorization"] = "Bearer " + ctx["bearer"]
            if ctx.get("media_user_token"):
                headers["media-user-token"] = ctx["media_user_token"]

        try:
            shared = _shared_master(target) if is_master else None
            if shared:
                text = shared
                kodiutils.log("Manifest proxy: master shared with the subtitles "
                              "(pre-roll %s)" % pre_roll_total(text))
            else:
                resp = requests.get(target, headers=headers, timeout=30)
                if resp.status_code != 200:
                    kodiutils.log_error("Manifest proxy %s -> HTTP %s"
                                        % ("master" if is_master else "variant", resp.status_code))
                    self.send_response(resp.status_code)
                    self.end_headers()
                    return
                text = resp.text
                if is_master:
                    kodiutils.log("Manifest proxy: master fetched (pre-roll %s)"
                                  % pre_roll_total(text))
            body = self._rewrite(text, target, is_clear).encode("utf-8")
        except Exception as exc:
            kodiutils.log_error("Manifest proxy error: %s" % type(exc).__name__)
            self.send_response(502)
            self.end_headers()
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError):
            # InputStream Adaptive abandons a playlist request when it switches
            # representation; nothing is wrong, so do not log a traceback.
            pass

    def _serve_init(self, target, kid_hex):
        """Serve an init segment with the real key id patched into its tenc box.

        Apple ships default_KID as sixteen zero bytes. InputStream Adaptive
        takes the key id for every sample straight from tenc, and its only
        fallback triggers on an *empty* key id, not an all-zero one, so it asks
        the CDM to decrypt with a key that was never licensed ("kNoKey"). The
        real key id is in the manifest's key PSSH, so write it into tenc here.
        """
        ctx = _context()
        headers = {
            "User-Agent": ctx.get("user_agent") or "Mozilla/5.0",
            "Origin": "https://tv.apple.com",
            "Referer": "https://tv.apple.com/",
        }
        try:
            resp = requests.get(target, headers=headers, timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("Init segment proxy -> HTTP %s" % resp.status_code)
                self.send_response(resp.status_code)
                self.end_headers()
                return
            data, patched = _patch_tenc_kid(resp.content, kid_hex)
            kodiutils.log("Init segment %s: patched %d tenc KID(s) -> %s"
                          % (target.rsplit("/", 1)[-1][:48], patched, kid_hex))
        except Exception as exc:
            kodiutils.log_error("Init segment proxy error: %s" % type(exc).__name__)
            self.send_response(502)
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _rewrite(self, text, base_url, clear=False):
        """Route child playlists through the proxy and add KEYID to key lines.

        InputStream Adaptive takes a stream's key id from the KEYID attribute of
        #EXT-X-KEY, falling back to parsing the PSSH. Apple sends no KEYID and
        its v0 PSSH carries the key id inside the Widevine protobuf, which ISA's
        PSSH parser does not read, so the key id ends up empty and the CDM is
        asked to decrypt with an all-zero KID ("kNoKey"). The key id is
        recoverable from the PSSH, so add it here as KEYID.
        """
        is_master = "#EXT-X-STREAM-INF" in text
        if is_master:
            return self._rewrite_master(text, base_url, clear)

        tagged = 0
        mapped = 0
        dropped = 0
        cur_kid = None
        out = []
        lines = text.splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            index += 1
            s = line.strip()
            if True:
                if s.startswith("#EXT-X-KEY"):
                    if "urn:uuid:edef8ba9" in s:
                        uri_match = re.search(r'URI="([^"]+)"', s)
                        cur_kid = kid_from_data_uri(uri_match.group(1)) if uri_match else None
                        if cur_kid:
                            # Remember this variant's key so the licence handler
                            # can match challenges for variants that were not
                            # scanned before playback started.
                            _DISCOVERED_KEYS[cur_kid] = uri_match.group(1)
                        fixed = self._add_keyid(s)
                        if fixed != s:
                            tagged += 1
                        out.append(fixed)
                        continue
                    if "METHOD=NONE" in s:
                        cur_kid = None  # clear section (Apple's intro chapters)
                if s.startswith("#EXT-X-MAP"):
                    if cur_kid:
                        # Route the init segment through the proxy so its
                        # all-zero tenc default_KID can be replaced with the
                        # real key id.
                        out.append(re.sub(
                            r'URI="([^"]+)"',
                            lambda m: 'URI="%s"' % self._init_proxied(
                                m.group(1), base_url, cur_kid), s))
                        mapped += 1
                        continue
                    # With no key there is nothing to patch, but the URI still
                    # has to be made absolute: this playlist is served from the
                    # proxy, so a relative one resolves against the proxy and
                    # 404s. Losing the init segment costs the MOOV atom, and
                    # ISA then reports the stream as having no extradata.
                    out.append(re.sub(
                        r'URI="([^"]+)"',
                        lambda m: 'URI="%s"' % urljoin(base_url, m.group(1)), s))
                    continue
                # Media segment URLs stay pointed at Apple's CDN.
                if s and not s.startswith("#"):
                    out.append(urljoin(base_url, s))
                    continue
            out.append(line)
        kodiutils.log("Manifest proxy: variant served, %d KEYID added, "
                      "%d init segment(s) routed" % (tagged, mapped))
        return "\n".join(out) + "\n"

    def _rewrite_master(self, text, base_url, clear=False):
        """Rewrite the master playlist, capping the tiers to what the CDM can play.

        Apple uses a different content key per quality tier and tags each
        variant with an HDCP-LEVEL. A software (L3) Widevine CDM is granted the
        higher tiers' keys but flags them output-restricted and refuses to use
        them, which surfaces as kNoKey; a hardware (L1) CDM can use the HD
        (TYPE-0) tiers. So variants are dropped by HDCP-LEVEL -- NONE (~540p) on
        L3, NONE+TYPE-0 (up to 1080p) on L1 -- with a height cap as the fallback
        for a manifest that carries no HDCP-LEVEL tag.

        Renditions referenced only by dropped variants are removed too, so ISA
        does not report "Cannot find variant for AUDIO GROUP-ID".
        """
        global _SKIP_MARKERS, _START_MARKERS
        try:
            sd = _session_data(text)
            _SKIP_MARKERS = _parse_skip_markers(sd)
            _START_MARKERS = _parse_start_markers(sd)
            if _SKIP_MARKERS or _START_MARKERS:
                kodiutils.log("Master markers: skip=%s start=%s"
                              % (_SKIP_MARKERS, _START_MARKERS))
        except Exception as exc:
            _SKIP_MARKERS, _START_MARKERS = {}, {}
            kodiutils.log("Master marker parse failed: %s" % type(exc).__name__)
        # Two of the three limits exist to keep the Widevine CDM happy: it
        # refuses the higher tiers' keys and cannot decode HEVC. An unencrypted
        # stream never reaches the CDM, so it plays at whatever quality and
        # codec Apple offers.
        #
        # The dynamic-range limit is not one of those. Kodi decodes Dolby
        # Vision Profile 5 as plain HEVC and renders it with badly shifted
        # colours -- a trailer came out magenta -- and that happens whether or
        # not the stream was encrypted, so it stays in force here.
        # HDCP-LEVEL cap, computed below for the encrypted on-demand path only.
        # None means "do not filter by HDCP": the clear path never reaches the
        # CDM, and live is a single licensed band left on its numeric cap until
        # verified.
        allowed_hdcp = None
        if clear:
            max_h, avc_only = 0, False
            sdr_only = kodiutils.get_setting_bool("sdr_only", True)
        else:
            # The height ceiling for the encrypted path, computed once in
            # encrypted_height_cap() so api.py's key collection uses the exact
            # same number -- a key is only collected from a tier that will be
            # served (L3 ~540, L1 up to 1080, live its single licensed band).
            # 540 is the on-demand L3 default because that is the ceiling the
            # software CDM can use: Apple grants the higher tiers but flags
            # their keys output-restricted (OnSessionKeysChange status 3) so an
            # L3 CDM refuses them; the 540 tier's key comes back usable. On L1,
            # the HD tiers licence, so the cap lifts to 1080.
            max_h = encrypted_height_cap(_is_live(_context()))
            sdr_only = kodiutils.get_setting_bool("sdr_only", True)
            avc_only = kodiutils.get_setting_bool("avc_only", True)
            # Cap by the manifest's own HDCP-LEVEL tags too, so the ceiling is
            # what the CDM can decode rather than a fixed number: L3 keeps NONE
            # (~540p), L1 keeps NONE+TYPE-0 (up to 1080p). On-demand only.
            if not _is_live(_context()):
                allowed_hdcp = hdcp_allowed()
        # On-demand WebVTT subtitles are fetched to external files, because ISA
        # lists but never renders Apple's. Drop the renditions here so only the
        # working external copy is offered, not a broken duplicate beside it. A
        # live event has none to drop (its captions are CEA-608 in the video).
        drop_subs = (not _is_live(_context())
                     and kodiutils.get_setting_bool("external_subs", True))
        lines = text.splitlines()

        def unwanted(tag):
            return variant_unwanted(tag, max_h, sdr_only, avc_only, allowed_hdcp)

        too_tall = unwanted

        # First pass: decide which variants survive and which groups they use.
        keep_variant = {}
        groups = set()
        for i, line in enumerate(lines):
            s = line.strip()
            if s.startswith("#EXT-X-STREAM-INF"):
                keep = not too_tall(s)
                keep_variant[i] = keep
                if keep:
                    for attr in ("AUDIO", "SUBTITLES", "CLOSED-CAPTIONS"):
                        m = re.search(r'%s="([^"]+)"' % attr, s)
                        if m:
                            groups.add(m.group(1))

        out = []
        dropped = 0
        index = 0
        while index < len(lines):
            line = lines[index]
            s = line.strip()
            index += 1
            if s.startswith("#EXT-X-STREAM-INF"):
                if not keep_variant.get(index - 1, True):
                    dropped += 1
                    if index < len(lines):
                        index += 1  # skip this variant's URI line
                    continue
            elif s.startswith("#EXT-X-I-FRAME-STREAM-INF"):
                if too_tall(s):
                    dropped += 1
                    continue
            elif s.startswith("#EXT-X-MEDIA"):
                if drop_subs and "TYPE=SUBTITLES" in s:
                    continue  # replaced by the external subtitle file
                # Demote the audio-description ("described video") narration.
                # For each language Apple ships the main mix and a
                # describes-video narration in the same audio group and marks
                # BOTH renditions DEFAULT=YES,AUTOSELECT=YES (captured
                # manifests confirm the accessibility characteristic is the
                # only discriminator), so the player can land on the narration
                # instead of the main audio -- observed happening on Android.
                # Clearing the narration's flags leaves the main mix as the
                # only default while the track stays selectable by hand.
                if ("TYPE=AUDIO" in s
                        and "public.accessibility.describes-video" in s):
                    line = (line.replace("DEFAULT=YES", "DEFAULT=NO")
                            .replace("AUTOSELECT=YES", "AUTOSELECT=NO"))
                    s = line.strip()
                m = re.search(r'GROUP-ID="([^"]+)"', s)
                # Drop a rendition whose group no surviving variant uses -- not
                # only when a height cap dropped variants, but also when avc_only
                # / sdr_only did. Apple's ac3/atmos audio groups belong to the
                # HEVC/Dolby Vision variants, so with H.264-only on (or those
                # variants otherwise removed) keeping their renditions makes ISA
                # log "Cannot find variant for AUDIO GROUP-ID" for each one.
                if m and groups and m.group(1) not in groups:
                    continue  # rendition only used by variants we removed

            if s.startswith("#") and 'URI="' in s:
                out.append(re.sub(
                    r'URI="([^"]+)"',
                    lambda m: 'URI="%s"' % self._proxied(m.group(1), base_url), s))
            elif s and not s.startswith("#"):
                out.append(self._proxied(s, base_url))
            else:
                if drop_subs and s.startswith("#EXT-X-STREAM-INF"):
                    # Drop the reference to the subtitle group removed above, so
                    # ISA does not warn about a group it can no longer resolve.
                    line = re.sub(r',?\s*SUBTITLES="[^"]*"', '', line)
                out.append(line)

        kodiutils.log("Manifest proxy: master served, height cap=%s, %d variant(s) dropped"
                      % (max_h or "none", dropped))
        return "\n".join(out) + "\n"

    def _init_proxied(self, url, base_url, kid):
        return "http://%s:%d/init?kid=%s&k=%s&u=%s" % (
            BIND_HOST, _port(), kid, _secret(),
            _encode_url(urljoin(base_url, url)))

    def _add_keyid(self, line):
        if "KEYID=" in line:
            return line
        m = re.search(r'URI="([^"]+)"', line)
        if not m:
            return line
        uri = m.group(1)
        # Serve ISA the URI without Apple's keyInfo= parameter. The original
        # is untouched in _DISCOVERED_KEYS, recorded by the caller before this
        # runs, because the licence request sends it to Apple's key server
        # verbatim and that server does want keyInfo.
        clean = _strip_key_info(uri)
        if clean != uri:
            line = line[:m.start(1)] + clean + line[m.end(1):]
        kid = kid_from_data_uri(uri)
        if not kid:
            kodiutils.log_error("Could not read key id from EXT-X-KEY URI")
            return line
        return line + ',KEYID="0x%s"' % kid

    def _proxied(self, url, base_url):
        return "%s?k=%s&u=%s" % (manifest_endpoint(), _secret(),
                                 _encode_url(urljoin(base_url, url)))

    def do_POST(self):
        if not self._authorized(parse_qs(urlparse(self.path).query)):
            self.send_response(403)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            challenge = self.rfile.read(length)
            license_bytes = self._fetch_license(challenge)
            if license_bytes is None:
                self.send_response(500)
                self.end_headers()
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(license_bytes)))
                self.end_headers()
                self.wfile.write(license_bytes)
            except (ConnectionResetError, BrokenPipeError):
                pass
        except Exception as exc:
            kodiutils.log_error("License proxy error: %s" % type(exc).__name__)
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

    def _fetch_license(self, challenge):
        ctx = _context()
        bearer = ctx.get("bearer")
        mut = ctx.get("media_user_token")
        # An iTunes purchase now licenses with the Apple TV+ pair (bearer +
        # media-user-token) and the lean key body, the same identity TV+ uses --
        # proven by an owned title reaching "License OK" with no store session
        # pasted. So the pair is required here too; only the debug manifest
        # override, which supplies its own stream, is exempt.
        if (not bearer or not mut) and not ctx.get("override"):
            kodiutils.log_error("License proxy missing bearer/media-user-token")
            note_for_test(TEST_LICENCE, False, "no sign-in to send")
            return None

        # Apple needs the data: URI of the exact key this challenge is for
        # (video and audio have different keys); a wrong or missing uri gives a
        # 500. Match by the key id embedded in the challenge, then fall back to
        # the other known keys rather than failing outright.
        # Keys found up front for this play, plus any seen while serving its
        # variants -- but the fresh per-play keys win. A live event reuses a
        # key id across plays with a different contentId each time, so letting
        # a discovered key from an earlier play override this play's fresh one
        # sent a stale uri and earned -1002/-1004. Discovered keys only fill a
        # gap the up-front collection missed, never replace a fresh key.
        wv_keys = dict(ctx.get("wv_keys") or {})
        # Snapshot: _DISCOVERED_KEYS is mutated by other variant-serving threads
        # during live key rotation, and iterating it live raised RuntimeError
        # here -> an intermittent licence 500.
        for kid, uri in list(_DISCOVERED_KEYS.items()):
            wv_keys.setdefault(kid, uri)

        candidates = []
        matched_kid = None
        for kid_hex, kuri in wv_keys.items():
            try:
                if bytes.fromhex(kid_hex) in challenge:
                    matched_kid = kid_hex
                    candidates.append(kuri)
                    break
            except ValueError:
                continue
        for kuri in wv_keys.values():
            if kuri not in candidates:
                candidates.append(kuri)
        if not candidates:
            candidates = [None]
        kodiutils.log("License request: challenge=%d bytes, wants KID=%s, known KIDs=[%s]"
                      % (len(challenge), matched_kid or "UNKNOWN",
                         ", ".join(sorted(wv_keys.keys()))))
        # Which credentials went out matters as much as the challenge did, and
        # a refusal reads very differently depending on whether Apple was told
        # who was asking. Neither value is logged, only whether there is one.
        kodiutils.log("License identity: bearer=%s, media-user-token=%s, "
                      "adamId=%s, svcId=%s, fps_params=%s"
                      % ("yes" if bearer else "NO",
                         "yes" if mut else "NO",
                         ctx.get("adam_id") or "none",
                         ctx.get("svc_id") or "none",
                         sorted((ctx.get("fps_params") or {}).keys()) or "none"))

        url = ctx.get("license_server") or FPS_URL
        # Everything -- Apple TV+, sports and iTunes purchases alike -- licenses
        # with the Apple TV+ identity (bearer + media-user-token) and the lean
        # key body. A purchase reaches "License OK" on this pair with no store
        # session, so there is no separate store-identity path.
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": "https://tv.apple.com",
            "Referer": "https://tv.apple.com/",
            "authorization": "Bearer " + (bearer or ""),
            "x-apple-music-user-token": mut or "",
            "x-apple-renewal": "true",
        }
        last_error = None
        last_status = None
        for attempt, candidate in enumerate(candidates):
            key = {
                "lease-action": "start",
                "id": 1,
                "challenge": base64.b64encode(challenge).decode("ascii"),
                "key-system": "com.widevine.alpha",
            }
            if candidate:
                key["uri"] = candidate
            # A live event names its key parameters differently from a VOD title
            # -- service-id/reference-id (hyphenated) rather than svcId/adamId --
            # and licensing it with the VOD names (or an empty svcId) is what
            # earns -1020 from the linear key server. When Apple's own
            # fpsKeyServerQueryParameters carries the live names, send them
            # verbatim; otherwise keep the VOD-shaped fields exactly as before
            # (a VOD adamId comes from assetAdamId, not necessarily these params).
            fps_params = ctx.get("fps_params") or {}
            if ctx.get("itunes"):
                # An iTunes purchase licenses with the exact lean key object
                # Apple's own client sends: {id, uri, lease-action, key-system,
                # adamId, challenge} (plus rental-id for a rental). The purchase
                # key server (tvs.vds.9023) returns -1020 when the streaming-keys
                # object carries extra fields it does not expect -- sending
                # svcId, isExternal or guid earns the refusal even though the
                # session, ownership and challenge are all valid. Add only
                # adamId (and rental-id) and nothing else.
                if ctx.get("adam_id"):
                    key["adamId"] = ctx.get("adam_id")
                if ctx.get("rental_id"):
                    key["rental-id"] = ctx.get("rental_id")
            elif fps_params.get("service-id") or fps_params.get("reference-id"):
                key.update(fps_params)
            else:
                key["adamId"] = ctx.get("adam_id", "")
                key["isExternal"] = bool(ctx.get("is_external", True))
                key["svcId"] = ctx.get("svc_id", "")
            request = {"version": 1, "streaming-keys": [key]}
            envelope = {"streaming-request": request}
            resp = requests.post(url, data=json.dumps(envelope), headers=headers, timeout=30)
            if resp.status_code != 200:
                last_error = "HTTP %s %s" % (resp.status_code, resp.text[:150])
                continue
            try:
                keys = (resp.json().get("streaming-response", {}) or {}).get("streaming-keys", [])
            except ValueError:
                last_error = "non-JSON response %s" % resp.text[:150]
                continue
            if not keys or "license" not in keys[0]:
                status = keys[0].get("status") if keys else None
                last_status = status
                # -1020 is the FairPlay key server's answer to a request that
                # authenticated but carries no device keybag (kbsync): the
                # session was accepted (HTTP 200, not the 403 an expired one
                # gets) and the key was still refused. For a purchase this is
                # the final wall -- the keybag is a native Apple-device
                # attestation that cannot be produced off the device.
                if status == -1020:
                    last_error = ("status -1020: purchase key server refused. "
                                  "The lean key body (adamId only) is what Apple "
                                  "sends; a surviving -1020 means a bad/missing "
                                  "store session or the title is not owned on "
                                  "this Apple ID")
                else:
                    last_error = "no licence in response (status=%s)" % status
                # Read Apple's own answer rather than infer from the status
                # number: on the first miss, log the full response body and the
                # exact key parameters sent, and the KID this attempt was for.
                if attempt == 0:
                    kodiutils.log("License refused: sent key params=%s, wanted "
                                  "KID=%s; response=%s"
                                  % ({k: v for k, v in key.items()
                                      if k != "challenge"},
                                     matched_kid or "?",
                                     (resp.text or "")[:600]))
                continue
            licence = base64.b64decode(keys[0]["license"])
            kodiutils.log("License OK (attempt %d/%d), contains KIDs=[%s]"
                          % (attempt + 1, len(candidates),
                             ", ".join(_license_key_ids(licence)) or "none found"))
            # Remember this lease so it can be released on stop: the same
            # request, sent back later with lease-action "stop".
            _ACTIVE_LEASES.append({"key": dict(key), "url": url,
                                   "headers": dict(headers)})
            note_for_test(TEST_LICENCE, True,
                          "%d key(s)" % len(_license_key_ids(licence)))
            return licence

        kodiutils.log_error("fpsRequest failed after %d attempt(s): %s"
                            % (len(candidates), last_error))
        # "status -1004" from Apple's answer, else "HTTP 403" and the like:
        # the first two words of the error, never Apple's message.
        note_for_test(TEST_LICENCE, False,
                      "status %s" % last_status if last_status is not None
                      else " ".join((last_error or "no answer").split()[:2]))
        if last_status == STREAM_LIMIT_STATUS:
            _warn_stream_limit()
        elif last_status == ITUNES_KEYBAG_STATUS and ctx.get("itunes"):
            # An owned iTunes title still refused after the lean-body request:
            # point at the store session / ownership rather than a generic error.
            _warn_itunes_keybag()
        return None


class LicenseProxy(object):
    """Threaded localhost proxy; start() once, stays up for the Kodi session."""

    def __init__(self, port=DEFAULT_PORT):
        self.port = port
        self._server = None
        self._thread = None

    def start(self):
        global _SECRET
        try:
            self._server = ThreadingHTTPServer((BIND_HOST, self.port), _Handler)
        except OSError:
            # Port busy: let the OS choose a free one.
            self._server = ThreadingHTTPServer((BIND_HOST, 0), _Handler)
            self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        # Mint this session's proxy secret and publish it with the port, so the
        # plugin (same-user, can read the file) can build authorized URLs while a
        # web page or other app that cannot read the file is refused (403).
        _SECRET = secrets.token_hex(16)
        kodiutils.write_json("license_proxy.json",
                             {"port": self.port, "secret": _SECRET})
        kodiutils.log("License proxy listening on %s:%d" % (BIND_HOST, self.port))
        return self.port

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server = None


def _port():
    info = kodiutils.read_json("license_proxy.json", default={}) or {}
    return info.get("port", DEFAULT_PORT)


def stream_prefix():
    """The start of every URL this addon hands Kodi to play. Other addons run
    local proxies on 127.0.0.1 too (Apple Music on 57813), so the address
    alone does not make a stream ours -- the port does."""
    return "http://%s:%d/" % (BIND_HOST, _port())


def _secret():
    """This session's proxy secret. The service process holds it in memory; the
    plugin process reads it from the file the service published."""
    if _SECRET:
        return _SECRET
    info = kodiutils.read_json("license_proxy.json", default={}) or {}
    return info.get("secret", "")


def license_url():
    """URL the plugin points ISA at, using the port the service published."""
    return "http://%s:%d/widevine?k=%s" % (BIND_HOST, _port(), _secret())


def manifest_endpoint():
    return "http://%s:%d/manifest" % (BIND_HOST, _port())


def manifest_url(real_url, clear=False):
    """Proxy URL for the top-level manifest (m=1 marks it as the master).

    clear=1 says the stream carries no Widevine keys, so the quality filter
    -- which exists only to satisfy the CDM -- does not apply to it.
    """
    return "%s?m=1&c=%d&k=%s&u=%s" % (manifest_endpoint(), 1 if clear else 0,
                                      _secret(),
                                 _encode_url(real_url))
