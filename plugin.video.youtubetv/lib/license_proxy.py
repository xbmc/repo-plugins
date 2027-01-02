"""Local Widevine licence proxy for YouTube's JSON-wrapped exchange.

InputStream Adaptive can only POST a raw Widevine challenge and read a raw
licence back. YouTube instead wraps both in JSON, at
``/youtubei/v1/player/get_drm_license``::

    request : {"context": {...}, "drmSystem": "DRM_SYSTEM_WIDEVINE",
               "videoId": "...", "cpn": "...", "sessionId": "...",
               "licenseRequest": "<b64 challenge>", "drmParams": "...",
               "isKeyRotated": true, "cryptoPeriodIndex": 20693,
               "drmVideoFeature": "DRM_VIDEO_FEATURE_SDR"}
    response: {"status": "LICENSE_STATUS_OK", "license": "<b64 licence>",
               "authorizedFormats": [{"trackType": ..., "keyId": ...}, ...]}

So this small localhost server sits between the two: ISA posts a raw challenge,
we wrap it with the per-playback context the plugin left behind, forward it with
the session's auth headers, and hand the decoded licence bytes back.

The wrinkle is ``isKeyRotated``. Live channels rotate keys, and each period
needs its own licence keyed by ``cryptoPeriodIndex`` -- a number ISA knows
nothing about and cannot supply. See _crypto_period_index() for how it is
derived and why the guess is allowed to be wrong.
"""

import base64
import hmac
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

from . import api, auth, kodiutils, widevine

LICENSE_URL = api.BASE + "player/get_drm_license"
CONTEXT_FILE = "playback_context.json"
PROXY_FILE = "license_proxy.json"
BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 57814
TIMEOUT = 30

# A per-session secret every proxy request must carry (query parameter "k").
# Binding to localhost is not access control: every other process on the box
# can reach it, and so can any web page open in a browser there -- a page can
# fire a cross-origin POST at http://127.0.0.1:<port>/license and the proxy
# would forward it to Google with the account's token attached. The secret is
# minted by the service and published in license_proxy.json, which only
# same-user local code can read, so a forged request cannot guess it.
_SECRET = None

# How long a segment request is held before ISA is told "not yet" (503).
#
# At the live edge ISA asks for a segment about five seconds before YouTube
# has made it, and the bridge used to hold the request that whole time. ISA
# cannot stop a download mid-request -- its worker checks for a stop only
# between attempts (inputstream.adaptive 21, AdaptiveStream::worker) -- so
# every audio switch waited for two of those holds: one to stop the old
# audio's worker, one to stop the video's for the seek that follows. A box
# log: switch picked 12:35:49.1, old audio released 53.4, new audio first
# asked for 58.5.
#
# So the first few asks for a segment are held only briefly, and the pump
# carries on in the background for the retry to collect. ISA retries a
# failed segment after 500 ms and gives up after six attempts for a stream
# it does not know is live, which ours is not marked as; after
# SHORT_ANSWERS short answers the next ask waits as long as it takes, so
# that limit is never reached on account of this.
#
# Half a second, four times: a hold of 1.5 s still cost a switch on
# 2026-12-07 up to two seconds per worker -- the old audio's "Waiting for
# audio thread to exit" came 1.1 and 1.3 s after the switch began, each
# time just as a hold ended. At 0.5 s a worker stops within a second. The
# first ask comes about 4.8 s before the segment, so four short answers
# (with ISA's 500 ms between) cover four seconds, and the fifth ask waits
# out the rest -- one of the six attempts still to spare.
#
# inputstream.adaptive 22 gives a stream it does not know is live three
# attempts, not six (AdaptiveStream::worker, Piers and master:
# ``maxAttempts = m_tree->IsLive() ? 6 : 3``). Four short answers were then
# three, ISA stopped the stream at the first segment YouTube had not made
# yet, and every live channel ended about twenty seconds in on Kodi 22
# ("Not valid buffer segment (status 4)", then "eof reading from demuxer";
# a box, 2026-12-30). So on 22 and later -- and when the version cannot be
# read -- one short answer, and the second ask waits it out, the third
# attempt still to spare. A switch there can wait for that hold (up to a
# segment, about five seconds); on 21 nothing changes.
SHORT_WAIT_S = 0.5
SHORT_ANSWERS = 4
SHORT_ANSWERS_FEW = 1
_ISA_MAJOR = []
_JOBS = {}
_JOBS_LOCK = threading.Lock()


class _Job(object):
    """One segment being pumped, which several asks may wait on."""

    def __init__(self):
        self.done = threading.Event()
        self.body = b""
        self.error = None
        self.started = time.time()
        self.short = 0


def _job_for(key, session, itag, number):
    job_key = (key, itag, number)
    with _JOBS_LOCK:
        now = time.time()
        for stale in [k for k, j in _JOBS.items()
                      if now - j.started > (60 if j.done.is_set() else 300)]:
            del _JOBS[stale]
        job = _JOBS.get(job_key)
        if job is None:
            job = _Job()
            _JOBS[job_key] = job

            def run():
                try:
                    job.body = session.segment(itag, number)
                except Exception as exc:  # noqa: BLE001 -- handed to the asker
                    job.error = exc
                finally:
                    job.done.set()

            threading.Thread(target=run, daemon=True).start()
    return job_key, job


def _version_parts(raw):
    """(major, minor, patch) from a version string.

    Some builds put a number in front of the real version: CoreELEC 21.3
    community builds call 21.5.26 "666.21.5.26-p3i.2" (#206). Real versions
    follow Kodi's (19-23), so a leading number of 100 or more is dropped, and
    each part is read up to its first non-digit ("26-p3i" is 26)."""
    parts = []
    for token in str(raw).split("."):
        num = ""
        for ch in token:
            if not ch.isdigit():
                break
            num += ch
        parts.append(int(num) if num else 0)
    while len(parts) > 1 and parts[0] >= 100:
        parts = parts[1:]
    return tuple((parts + [0, 0, 0])[:3])


def isa_major():
    """inputstream.adaptive's major version, or 0 when it cannot be read."""
    if not _ISA_MAJOR:
        major = 0
        try:
            import xbmcaddon
            version = xbmcaddon.Addon("inputstream.adaptive").getAddonInfo(
                "version") or ""
            major = _version_parts(version)[0]
        except Exception:  # noqa: BLE001 -- unknown is answered as the newest
            major = 0
        _ISA_MAJOR.append(major)
        kodiutils.log("segment asks: inputstream.adaptive %s, so %d short "
                      "\"not yet\" answer(s) before an ask waits"
                      % (major or "of unknown version", short_answers()))
    return _ISA_MAJOR[0]


def short_answers():
    """How many asks for a segment are answered "not yet" before one is
    held until it arrives: within ISA's attempts (see SHORT_WAIT_S)."""
    major = _ISA_MAJOR[0] if _ISA_MAJOR else isa_major()
    return SHORT_ANSWERS if 0 < major < 22 else SHORT_ANSWERS_FEW


def segment_answer(key, session, itag, number):
    """(status, body, short answers given) for one ISA segment ask.

    None for the body means "not yet": the caller sends 503 and ISA asks
    again. A SabrError from the pump is raised here, as it was when the
    handler pumped for itself."""
    job_key, job = _job_for(key, session, itag, number)
    patient = job.short >= short_answers()
    if not job.done.wait(None if patient else SHORT_WAIT_S):
        with _JOBS_LOCK:
            job.short += 1
        return 503, None, job.short
    with _JOBS_LOCK:
        if _JOBS.get(job_key) is job:
            del _JOBS[job_key]
    if job.error is not None:
        raise job.error
    return (200 if job.body else 503), job.body, job.short


def _bearer():
    """The credential for the licence exchange.

    One line where there used to be a preference, a setting and a hazard:
    the SABR path fetched its media on a token and could still licence it on
    cookies, which measured neither cleanly and did not work at all on a box
    that never had a jar.
    """
    return auth.bearer()


def _context():
    return kodiutils.read_json(CONTEXT_FILE, default={}) or {}


# Home-window properties through which the service tells Settings > Test
# connection (lib/selftest.py) how the licence and the heartbeat went: JSON
# {"ok", "detail", "t"}, the detail a count or a status, never anything
# private. Written for every play; only the test reads them.
TEST_LICENCE = "plugin.video.youtubetv.test_licence"
TEST_HEARTBEAT = "plugin.video.youtubetv.test_heartbeat"
# Written by the play route when the test's play could not start at all.
TEST_PLAY = "plugin.video.youtubetv.test_play"


def report_test(name, ok, detail):
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(name, json.dumps(
            {"ok": bool(ok), "detail": detail, "t": time.time()}))
    except Exception as exc:  # noqa: BLE001 -- only the test reads it
        kodiutils.log("could not note %s for the test: %s" % (name, exc))


def set_context(video_id, cpn, drm_params, is_live, heartbeat=None,
                tracking=None, duration=0, queue=None, upnext=None,
                selftest=False, label="", asked_height=0):
    """Record what the next licence exchange needs. Called just before play."""
    kodiutils.write_json(CONTEXT_FILE, {
        # Settings > Test connection's play: the service reports nothing for
        # it -- no position reports, no Up Next, autoplay or Skip Buttons.
        "selftest": bool(selftest),
        "label": label or "",
        # Whether this play goes out knowing the title's licence, and the
        # height it asks for (0: no limit) -- see sd_retry.
        "first_licence": not key_ids_for(video_id),
        "asked_height": int(asked_height or 0),
        "video_id": video_id,
        "cpn": cpn,
        "drm_params": drm_params,
        "is_live": bool(is_live),
        # playbackTracking out of the player response: the signed urls the
        # position reports are appended to, and the cadence to send them on.
        # The service reads this file, so it has to travel with the rest.
        "tracking": tracking or {},
        "duration": duration or 0,
        # The episodes that follow this one in its season listing, in order:
        # the service plays the first when this one ends (autoplay).
        "queue": list(queue or []),
        # Up Next's upnext_data for this episode, when the listing knew it.
        "upnext": upnext or None,
        # heartbeatParams straight out of the player response: the token and
        # the first heartbeatServerData the session must quote, and how long
        # it may go quiet. The service reads this file to know what to send.
        "heartbeat": heartbeat or {},
        # The session id is not ours to invent: the player response mints one
        # and embeds it in drmParams, and the licence exchange has to quote
        # that same string. Falling back to a generated one only keeps things
        # moving if the field ever goes missing.
        "session_id": (widevine.session_id_from_drm_params(drm_params)
                       or "ad_" + secrets.token_urlsafe(9)[:13]),
        "created": int(time.time()),
    })


KEY_ID_FILE = "key_ids.json"


def _remember_key_ids(video_id, granted):
    """Keep the key ids the licence server named, per track type.

    ISA reports `ConvertKidStrToBytes: Cannot convert KID ""` on every stream,
    because YouTube's ContentProtection carries no cenc:default_KID and the
    content-id PSSH carries no key ids either -- so ISA opens a session not
    knowing which key belongs to which track. The licence response is the only
    place those ids appear, and it arrives too late for the manifest ISA has
    already parsed.

    Storing them makes the *next* play of the same title able to supply them up
    front. For on-demand the ids are stable, so one failed play teaches the
    next. Live rotates daily, so a stored id is good for the day.
    """
    if not video_id or not granted:
        return
    known = kodiutils.read_json(KEY_ID_FILE, default={}) or {}
    ids = {}
    for entry in granted:
        track, key_id = entry.get("trackType"), entry.get("keyId")
        if track and key_id and track not in ids:
            ids[track] = key_id
    if not ids:
        return
    if known.get(video_id) != ids:
        known[video_id] = ids
        kodiutils.write_json(KEY_ID_FILE, known)
        kodiutils.log("licence: recorded key ids for %s [%s]"
                      % (video_id, ", ".join(sorted(ids))))


def key_ids_for(video_id):
    return (kodiutils.read_json(KEY_ID_FILE, default={}) or {}).get(video_id) or {}


def _crypto_period_index(now=None):
    """The current key period.

    One day per period, which is no longer a guess: the PSSH inside the
    browser's own licence challenge carries crypto_period_seconds = 86400
    beside crypto_period_index = 20693, and 20693 is that day's index. See
    lib/widevine.py.

    The neighbours are still tried on rejection, because a request landing
    either side of a period boundary would otherwise fail for a whole minute.
    """
    return widevine.crypto_period_index(now)


def _encode(value):
    return base64.b64encode(value).decode("ascii")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        """Silence BaseHTTPRequestHandler's stderr logging."""

    def _authorized(self, query):
        supplied = (parse_qs(query).get("k") or [""])[0]
        expected = _secret()
        # Constant-time: the secret is the only thing standing between a local
        # web page and the account's credential.
        return bool(expected) and hmac.compare_digest(supplied, expected)

    def _send(self, status, body=b"", content_type="application/octet-stream"):
        # ISA abandons a manifest request routinely -- it opens one, changes its
        # mind, and closes. Writing into that closed socket raises BrokenPipe,
        # and socketserver prints the whole traceback into the Kodi log. It is
        # not an error worth a stack trace.
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            kodiutils.log("client hung up before the response was sent")

    def do_GET(self):
        parsed = urlparse(self.path)
        if not self._authorized(parsed.query):
            self._send(403)
            return
        if parsed.path.startswith("/sabr/"):
            self._serve_sabr(parsed.path, parse_qs(parsed.query))
            return
        # ISA probes the licence endpoint before posting to it.
        self._send(200, b"ok", "text/plain")

    def _serve_sabr(self, path, query):
        """The three routes a SABR session is served through.

        A segment request blocks while the session pumps: ISA asked for
        segment N, and at the live edge N may not exist for another few
        seconds. Blocking is the honest answer -- an empty body would be
        read as a broken segment and end playback.
        """
        from . import sabr_bridge, sabr_session
        try:
            self._sabr(path, query, sabr_bridge, sabr_session)
        except Exception as exc:
            # Anything that escapes here closes the socket with no response
            # at all, and ISA reports that as "CURLOpen failed" -- which
            # reads like a network fault and was actually a SabrError
            # travelling out of the handler. A status is always sent.
            kodiutils.log_error("sabr bridge: %s: %s"
                                % (type(exc).__name__, exc))
            self._send(500)

    def _sabr(self, path, query, sabr_bridge, sabr_session):
        key = (query.get("id") or [""])[0]
        found = sabr_bridge.lookup(key)
        if not found:
            self._send(404)
            return
        session, _formats = found

        if path == "/sabr/manifest":
            base = {"url": "http://%s:%d" % (BIND_HOST, self.server.server_address[1]),
                    "secret": _secret()}
            body = sabr_bridge.manifest(key, base)
            self._send(200 if body else 503, body.encode("utf-8"),
                       "application/dash+xml")
            return

        itag = int((query.get("itag") or ["0"])[0] or 0)
        try:
            if path == "/sabr/init":
                head = session.initialisation_for(itag)
                # An empty 200 is a valid, empty segment as far as ISA is
                # concerned. 503 says "not yet" and it retries.
                self._send(200 if head else 503, head, "video/mp4")
                return
            if path == "/sabr/segment":
                number = int((query.get("n") or ["0"])[0] or 0)
                status, body, short = segment_answer(key, session, itag,
                                                     number)
                if body is None:
                    # Not yet: still being pumped (see SHORT_WAIT_S).
                    self._send(503)
                    return
                kodiutils.log("sabr bridge: ISA asked itag %d for %d -> "
                              "%d bytes%s" % (itag, number, len(body),
                                              " (after %d \"not yet\")" % short
                                              if short else ""))
                # 503, not an empty 200 and not 404: ISA retries a 503 and
                # treats the other two as a segment that is broken or gone.
                self._send(status, body, "video/mp4")
                return
        except sabr_session.SabrError as exc:
            kodiutils.log_error("sabr bridge: %s" % exc)
            self._send(404)
            return
        self._send(404)

    def do_POST(self):
        """The licence exchange. ISA posts the raw challenge here.

        Without this method BaseHTTPRequestHandler answers 501 Unsupported
        method, ISA reports "License server returned failure (HTTP error
        501)", the CDM session never opens, and the video stream is dropped
        with "Codec id 27 require extradata" -- three messages, none of them
        naming the missing handler.
        """
        parsed = urlparse(self.path)
        if not self._authorized(parsed.query):
            self._send(403)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400)
            return

        challenge = self.rfile.read(length)
        try:
            licence, formats = _fetch_license(challenge)
        except auth.AuthError as exc:
            kodiutils.log_error("licence: session rejected: %s" % exc)
            report_test(TEST_LICENCE, False, "session rejected")
            self._send(403)
            return
        except Exception as exc:
            kodiutils.log_error("licence exchange failed: %s" % exc)
            report_test(TEST_LICENCE, False, test_detail(exc))
            self._send(502)
            return
        report_test(TEST_LICENCE, True, "%d format(s)" % formats)
        self._send(200, licence)


def _post_license(payload, session, bearer):
    headers = {
        "Content-Type": "application/json",
        "User-Agent": api.UA,
        "Origin": api.ORIGIN,
        "Referer": "%s/watch/%s" % (api.ORIGIN, payload.get("videoId", "")),
        "X-Origin": api.ORIGIN,
        "X-YouTube-Client-Name": api.CLIENT_NAME_ID,
        "X-YouTube-Client-Version": kodiutils.get_setting(
            "client_version", api.CLIENT_VERSION) or api.CLIENT_VERSION,
        "X-Goog-AuthUser": "0",
    }
    # The identity has to match the credential, or InnerTube answers 400 for
    # the client rather than for the request.
    headers["Authorization"] = "Bearer " + bearer
    headers["X-YouTube-Client-Name"] = api.client_spec(
        api.OAUTH_CLIENT_NAME)["id"]
    headers["X-YouTube-Client-Version"] = api.effective_version(
        api.OAUTH_CLIENT_NAME)
    visitor = kodiutils.get_setting("visitor_id", "")
    if visitor:
        headers["X-Goog-Visitor-Id"] = visitor

    response = session.post(LICENSE_URL, params={"alt": "json"},
                            data=json.dumps(payload), headers=headers,
                            timeout=TIMEOUT)
    if response.status_code in (401, 403):
        raise auth.AuthError("HTTP %d from the licence server"
                             % response.status_code)
    if response.status_code != 200:
        raise RuntimeError("licence server returned HTTP %d"
                           % response.status_code)
    return response.json()


def _fetch_license(challenge):
    """Wrap ISA's challenge, exchange it, return the raw licence bytes."""
    ctx = _context()
    if not ctx.get("video_id"):
        raise RuntimeError("no playback context -- nothing to license")

    bearer = _bearer()
    session = requests.Session()

    payload = {
        "context": api.context(location=False,
                               client_name=api.OAUTH_CLIENT_NAME),
        "drmSystem": "DRM_SYSTEM_WIDEVINE",
        "videoId": ctx["video_id"],
        "cpn": ctx.get("cpn", ""),
        "sessionId": ctx.get("session_id", ""),
        "licenseRequest": _encode(challenge),
        "drmParams": ctx.get("drm_params", ""),
        "drmVideoFeature": "DRM_VIDEO_FEATURE_SDR",
    }

    # Only live streams rotate keys. For on-demand the two fields are omitted
    # entirely, which is what the web player does.
    candidates = [None]
    if ctx.get("is_live"):
        base = _crypto_period_index()
        candidates = [base, base - 1, base + 1]

    last_status = None
    for index in candidates:
        attempt = dict(payload)
        if index is not None:
            attempt["isKeyRotated"] = True
            attempt["cryptoPeriodIndex"] = index

        body = _post_license(attempt, session, bearer)
        status = body.get("status")
        if status == "LICENSE_STATUS_OK" and body.get("license"):
            if index is not None and index != candidates[0]:
                kodiutils.log("licence: cryptoPeriodIndex %d worked where %d "
                              "did not -- the daily-period guess is off"
                              % (index, candidates[0]))
            licence = widevine.decode_b64(body["license"])
            # Say what was granted. A silent success is indistinguishable from
            # a licence carrying no usable key for the tracks being played,
            # which is exactly the case worth spotting from a log.
            granted = body.get("authorizedFormats") or []
            # The key ids too, not just the track types. The CDM reported
            # exactly one key on the bridge path -- video's -- while audio
            # samples asked for a key it had never been given, and there was
            # no way to tell from this line whether YouTube had withheld the
            # audio key or ISA had never installed it.
            kodiutils.log("licence granted: %d bytes, %d formats [%s]"
                          % (len(licence), len(granted),
                             ", ".join("%s=%s" % (f.get("trackType", "?"),
                                                  (f.get("keyId") or "none")[:16])
                                       for f in granted)))
            _remember_key_ids(ctx.get("video_id", ""), granted)
            _note_sd_only(ctx, granted)
            return licence, len(granted)
        last_status = status
        kodiutils.log("licence: status %s at cryptoPeriodIndex %s"
                      % (status, index))

    if last_status == "LICENSE_STATUS_UNPLAYABLE":
        # Measured on one machine running two Kodi installs against the same
        # account, the same title and the same addon: the one whose Widevine
        # CDM reported 4.10.3050.0 was granted a licence every time, and the
        # one reporting 4.10.2934.0 was refused every time. Nothing else in
        # the request varies with the box -- YouTube sees the challenge, the
        # video id, the cpn and the drmParams -- and the challenge is what
        # the CDM builds. So an old CDM is the first thing to suspect.
        raise RuntimeError(
            "YouTube refused to license this title (LICENSE_STATUS_UNPLAYABLE)."
            " The likeliest cause is an out-of-date Widevine CDM: check the "
            "version in the log ('CDM version:') and update it with "
            "InputStream Helper if it is older than 4.10.3050.0.")
    raise RuntimeError("licence refused (%s)" % last_status)


# A bought film whose licence covers SD only -- Rogue One on a box,
# 2026-12-30: DRM_TRACK_TYPE_SD and _AUDIO, where John Wick 3 and every
# subscription title grant HD too. Its first play asks for HD, since nothing
# says otherwise until the licence arrives, so ISA has no key for the video
# it was given: "Failed to initialize a DRM session for the stream", "Codec
# id 27 require extradata", and the play ends three seconds in. The licence
# is recorded by then, so the next play is capped at 480p and plays. That
# next play is made here: the licence marks the title, and the service plays
# it again once Kodi has stopped (service.py), once per title.
_SD_RETRY = {}
SD_HEIGHT = 480


def _note_sd_only(ctx, granted):
    if ctx.get("is_live") or not ctx.get("first_licence"):
        return
    heights = [{"DRM_TRACK_TYPE_SD": 480, "DRM_TRACK_TYPE_HD": 1080,
                "DRM_TRACK_TYPE_UHD1": 2160, "DRM_TRACK_TYPE_UHD2": 4320
                }.get(entry.get("trackType"), 0) for entry in granted]
    tallest = max(heights or [0])
    asked = int(ctx.get("asked_height") or 0)
    if not tallest or tallest > SD_HEIGHT or (asked and asked <= tallest):
        return
    _SD_RETRY.clear()
    _SD_RETRY.update({"video_id": ctx.get("video_id"), "t": time.time(),
                      "label": ctx.get("label") or "",
                      "selftest": bool(ctx.get("selftest"))})
    kodiutils.log("licence: %s is licensed for SD only and this first play "
                  "asked for more, so it will not decrypt; it is played "
                  "again at %dp once it stops" % (ctx.get("video_id"),
                                                 SD_HEIGHT))


def sd_retry(now=None, within=60):
    """The title to play again at SD (see _note_sd_only), or None."""
    if not _SD_RETRY:
        return None
    if (now or time.time()) - _SD_RETRY.get("t", 0) > within:
        _SD_RETRY.clear()
        return None
    return dict(_SD_RETRY)


def clear_sd_retry():
    _SD_RETRY.clear()


def test_detail(exc):
    """What the test may show of a licence failure: a status or an HTTP
    code, which is all these messages carry, else the error's type."""
    said = str(exc)
    for marker in ("LICENSE_STATUS_", "HTTP "):
        at = said.find(marker)
        if at >= 0:
            return said[at:].split(")")[0].split(" from")[0][:40]
    if "no playback context" in said:
        return "no playback context"
    return type(exc).__name__


class LicenseProxy(object):
    """The server, owned by the service process."""

    def __init__(self, port=None):
        # `port if port is not None`, not `port or`: 0 is a legitimate request
        # for an ephemeral port and must not fall through to the setting.
        self.port = _port() if port is None else port
        self.requested = self.port
        self._server = None
        self._thread = None

    def start(self):
        secret = secrets.token_urlsafe(24)
        # A second Kodi, or one that crashed with the port still held, leaves
        # the configured port taken -- and giving up there disables playback
        # entirely until the machine is rebooted. The port number is an
        # implementation detail: the plugin reads whichever one we bound from
        # license_proxy.json, so any free port serves.
        self._server = None
        # What was asked for, not what was bound: the service restarts the
        # proxy when the setting changes, and comparing against a fallback
        # port restarted it -- mid-play -- on every saved setting.
        self.requested = self.port
        for candidate in (self.port, 0):
            try:
                self._server = ThreadingHTTPServer((BIND_HOST, candidate),
                                                   _Handler)
                break
            except OSError as exc:
                kodiutils.log_error("licence proxy could not bind %s:%d: %s"
                                    % (BIND_HOST, candidate, exc))
        if self._server is None:
            return False
        # Bound port, not the requested one: port 0 means "pick one".
        self.port = self._server.server_address[1]
        global _SECRET
        _SECRET = secret
        kodiutils.write_json(PROXY_FILE, {"port": self.port, "secret": secret})

        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="youtubetv-license-proxy")
        self._thread.daemon = True
        self._thread.start()
        kodiutils.log("licence proxy listening on %s:%d" % (BIND_HOST, self.port))
        return True

    def stop(self):
        if self._server:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        # The published port and the playback context are deliberately left
        # behind. They are how the plugin process finds the service, and a
        # stopping service deleting them is a race it cannot win: Kodi
        # restarts this service when the addon's settings change, and if the
        # old one tears down after the new one has published then the new
        # one's file is the one that goes. The plugin then reports "no SABR
        # session could be opened" for a service that is running perfectly.
        #
        # A left-behind file names a dead port only while the service is
        # down, which is exactly when playback cannot work anyway, and the
        # next start overwrites it.


def _published():
    return kodiutils.read_json(PROXY_FILE, default={}) or {}


def _port():
    return int(kodiutils.get_setting_int("proxy_port", DEFAULT_PORT)
               or DEFAULT_PORT)


def _secret():
    """The session secret, from memory in the service, from disk in the plugin.

    The plugin and the service are separate interpreters, so only one of them
    ever has the in-memory copy.
    """
    if _SECRET:
        return _SECRET
    return _published().get("secret", "")


def sabr_manifest_url(key, wait=6.0):
    """The bridge manifest for a session, or "" if the proxy is not running.

    Waits for it rather than failing outright. The plugin and the service
    are separate processes and the service publishes its port to a file
    when it comes up; installing a new version restarts it, so a play
    started in those first seconds finds nothing published and the whole
    playback is refused for a reason that has nothing to do with the play.
    """
    import time as _time
    deadline = _time.time() + max(wait, 0)
    published = _published()
    said = False
    while not (published.get("port") and published.get("secret")):
        if _time.time() >= deadline:
            where = ""
            try:
                where = " (looked in %s)" % kodiutils.profile_dir()
            except Exception:
                pass
            kodiutils.log_error("the licence proxy has not published a port; "
                                "is the service running?%s" % where)
            return ""
        if not said:
            said = True
            kodiutils.log("waiting for the licence proxy to come up")
        _time.sleep(0.25)
        published = _published()
    return "http://%s:%d/sabr/manifest?id=%s&k=%s" % (
        BIND_HOST, published["port"], key, published["secret"])


def license_url():
    """The endpoint ISA should post challenges to, or "" if not running."""
    published = _published()
    if not published.get("port") or not published.get("secret"):
        return ""
    return "http://%s:%d/license?k=%s" % (BIND_HOST, published["port"],
                                          published["secret"])
