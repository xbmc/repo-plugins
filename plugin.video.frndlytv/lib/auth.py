"""Sign-in and the session headers every other call carries.

Friendly TV's backend is Revlet (revlet.net), a white-label OTT platform, and
its session model is two steps:

1. ``GET /service/api/v1/get/token`` mints an anonymous session id for a
   device, identified by a ``box_id`` the client invents once and keeps.
2. ``POST /service/api/auth/v2/signin`` exchanges an email and password for a
   ``generatedId``, which *replaces* the anonymous session id on every
   subsequent call.

Both steps were read from a capture of the web player at watch.frndlytv.com;
see docs/frndlytv-protocol.md. The other way in is a short code claimed in a
browser (``request_code`` / ``poll_code``), which has no second session id:
the anonymous one becomes the signed-in one. Every authenticated request then carries three
headers -- ``box-id``, ``session-id`` and ``tenant-code`` -- and no bearer
token or cookie of any kind.
"""

import time
import uuid

from email.utils import parsedate_to_datetime

import requests

from . import hosts, kodiutils

# Where the API lives is asked for rather than assumed -- hosts.api() reads
# the file the web player reads before anything else, and falls back to
# "https://frndlytv-api.revlet.net", which is what it says today. Called at
# use rather than bound at import, so a moved host needs no reload.
api_base = hosts.api
# The file names these too; these are what it says today.
TENANT_CODE = "frndlytv"
PRODUCT = "frndlytv"

# The web player identifies itself as device 61 and reports the browser it is
# running in. Both values are copied from the capture rather than invented:
# the backend keys stream limits and the "Mobile Browser stream has been
# closed" wording off this device class, and an unrecognised one has not been
# observed being accepted.
# The device the web player calls itself when asking for a session. It sends
# **5**, which is the same value it uses for stream_provider_device_id and for
# "di" on its playback reports. An older capture used 61 and the addon copied
# that; the service now answers 61 with HTTP 403 and an empty body, which
# reads as "Friendly TV issued no session id" and locks out sign-in entirely.
DEVICE_ID = "5"
DEVICE_SUB_TYPE = "Firefox,5,UNIX"
DISPLAY_LANG = "ENG"

# Defined in kodiutils so the host bootstrap can use it too; re-exported here
# because this is where every caller looks for it.
USER_AGENT = kodiutils.USER_AGENT
ORIGIN = "https://watch.frndlytv.com"

SESSION_FILE = "session.json"
TIMEOUT = 30

# Where a viewer enters a sign-in code, and what the service says while nobody
# has. Both were observed by claiming real codes.
ACTIVATE_URL = "watch.frndlytv.com/activate"
CODE_UNCLAIMED = -105
# What the service was seen to hand out: half an hour, polled every 10 s. Used
# only when its own answer is missing or makes no sense.
CODE_LIFETIME = 30 * 60
CODE_INTERVAL = 10


class AuthError(Exception):
    """Sign-in did not happen, and playback cannot proceed without it."""


def _box_id():
    """This installation's device id, invented once and kept.

    Friendly TV counts concurrent streams per device. A fresh uuid on every
    call would look like an unbounded fleet of devices to the backend and
    would orphan the stream sessions the previous one opened, so this is
    written to the profile the first time it is needed and read thereafter.
    """
    stored = kodiutils.read_json(SESSION_FILE, default={}) or {}
    box_id = stored.get("box_id")
    if not box_id:
        box_id = str(uuid.uuid4())
        stored["box_id"] = box_id
        kodiutils.write_json(SESSION_FILE, stored)
        kodiutils.log("minted a device id for this installation")
    return box_id


# Sent when asking for a session, copied from the capture of a sign-in made
# from a signed-out browser.
TOKEN_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": ORIGIN,
}


def _timezone():
    """An IANA zone name for the token request.

    The backend uses it to place the guide's day boundaries. Kodi does not
    expose the zone, so this reads the platform's, and falls back to the
    zone the capture used rather than sending nothing -- an empty value has
    not been observed being accepted.
    """
    try:
        import time as _time
        import datetime
        local = datetime.datetime.now().astimezone().tzinfo
        name = getattr(local, "key", None) or str(local)
        # A tzinfo that stringifies to an offset ("UTC-04:00") is not a zone
        # name; the abbreviation from time.tzname is no better. Neither is
        # something the API takes, so fall through to the known-good value.
        if name and "/" in name:
            return name
        del _time
    except Exception:
        pass
    return "America/New_York"


class Session(object):
    """The stored session, and the credentials that can rebuild it."""

    def __init__(self):
        self._stored = kodiutils.read_json(SESSION_FILE, default={}) or {}
        self.box_id = _box_id()
        self.session_id = self._stored.get("session_id") or ""
        self.user_id = self._stored.get("user_id") or ""
        self.email = self._stored.get("email") or ""

    # -- persistence -------------------------------------------------------

    def _save(self):
        self._stored.update({
            "box_id": self.box_id,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "email": self.email,
        })
        kodiutils.write_json(SESSION_FILE, self._stored)

    def clear(self):
        """Forget the signed-in session, keeping the device id.

        The device id deliberately survives a sign-out: it identifies this
        Kodi box to the stream counter, and throwing it away on every sign-out
        would leave the account looking like a new device each time.
        """
        self.session_id = ""
        self.user_id = ""
        self.email = ""
        self._stored = {"box_id": self.box_id}
        kodiutils.write_json(SESSION_FILE, self._stored)

    @property
    def signed_in(self):
        return bool(self.session_id and self.user_id)

    # -- headers -----------------------------------------------------------

    def headers(self):
        head = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
            "box-id": self.box_id,
            "tenant-code": hosts.tenant(),
        }
        if self.session_id:
            head["session-id"] = self.session_id
        return head

    # -- the two steps -----------------------------------------------------

    def anonymous_token(self):
        """Step one: an anonymous session id for this device."""
        params = {
            "tenant_code": hosts.tenant(),
            "box_id": self.box_id,
            "product": hosts.product(),
            "device_id": DEVICE_ID,
            "display_lang_code": DISPLAY_LANG,
            "device_sub_type": DEVICE_SUB_TYPE,
            "timezone": _timezone(),
        }
        try:
            # The headers the capture sends on this one call, which are fewer
            # than on every other: no box-id, no tenant-code, no Referer.
            # There is no session yet for a session-id to carry.
            reply = requests.get(api_base() + "/service/api/v1/get/token",
                                 params=params, headers=TOKEN_HEADERS,
                                 timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise AuthError("Could not reach Friendly TV: %s" % exc)
        body = _json(reply)
        session_id = ((body.get("response") or {}).get("sessionId") or "")
        if not session_id:
            # A refusal here is usually HTTP 403 with nothing in the body that
            # _message can read, and "HTTP 403" on its own is not diagnosable.
            # Whatever did come back goes to the log.
            said = ""
            try:
                said = (reply.text or "").strip()[:300]
            except Exception:
                pass
            kodiutils.log_error(
                "no session id from get/token: HTTP %s, body %s"
                % (reply.status_code, said or "<empty>"))
            raise AuthError("Friendly TV issued no session id: %s"
                            % _message(body, reply))
        self.session_id = session_id
        return session_id

    def sign_in(self, email, password):
        """Step two: swap the credentials for the signed-in session id."""
        if not self.session_id:
            self.anonymous_token()
        payload = {
            "login_id": email,
            "login_key": password,
            "manufacturer": "123",
            "login_mode": 1,
        }
        head = self.headers()
        head["Content-Type"] = "application/json"
        try:
            reply = requests.post(api_base() + "/service/api/auth/v2/signin",
                                  json=payload, headers=head, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise AuthError("Could not reach Friendly TV: %s" % exc)
        body = _json(reply)
        response = body.get("response") or {}
        generated = response.get("generatedId")
        if not body.get("status") or not generated:
            raise AuthError(_message(body, reply) or
                            "Friendly TV refused the sign-in.")
        self.session_id = generated
        return self._signed_in_as(response, email)

    def _signed_in_as(self, response, email=""):
        """Keep who the service says this session now belongs to."""
        self.user_id = str(response.get("userId") or "")
        self.email = response.get("email") or email
        self._save()
        packages = ", ".join(str(p.get("id")) for p in
                             (response.get("packages") or [])) or "none"
        kodiutils.log("signed in; user %s, package(s) %s"
                      % (self.user_id or "?", packages))
        return response

    # -- signing in with a code --------------------------------------------

    def request_code(self):
        """A short code to claim in a browser: (code, seconds it lasts, interval).

        Always on a new anonymous session, because the session that asks for
        the code is the one that ends up signed in. Nothing is saved until the
        code is claimed, so giving up leaves whatever was stored alone.
        """
        self.anonymous_token()
        try:
            reply = requests.get(api_base() + "/service/api/auth/generate/passcode",
                                 headers=self.headers(), timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise AuthError("Could not reach Friendly TV: %s" % exc)
        body = _json(reply)
        response = body.get("response") or {}
        code = str(response.get("passcode") or "")
        if not body.get("status") or not code:
            raise AuthError("Friendly TV gave no sign-in code: %s"
                            % _message(body, reply))
        return (code, _lifetime(response.get("expiry"), reply),
                _between(response.get("pullInterval"), 1, 60, CODE_INTERVAL))

    def code_qr(self, code):
        """The address of a QR image for a code, or "" when there is none.

        The service draws it. It holds watch.frndlytv.com/signin/<code>, which
        fills the code in and claims it on a phone that is signed in. Only
        another way to enter the same code, so failing to get one is not worth
        stopping for.
        """
        try:
            reply = requests.get(api_base() + "/service/api/auth/generate/qrcode",
                                 params={"token": code}, headers=self.headers(),
                                 timeout=TIMEOUT)
        except requests.RequestException as exc:
            kodiutils.log("sign-in code: no QR (%s)" % type(exc).__name__)
            return ""
        image = str((_json(reply).get("response") or {}).get("qrCode") or "")
        return image if image.startswith("https://") else ""

    def poll_code(self, code):
        """True once the code has been claimed, and this session signed in.

        The reply names the user and carries no session id: the anonymous
        session this was asked on is now the signed-in one. What an expired
        code answers has not been observed, so any other refusal is logged and
        treated as "not yet"; the caller stops when the code's time is up.
        """
        head = self.headers()
        head["Content-Type"] = "application/json"
        try:
            reply = requests.post(api_base() + "/service/api/auth/passcode/signin",
                                  json={"token": code, "login_mode": 1},
                                  headers=head, timeout=TIMEOUT)
        except requests.RequestException as exc:
            # One lost request out of a hundred and eighty is not a failure.
            kodiutils.log("sign-in code: poll failed (%s)" % type(exc).__name__)
            return False
        body = _json(reply)
        if not body.get("status"):
            if _code(body) != CODE_UNCLAIMED:
                kodiutils.log("sign-in code: HTTP %s, code %s, %s"
                              % (reply.status_code, _code(body),
                                 _message(body, reply)))
            return False
        response = body.get("response") or {}
        if not response.get("userId"):
            raise AuthError("Friendly TV accepted the code but did not say "
                            "whose account it is.")
        self._signed_in_as(response)
        return True

    def _without_password(self):
        """What to do about a refused session with no password to rebuild it.

        Another part of the add-on may already have signed in again, in which
        case its session is taken over. Otherwise the service is asked, because
        forgetting a session that still works costs the viewer a new code.
        """
        stored = kodiutils.read_json(SESSION_FILE, default={}) or {}
        if stored.get("session_id") and stored.get("user_id") \
                and stored["session_id"] != self.session_id:
            self._stored = stored
            self.session_id = stored["session_id"]
            self.user_id = stored["user_id"]
            self.email = stored.get("email") or ""
            return
        if self.session_id:
            try:
                reply = requests.get(api_base() + "/service/api/auth/user/info",
                                     headers=self.headers(), timeout=TIMEOUT)
            except requests.RequestException as exc:
                raise AuthError("Could not reach Friendly TV: %s" % exc)
            body = _json(reply)
            if body.get("status"):
                raise AuthError("Friendly TV refused this, though the sign-in "
                                "is still good.")
            if body.get("status") is not False and reply.status_code != 401:
                raise AuthError("Friendly TV did not answer properly (HTTP %s)."
                                % reply.status_code)
            kodiutils.log("the session has lapsed and there is no password to "
                          "renew it with; signed out")
            self.clear()
        raise AuthError("Friendly TV has signed this device out. Open the "
                        "add-on's main menu to sign in again.")

    def refresh(self):
        """Rebuild the session from the stored credentials.

        Called when a request comes back unauthenticated. Raises rather than
        prompting: this runs on the service thread and during unattended
        guide refreshes, where a dialog would appear out of nowhere.
        """
        email = kodiutils.get_setting("username")
        password = kodiutils.get_setting("password")
        if not email or not password:
            # Signed in with a code, or not at all.
            return self._without_password()
        # Not blanked before the round trip. A request that goes out while
        # it is empty carries an empty session id, and the "has another
        # thread already rebuilt this?" guard in Api._resign is keyed on the
        # id the failing request used -- an empty one reads as "no id to
        # compare", skips the guard, and every thread in a fan-out signs in
        # again. Cleared only if the sign-in fails, so a session known to be
        # bad is not left behind looking usable.
        try:
            return self.sign_in(email, password)
        except AuthError:
            self.session_id = ""
            raise


def _between(value, low, high, default):
    """A number the service sent, or the default when it is not a sane one."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def _lifetime(expiry_ms, reply):
    """Seconds a code has left, by the service's clock rather than this one.

    ``expiry`` is a moment, and a box with no battery-backed clock can be years
    out. The reply's own Date header says what time the service thinks it is.
    """
    try:
        now = parsedate_to_datetime(reply.headers["Date"]).timestamp()
    except Exception:
        now = time.time()
    try:
        left = float(expiry_ms) / 1000.0 - now
    except (TypeError, ValueError):
        left = 0
    return _between(left, 60, 60 * 60, CODE_LIFETIME)


def _json(reply):
    try:
        return reply.json() or {}
    except ValueError:
        return {}


def _message(body, reply):
    """The service's own words for a failure, or the HTTP status.

    Revlet reports a refusal with ``status`` false and HTTP 200, so the status
    line alone is usually not the reason. It puts the reason in one of two
    places depending on which surface answered: ``response.message`` for the
    main API, and an ``error`` object for the search API -- a search with no
    matches comes back as ``{"error": {"code": 404, "message": "We didn't find
    any matches..."}, "status": false}``.
    """
    response = body.get("response")
    if isinstance(response, dict):
        said = response.get("message") or response.get("displayMessage")
        if said:
            return said
    error = body.get("error")
    if isinstance(error, dict) and error.get("message"):
        return error["message"]
    if body.get("message"):
        return body["message"]
    return "HTTP %s" % reply.status_code


def _code(body):
    """The service's own error code, or 0 when it gave none."""
    for holder in (body.get("error"), body.get("response")):
        if isinstance(holder, dict):
            try:
                return int(holder.get("code") or 0)
            except (TypeError, ValueError):
                pass
    return 0
