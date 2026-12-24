"""The client's core: the provider's addresses and constants, the startup page, bifrost calls."""

import json
import os
import re
import time

from resources.lib.provider import errors
from resources.lib.util import atomicfile

# base64, hashlib and uuid are imported where used: menus that only call has_login load this
# module alone, and the three add a fifth to its import time (measured 2026-11-10).

BASE_URL = "https://player.telekomtvgo.hu"
STARTUP_PAGE = BASE_URL + "/epg"
SSO_REDIRECT_URI = BASE_URL + "/"
PHONE_REDIRECT_URI = BASE_URL + "/robots.txt"
LANGUAGE = "hu"
NATCO = "hu"
OWNER_UID = "hu001"
AMP_URL = "https://ottapp-appgw-amp-a.proda.dtp.tv3cloud.com/"
AZUKI_IMC = "IMC7.5.0_XX_Dx.x.x_Sx"
DEFAULT_STS_SLOT = "Green"

BROWSER = "Chrome"
BROWSER_VERSION = "141"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/%s.0.0.0 Safari/537.36" % BROWSER_VERSION
)
DEVICE_NAME = "Windows - Chrome"
# The startup page's window.APP_CONSTANTS the client needs: the API's address, and the web client's
# own keys and version that go with every bifrost call. Taken from the page only (see Api.bootstrap):
# the web client's releases change them, and a copy here would go stale.
CLIENT_CONSTANTS = ("BFF_BASE_URL", "NATCO_KEY", "CMS_CONFIGURATION_API_KEY", "APP_VERSION")
# The bifrost's answer to a call without the web client's keys or with ones it no longer takes
# ("API Argument Not Valid"; seen 2026-12-03 with the key left out and with a wrong one).
CODE_CLIENT_REFUSED = 2700

TIMEOUT = 20
CONFIG_TTL = 24 * 3600
ACCOUNT_TTL = 6 * 3600
STATE_FILE = "session.json"
# The channel lists, kept apart from the state: nine tenths of it, read and compared at its every save.
CHANNELS_FILE = "channels.json"
# The on-demand store's answers and its titles' watch actions (see store.Store), kept apart for the same reason.
STORE_FILE = "store.json"
# Favourites and the own order are editable in the provider's apps. A line-up changes with the
# account's channel map, and without it when a monthly bonus channel comes or goes (AMC HD and BBC
# Earth HD left on 2026-12-02 at noon, with the month's bonus): a channel the provider then refuses
# to play has the subscription fetched again (see playback.Playback._refuse_unsubscribed).
FAVOURITES_TTL = 3600
LINEUP_TTL = 12 * 3600
# Favourite programmes and resume positions, kept while browsing (see Personal._kept).
LIST_TTL = 5 * 60
POSITIONS_TTL = 90
# Renew early so a stream started at the edge still gets a valid licence.
TOKEN_SKEW = 600


def has_login(profile_dir):
    """Return whether profile_dir holds a refresh token; cheaper than building a client for menus."""
    state = atomicfile.read_json(os.path.join(profile_dir, STATE_FILE), {})
    return isinstance(state, dict) and bool(state.get("refresh_token"))


def token_expiry(token):
    """Return when a JWT runs out (its "exp", Unix time); None if it is not one."""
    try:
        payload = token.split(".")[1]
        import base64

        return int(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def extract_refresh_token(text):
    """Return the refresh token in text, a bare token or a pasted URL holding one; "" if there is none."""
    text = (text or "").strip().strip("\"'")
    m = re.search(r"refresh_token=([^&#\s]+)", text)
    if m:
        text = m.group(1)
    return text if re.match(r"^[\w-]+\.[\w-]+\.[\w-]+$", text) else ""


class Api:
    """The provider's web API as the web player calls it: the startup page's constants, bifrost requests.

    Knows nothing of the login: a call with the login gets its token and account from Auth (see Auth.call).

    :param state: the client's statefile.State (device identity, constants)
    :param ca_bundle: certificates to verify the web player's host with, or a callable returning their path;
        the site omits its intermediate certificate
    :param debug: debug(message), where the startup page's timing goes
    :param warning: warning(message), where a startup page without the constants goes
    """

    def __init__(self, state, ca_bundle=None, debug=None, warning=None):
        self._state = state
        self._debug = debug or (lambda message: None)
        self._warning = warning or (lambda message: None)
        self._ca_bundle = ca_bundle or True
        self._http = None  # see http

    @property
    def http(self):
        """Return the HTTP session, made at the first request."""
        if self._http is None:
            # Lazy: http.client and ssl cost a fifth of a second on a TV stick.
            from resources.lib.net import transport

            # Network failures become ApiErrors so a dropped connection cannot end the service.
            self._http = transport.Session(error=errors.ApiError)
            self._http.headers["User-Agent"] = USER_AGENT
            self._http.verify = self.ca_bundle
        return self._http

    @property
    def ca_bundle(self):
        """Return the CA bundle's path (True: the default roots), resolved at first use."""
        if callable(self._ca_bundle):
            self._ca_bundle = self._ca_bundle()
        return self._ca_bundle

    def bootstrap(self, force=False):
        """Fetch the startup page for the device/session cookies and client constants (once a day)."""
        st = self._state
        if not force and st.get("config_at", 0) + CONFIG_TTL > time.time() and st.get("device_id"):
            return
        began = time.time()
        r = self.http.get(STARTUP_PAGE, timeout=TIMEOUT)
        if not r.ok:
            raise errors.ApiError("startup page -> HTTP %s" % r.status_code)
        self._debug(
            "startup page: %d kB in %.2fs (encoding %s)"
            % (len(r.content) // 1024, time.time() - began, r.headers.get("Content-Encoding") or "none")
        )
        cookies = r.cookies.get_dict()
        import uuid

        st["device_id"] = st.get("device_id") or cookies.get("deviceId") or str(uuid.uuid4())
        st["session_id"] = cookies.get("sessionId") or st.get("session_id") or str(uuid.uuid4())
        st.setdefault("device_uuid", str(uuid.uuid4()))
        st["consts"] = self._client_constants(_app_constants(r.text))
        # The key the parental lock PIN is encrypted with (see Personal.verify_pin).
        key = re.search(r'"rsaPublicKey"\s*:\s*"([^"]+)"', r.text)
        if key:
            st["pin_key"] = key.group(1).replace("\\u002F", "/").replace("\\/", "/")
        st["config_at"] = time.time()
        st.save()

    def _client_constants(self, live):
        """Return the client constants: the page's, else the ones kept from an earlier page (logged).

        :param live: the startup page's CLIENT_CONSTANTS it has (see _app_constants)
        :raises errors.ClientRefusedError: one the page lacks was never kept either
        """
        st = self._state
        missing = [k for k in CLIENT_CONSTANTS if k not in live]
        if not missing:
            st["consts_at"] = time.time()
            return live
        kept = dict(st.get("consts") or {}, **live)
        unknown = [k for k in missing if not kept.get(k)]
        if unknown:
            raise errors.ClientRefusedError("startup page has no %s, and none was kept" % ", ".join(unknown))
        since = time.strftime(" of %Y-%m-%d", time.localtime(st["consts_at"])) if st.get("consts_at") else ""
        self._warning("startup page has no %s: going on with the kept ones%s" % (", ".join(missing), since))
        return kept

    def _const(self, key):
        return self._state["consts"][key]

    def _headers(self, flow, step, token, account):
        st = self._state
        device_id, session_id = st["device_id"], st["session_id"]
        import hashlib
        import uuid

        tracking_id = str(uuid.uuid4())
        call_time = str(int(time.time() * 1000))
        h = {
            "Accept": "application/json, text/plain, */*",
            "Origin": BASE_URL,
            "Referer": BASE_URL + "/",
            "app_key": self._const("CMS_CONFIGURATION_API_KEY"),
            "app_version": self._const("APP_VERSION"),
            "Device-Id": device_id,
            "Device-Name": DEVICE_NAME,
            "Device-Density": "xhdpi",
            "tenant": "tv",
            "X-User-Agent": "web|web|%s-%s|%s|1" % (BROWSER, BROWSER_VERSION, self._const("APP_VERSION")),
            "X-Call-Type": "AUTH_USER" if token else "GUEST_USER",
            "x-tv-flow": flow,
            "x-request-session-id": session_id,
            "x-request-tracking-id": tracking_id,
            "x-call-time": call_time,
            "x-txn-id": hashlib.sha256((tracking_id + session_id + device_id + call_time).encode()).hexdigest()[:32],
            "Pragma": "akamai-x-cache-on,akamai-x-check-cacheable,akamai-x-get-cache-key",
        }
        if step:
            h["x-tv-step"] = step
        if token:
            h["bff_token"] = token
            if account:
                h["X-Channel-Map-Id"] = str(account.get("channelMap_id", ""))
                h["x-user-id"] = str(account.get("user_id", ""))
                h["x-account-details"] = account_details(account)
        return h

    def send(self, path, flow, step=None, params=None, method="GET", body=None, token=None, account=None):
        """Make a bifrost request and return its response, whatever its status (see answer).

        :param token: the access token of a call with the login; None for a guest call
        :param account: the account (see Auth.account) whose headers a call with the login carries
        """
        self.bootstrap()
        query = {"natco_key": self._const("NATCO_KEY"), "app_language": LANGUAGE, "natco_code": NATCO}
        query.update(params or {})
        url = self._const("BFF_BASE_URL") + path
        headers = self._headers(flow, step, token, account)
        return self.http.request(method, url, params=query, json=body, headers=headers, timeout=TIMEOUT)

    def call(self, path, flow, step=None, params=None, method="GET", body=None):
        """Make a guest bifrost call (no login) and return its JSON answer (see answer)."""
        return answer(self.send(path, flow, step, params, method, body), method, path)


def max_age(r):
    """Return how many seconds the response stays good (its Cache-Control max-age); None if it does not say."""
    found = re.search(r"max-age=(\d+)", r.headers.get("Cache-Control") or "")
    return int(found.group(1)) if found else None


def answer(r, method, path):
    """Return a bifrost response's JSON ({} if empty).

    :raises errors.ApiError: an error status (its `status` set), or not JSON
    """
    if not r.ok:
        message = "%s %s -> HTTP %s: %s" % (method, path, r.status_code, r.text[:300])
        if r.status_code == 400 and _error_code(r) == CODE_CLIENT_REFUSED:
            raise errors.ClientRefusedError(message, code=CODE_CLIENT_REFUSED, status=r.status_code)
        raise errors.ApiError(message, status=r.status_code)
    try:
        return r.json() if r.content else {}
    except ValueError:
        raise errors.ApiError("%s %s -> HTTP %s, not JSON: %s" % (method, path, r.status_code, r.text[:300])) from None


def account_details(acc):
    """Return the x-account-details header: the shape the web client builds from /user/account."""
    details = {
        "accountType": acc.get("account_type"),
        "userId": acc.get("user_id"),
        "recordingEnabledDVR": acc.get("is_recording_enabled"),
        "channelMapId": acc.get("channelMap_id"),
        "rightsGroupIds": acc.get("rightsGroup_ids"),
        "releaseSlot": acc.get("release_slot"),
        "accountId": acc.get("account_id"),
    }
    vod = (acc.get("managed_settings") or {}).get("TVSOA-setting-VodEnabled")
    if vod:
        details["vodEnabled"] = vod
    return json.dumps(details, separators=(",", ":"))


def _error_code(r):
    """Return the error code of a bifrost error answer; None if it has none."""
    try:
        return r.json().get("code")
    except (ValueError, AttributeError):
        return None


def _app_constants(page):
    """Return the CLIENT_CONSTANTS the startup page's window.APP_CONSTANTS has (none if the page has no such script)."""
    m = re.search(r"window\.APP_CONSTANTS\s*=\s*(\{.*?\})\s*</script>", page, re.S)
    if not m:
        return {}
    try:
        live = json.loads(m.group(1))
    except ValueError:
        return {}
    return {k: live[k] for k in CLIENT_CONSTANTS if live.get(k)}
