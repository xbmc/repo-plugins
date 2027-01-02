"""Spectrum TV (Charter) client: live channels, guide, On Demand and search.

Everything real needs a signed-in Spectrum account. Signing in uses Spectrum's
living-room TV client (`stva-androidtv`) with username and password and public
PKCE, which works away from home with no captcha; or the automatic in-home
no-password sign-in on the account's own Spectrum home internet. From then on
the add-on lives off the OAuth2 refresh token, which needs no home network -
Spectrum rotates the refresh token on every renewal, so the new one is saved
each time and the session keeps itself alive from anywhere.

Hosts (from the public web api-config,
https://assets.spectrum.net/oneapp-ovp/apiconfig/envs/prod/pi_nxt/1.0.json):
- ``apis.spectrum.net``      OAuth2 token, customer location
- ``apis-vid.spectrum.net``  channels, live stream session, aegis
- ``apis-drm.spectrum.net``  Widevine / PlayReady licence
- ``stva-epgs-cf-v4.ipvideo.prd.spectrum.net``  guide

Playback is DASH + Widevine. The live-stream call returns the manifest URL, an
``x-set-ast`` header and an aegis session token; the Widevine licence needs
both ``Authorization: Bearer <access>`` and ``AST-Authorization: <ast>``. Only
three streams may be open per account, so a session is released
(``DELETE .../aegis/v1``) when it stops, and refreshed while it plays
(service.py).

Which channels play is Spectrum's decision, from the account's plan and from
where it is watched; ``onlineEntitled`` and ``availableOutOfMarket`` say so.
They are read and followed here, never worked around.

On Demand and search are the ``nns`` service: pages whose entries link to the
next page. Titles that cost extra (a price on their stream) are left out.
"""

import base64
import hashlib
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit

import requests

AUTH = "https://apis.spectrum.net"
VID = "https://apis-vid.spectrum.net"
DRM = "https://apis-drm.spectrum.net"
GUIDE = "https://stva-epgs-cf-v4.ipvideo.prd.spectrum.net"
NNS = "https://stva-nns-cf-v4.ipvideo.prd.spectrum.net"
IMAGES = "https://cdnimg.spectrum.net"
ASSETS = "https://stva-assets.ipvideo.prd.spectrum.net"     # public lists
SMARTTV = VID + "/ipvs/api/smarttv/"                        # changes to the account
ACCOUNT = VID + "/lantern/api/smarttv/"                     # and reading it

# Spectrum's web client (PKCE), used for automatic in-home sign-in and normal
# API calls. The living-room TV client below uses the public PKCE password path
# (no captcha) for typed username/password sign-in.
CLIENT = "stva-ovp"
CLIENT_VERSION = "18.2.0"
# Living-room clients use the same public PKCE password path without the web
# client's captcha / home-network gate.
TV_CLIENT = "stva-androidtv"
TV_VERSION = "10.17.0"
TV_OS_VERSION = "Android"
OS_VERSION = "Linux"
REDIRECT = "https://watch.spectrum.net"       # the website's OAuth redirect; auto-access checks it
# The website's in-home auto-access call, then the older one, tried in turn.
AUTO_PATHS = ("/auth/oauth/v2/consumer/ca/aa-network/auth", "/auth/oauth/v2/consumer/aa/ip/auth")
LIVE_CSID = "stva_ovp_pc_live"
VOD_CSID = "stva_ovp_pc_vod"
# What can be played, as each kind of stream wants it said
LIVE_BODY = {"deviceCapabilities": {"packaging": "dash", "drm": "cenc", "videoCodecs": ["avc"],
                                    "audioCodecs": ["aac", "ac3", "eac3"]}}
VOD_BODY = {"drmEncodings": [{"drm": "cenc", "encoding": "dash"}]}
NNS_PROFILE = "ovp_acc_v14"                 # the website's page layout
FRONT = "/nns/V1/vodportal/frontdoor"         # On Demand
ORIGINALS = "/datum/vod/v1/spectrum-originals.json"
RECORDING = "dvr:"                           # before a recording's id, where On Demand has an asset
REGION_AGE = 86400                           # look the lineup up once a day
WIDEVINE_LICENCE = DRM + "/drm/licenseServer/widevine/v2"

TIMEOUT = 10        # Kodi's exit waits for a request the service still has running
REFRESH_MARGIN = 300                         # renew the access token this many seconds early


class ApiError(Exception):
    pass


class AuthError(ApiError):
    """The sign-in is missing, expired or was refused: sign in again."""


class NotEntitled(ApiError):
    """Not included for this account, or not where it is being watched."""


class NotHere(NotEntitled):
    """In the plan, but only at home."""


class TooManyStreams(ApiError):
    """The account already has as many streams open as Spectrum allows."""


class NoAnswer(ApiError):
    """Spectrum did not answer, or Kodi is closing: worth keeping the sign-in."""


class NeedsHomeNetwork(AuthError):
    """Spectrum will sign in this way only on the account's own home internet
    (it wants a captcha token otherwise, which the add-on does not forge)."""


def image(uri, width=400, logo=False):
    """The full address of an artwork path from the API."""
    if not uri:
        return ""
    if uri.startswith("http"):
        return uri
    parts = urlsplit(uri)
    q = dict(parse_qsl(parts.query), width=width)
    if logo:
        q["sourceType"] = "colorHybrid"
    return IMAGES + parts.path + "?" + urlencode(q)


class SpectrumTV(object):

    def __init__(self, signin=None, save=None, log=None, session=None, load=None, timeout=TIMEOUT, stop=None,
                 load_region=None, save_region=None):
        # signin: {access, refresh, expires, device, client, version} as the
        # automatic sign-in builds it. save(signin): persist it, because
        # Spectrum rotates the refresh token on each renewal.
        self.signin = signin or {}
        self.save = save or (lambda s: None)
        # load(): the saved sign-in as it is now. The menus and the service
        # are separate scripts; whichever renews first, the other reads it.
        self.load = load
        # The account's area, kept apart from the sign-in: saving it there
        # could put an old token back over one the service just renewed.
        self.load_region = load_region or (lambda: None)
        self.save_region = save_region or (lambda r: None)
        self._region = None
        self.log = log or (lambda m: None)
        self.timeout = timeout
        # stop(): True once Kodi is closing, so a loop of requests can give up
        self.stop = stop or (lambda: False)
        self.s = session or requests.Session()
        self.s.headers.update({"Accept": "application/json"})
        self._location = self._parental = self._rights = None
        self._visit = (uuid.uuid4().hex + uuid.uuid4().hex)[:50]   # one analytics visit id per run

    # -- sign-in ---------------------------------------------------------------

    @property
    def signed_in(self):
        return bool(self.signin.get("refresh") or self.signin.get("access"))

    def _client(self):
        return self.signin.get("client") or CLIENT

    def _client_headers(self):
        # Exactly what the website sends on a signed-in call, no more: an extra
        # or missing header (a filled-in persistent-device-id, X-Entitlements)
        # makes the request look unlike the real client to Spectrum's risk
        # checks. x-client-quantum-visit-id is an analytics id the site always
        # carries; it is kept for the session so calls share one.
        return {"x-client-id": self._client(),
                "x-client-device-id": self.signin.get("device") or "",
                "x-client-version": self.signin.get("version") or CLIENT_VERSION,
                "x-client-os-version": self.signin.get("os") or OS_VERSION,
                "x-client-quantum-visit-id": self._visit}

    def _renew(self, force=False):
        """Exchange the refresh token for a fresh access token; save the
        rotated refresh token. force: the current access token was refused,
        so renew even if a concurrent script just saved one that may also be
        stale."""
        if not force and self._reload():
            return
        if self.stop():
            raise NoAnswer("Kodi is closing")
        refresh = self.signin.get("refresh")
        if not refresh:
            raise AuthError("no refresh token; sign in again")
        try:
            # TIMEOUT, not self.timeout: a renewal cut short loses the rotated
            # refresh token, so it is never the request that is shortened.
            r = self.s.post(AUTH + "/auth/oauth/v2/token", timeout=TIMEOUT,
                            headers=self._client_headers(),
                            data={"client_id": self._client(), "grant_type": "refresh_token",
                                  "refresh_token": refresh})
        except requests.RequestException as exc:
            raise NoAnswer("token: no answer (%s)" % type(exc).__name__)
        if r.status_code in (400, 401, 403):
            if not force and self._reload():   # the other script renewed it just now
                return
            raise AuthError("sign in again (%s)" % (self._reason_code(r) or r.status_code))
        if not r.ok:
            raise ApiError("token: HTTP %s" % r.status_code)
        try:
            t = r.json()
        except ValueError:
            raise ApiError("token: no JSON")
        if not t.get("access_token"):
            raise AuthError("no access token in the renewal")
        self.signin.update(access=t["access_token"],
                           refresh=t.get("refresh_token") or refresh,
                           expires=time.time() + int(t.get("expires_in") or 0))
        self.save(self.signin)
        self.log("access token renewed, %d min" % (int(t.get("expires_in") or 0) / 60))

    def _reload(self):
        """Whether the saved sign-in is a newer one with a good token; it is
        used from here on."""
        saved = self.load() if self.load else None
        if not saved or saved.get("access") == self.signin.get("access") \
                or float(saved.get("expires") or 0) - time.time() < REFRESH_MARGIN:
            return False
        self.signin = saved
        return True

    def _access(self):
        if not self.signed_in:
            raise AuthError("not signed in")
        if not self.signin.get("access") or float(self.signin.get("expires") or 0) - time.time() < REFRESH_MARGIN:
            self._renew()
        return self.signin["access"]

    @staticmethod
    def _token_rejected(r):
        """Whether Spectrum refused the access token itself: a 401, or a 403
        where the token was blacklisted (it invalidates a session's old
        tokens when the account signs in again). A fresh token via refresh
        fixes both; a plain 403 (not entitled, blocked) does not."""
        if r.status_code == 401:
            return True
        if r.status_code == 403:
            return "TOKEN" in SpectrumTV._reason_code(r).upper()
        return False

    def _call(self, method, url, **kw):
        """One signed-in request, repeated once with a new token when the old
        one is refused (expired, or blacklisted after a new sign-in)."""
        r = None
        for attempt in (0, 1):
            if self.stop():
                raise NoAnswer("Kodi is closing")
            headers = dict(self._client_headers(), Authorization="Bearer " + self._access())
            try:
                r = self.s.request(method, url, headers=headers, timeout=self.timeout, **kw)
            except requests.RequestException as exc:
                raise NoAnswer("no answer (%s)" % type(exc).__name__)
            if attempt or not self._token_rejected(r):
                break
            self._renew(force=True)
        return r

    def _get(self, url, params=None):
        r = self._call("GET", url, params=params)
        if not r.ok:
            raise ApiError("%s: HTTP %s" % (urlsplit(url).path.rsplit("/", 1)[-1], r.status_code))
        try:
            return r.json()
        except ValueError:
            raise ApiError("%s: not JSON" % urlsplit(url).path.rsplit("/", 1)[-1])

    def _send(self, method, url, body=None):
        """A change on the account; raises ApiError when it was not made."""
        r = self._call(method, url, **({"json": body} if body is not None else {}))
        if not r.ok:
            raise ApiError("%s %s: HTTP %s" % (method, urlsplit(url).path.split("/smarttv/")[-1].split("/")[0],
                                               r.status_code))
        return r

    def sign_out(self):
        """End this sign-in at Spectrum (best effort) and forget it."""
        try:
            self._call("POST", AUTH + "/auth/oauth/v2/logout/local")
        except ApiError as exc:
            self.log("sign-out at Spectrum: %s" % exc)
        self.signin = {}
        self.save({})

    # -- signing in ------------------------------------------------------------
    # Automatic sign-in: the website's in-home no-password endpoints (the web
    # client stva-ovp), which Spectrum grants on the account's own home line.
    # It returns a code that is exchanged for the access and refresh tokens;
    # from then on the refresh token keeps the session alive from anywhere.

    @staticmethod
    def _pkce():
        verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return verifier, challenge

    def _authorize(self, path, device, headers=None, form=None, captcha_error=NeedsHomeNetwork,
                   client=None, version=None, os_version=None, redirect=True):
        """Ask Spectrum's auth to authorize this device; returns (code,
        verifier). Raises AuthError/NeedsHomeNetwork on a refusal."""
        client, version, os_version = client or CLIENT, version or CLIENT_VERSION, os_version or OS_VERSION
        verifier, challenge = self._pkce()
        data = {"client_id": client, "response_type": "code", "state": "state",
                "client_device_id": device, "supportSMB": "false", "code_challenge": challenge,
                "code_challenge_method": "S256", "nonce": uuid.uuid4().hex}
        if redirect:
            data["redirect_uri"] = REDIRECT
        data.update(form or {})
        client_headers = {"x-client-id": client, "x-client-device-id": device, "x-client-version": version,
                          "x-client-os-version": os_version, "x-client-quantum-visit-id": self._visit}
        client_headers.update(headers or {})
        if self.stop():
            raise NoAnswer("Kodi is closing")
        try:
            r = self.s.post(AUTH + path, data=data, headers=client_headers, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ApiError("sign-in: no answer (%s)" % type(exc).__name__)
        name = self._reason_code(r).upper()
        if "RE_TOKEN" in name or "RECAPTCHA" in name or "WG_PROXY" in name or "THMX" in name:
            raise captcha_error(name)
        if "TMSID" in name:
            raise ApiError("sign-in: %s" % name)
        if r.status_code in (400, 401, 403) or "DENIED" in name or "UNAUTHORIZED" in name \
                or "CREDENTIAL" in name or "CREDS" in name or "ACCOUNT_NOT_FOUND" in name \
                or "ACCOUNT_SUSPENDED" in name or "ACCOUNT_INACTIVE" in name:
            raise AuthError(name or "refused (%s)" % r.status_code)
        if not r.ok:
            raise ApiError("sign-in: HTTP %s %s" % (r.status_code, name))
        j = r.json() if r.content else {}
        code = j.get("code") or j.get("authCode") or parse_qs(
            urlsplit(j.get("redirectURL") or "").query).get("code", [""])[0]
        if not code:
            raise AuthError("no sign-in code")
        return code, verifier

    def _exchange(self, code, device, verifier, client=None, version=None, os_version=None):
        """Turn an authorize code into the saved sign-in."""
        client, version, os_version = client or CLIENT, version or CLIENT_VERSION, os_version or OS_VERSION
        if self.stop():
            raise NoAnswer("Kodi is closing")
        try:
            r = self.s.post(AUTH + "/auth/oauth/v2/token", timeout=self.timeout,
                            headers={"x-client-id": client, "x-client-device-id": device,
                                     "x-client-version": version, "x-client-os-version": os_version,
                                     "x-client-quantum-visit-id": self._visit},
                            data={"client_id": client, "grant_type": "authorization_code", "code": code,
                                  "client_device_id": device, "code_verifier": verifier})
        except requests.RequestException as exc:
            raise ApiError("sign-in token: no answer (%s)" % type(exc).__name__)
        if not r.ok:
            raise AuthError("sign-in token: HTTP %s" % r.status_code)
        t = r.json()
        if not t.get("access_token"):
            raise AuthError("no token after sign-in")
        self.signin = {"access": t["access_token"], "refresh": t.get("refresh_token", ""),
                       "expires": time.time() + int(t.get("expires_in") or 0),
                       "device": device, "pdevice": device, "client": client, "version": version,
                       "os": os_version}
        self.save(self.signin)

    def auto_sign_in(self):
        """Sign in with no password, on the account's own Spectrum home
        internet (auto-access), the way the website does. Raises
        NeedsHomeNetwork when Spectrum wants a captcha instead (i.e. this is
        not the home connection), AuthError when it refuses outright."""
        device = str(uuid.uuid4())
        home = None
        for path in AUTO_PATHS:
            if self.stop():
                raise NoAnswer("Kodi is closing")
            try:
                code, verifier = self._authorize(path, device)
            except NeedsHomeNetwork as exc:
                home = exc                         # not on the home network; the clearest reason
                continue
            except ApiError as exc:                # AuthError too; try the next endpoint
                home = home or exc
                continue
            self._exchange(code, device, verifier)
            return
        raise home or AuthError("auto-access refused")

    def password_sign_in(self, username, password):
        """Sign in with the living-room TV client's public PKCE password path."""
        if not username or not password:
            raise AuthError("username and password required")
        device = str(uuid.uuid4())
        basic = "Basic " + base64.b64encode(("%s:%s" % (username, password)).encode("utf-8")).decode("ascii")
        code, verifier = self._authorize(
            "/auth/oauth/v2/consumer/video/password/auth", device,
            headers={"Authorization": basic, "Accept-Language": "en"},
            form={"supportMDUBulk": "false"},
            client=TV_CLIENT, version=TV_VERSION, os_version=TV_OS_VERSION, redirect=False)
        self._exchange(code, device, verifier, client=TV_CLIENT, version=TV_VERSION, os_version=TV_OS_VERSION)

    # -- account / location ----------------------------------------------------

    def location(self):
        """Where Spectrum places this connection: {behindOwnModem, inMarket,
        inUS, stateAbbr, geoDMA, ...}."""
        if self._location is None:
            self._location = self._get(AUTH + "/pinxt/customer/location/v1") or {}
        return self._location

    # -- channels --------------------------------------------------------------

    def channels(self):
        """Every channel of the lineup. Each:
        {id, name, callSign, number, logo, tmsId, genres, hd, online,
        entitled, out_of_home, in_market, blocked, stream_uri}."""
        rows = self._get(VID + "/lantern/lrs/api/smarttv/channels/v3", params={"streamVersion": 5})
        out = []
        for c in rows or []:
            uri = c.get("streamUri") or ""
            sid = uri.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
            numbers = c.get("channelNumbers") or []
            out.append({
                "id": sid,
                "name": c.get("networkName") or c.get("callSign") or sid,
                "callSign": c.get("callSign") or "",
                "number": numbers[0] if numbers else None,
                "logo": image(c.get("logoUri"), 300, logo=True),
                "tmsId": str(c.get("tmsGuideId") or ""),
                "genres": [g for g in (c.get("genres") or []) if g],
                "hd": bool(c.get("hd")),
                "online": bool(c.get("online")),
                "entitled": bool(c.get("onlineEntitled")),
                "out_of_home": bool(c.get("availableOutOfMarket")),
                "in_market": bool(c.get("availableInMarket")),
                "blocked": bool(c.get("parentallyBlocked")),
                "stream_uri": uri,
            })
        return out

    def playable_channels(self):
        """The channels Spectrum includes for this account and place. The
        ones blocked by parental controls are among them (see locked)."""
        away = not self.location().get("behindOwnModem")
        return [c for c in self.channels() if c["online"] and c["entitled"] and (c["out_of_home"] or not away)]

    def favourite_channels(self):
        """The tmsIds of the account's favourite channels."""
        rows = self._get(VID + "/lantern/lrs/api/smarttv/favorites/channels/v1")
        return [str(r.get("tmsGuideId")) for r in rows or []]

    def set_favourite(self, tms_id, number, on):
        self._send("POST", SMARTTV + "favorites/channels/v1/" + ("add" if on else "remove"),
                   {"tmsGuideId": tms_id, "channel": number})

    def trending(self):
        """The tmsIds of the channels most watched now, first first."""
        try:
            r = self.s.get("%s/datum/linear/v1/%s.json" % (ASSETS, self.region().get("division")), timeout=TIMEOUT)
            return [str(x.get("tmsGuideId")) for x in r.json()] if r.ok else []
        except (requests.RequestException, ValueError):
            return []

    def sports(self, hours=24):
        """Games on now and in the next hours: [{title, league, start, live,
        image, channels (tmsIds)}]."""
        rows = self._get(VID + "/epgs/sports/v1/games/schedule", params={
            "division": self.region().get("division"), "startDateTime": int(time.time()), "hours": hours})
        return [{"title": g.get("title") or " - ".join(t.get("nickName") or t.get("name") or "" for t in g.get("teams") or []),
                 "teams": " at ".join(" ".join(x for x in (t.get("city"), t.get("nickName") or t.get("name")) if x)
                                      for t in sorted(g.get("teams") or [], key=lambda t: bool(t.get("homeTeam")))),
                 "league": g.get("leagueName") or g.get("league") or "",
                 "start": int(g.get("gameStartTimeSec") or g.get("programStartTimeSec") or 0),
                 "live": bool(g.get("liveAiring")), "image": image(g.get("imageUrl")),
                 "channels": [str(x) for x in g.get("tmsGuideIds") or []]} for g in rows or []]

    # -- parental controls ------------------------------------------------------
    # As on the website: they apply when the account has a PIN. Then blocked
    # channels, titles and ratings need it, and it goes along with the stream
    # request (as its MD5, the form Spectrum takes it in).

    def parental(self):
        """{on, ratings (blocked, upper case), unrated}. Raises ApiError
        rather than guess that nothing is blocked."""
        if self._parental is None:
            on = bool(self._get(ACCOUNT + "parentalcontrol/v1").get("pinSet"))
            found = {"on": on, "ratings": set(), "unrated": False}
            if on:
                j = self._get(ACCOUNT + "parentalcontrol/v1/ratings").get("parentalControls") or {}
                found["ratings"] = {str(r.get("rating")).strip().upper() for k in ("TVRatings", "MovieRatings")
                                    for r in j.get(k) or [] if r.get("blocked")}
                found["unrated"] = bool(j.get("blockUnrated"))
            self._parental = found
        return self._parental

    def locked(self, blocked=False, rating=""):
        """Whether something needs the PIN."""
        p = self.parental()
        rating = (rating or "").strip().upper()
        return p["on"] and (bool(blocked) or (rating in p["ratings"] if rating else p["unrated"]))

    def check_pin(self, pin):
        """The PIN as Spectrum takes it, or "" when it is wrong."""
        coded = hashlib.md5(pin.encode("utf-8")).hexdigest()
        r = self._call("POST", SMARTTV + "parentalcontrol/v1/pin/validate", json={"parentalControlPIN": coded})
        if r.ok:
            return coded
        if r.status_code >= 500 or r.status_code == 404:
            raise ApiError("PIN: HTTP %s" % r.status_code)
        return ""

    # -- guide -----------------------------------------------------------------

    def guide(self, tms_ids, hours=4, start=None):
        """{tmsId: [programme]} for the given channels. programme:
        {title, desc, start, duration, image, genres, rating, type}. Spectrum
        caps the id list, so ask in batches of about 40."""
        if not tms_ids:
            return {}
        start = int(start or time.time())
        out = {}
        for i in range(0, len(tms_ids), 40):
            batch = [t for t in tms_ids[i:i + 40] if t]
            if not batch:
                continue
            grid = self._get(GUIDE + "/epgs/api/smarttv/guide/v4/twctv/grid",
                             params={"hours": hours, "startDateTime": start, "tmsIds": ",".join(batch)})
            for tms, progs in (grid or {}).items():
                out[str(tms)] = [{
                    "title": p.get("title") or "",
                    "desc": p.get("shortDesc") or "",
                    "start": int(p.get("startTimeSec") or 0),
                    "duration": int(p.get("durationMinutes") or 0) * 60,
                    "image": image(p.get("imageUrl")),
                    "genres": [g for g in (p.get("genres") or []) if g],
                    "rating": p.get("rating") or "",
                    "type": (p.get("metadata") or {}).get("type") or p.get("programType") or "",
                    "episode_title": (p.get("metadata") or {}).get("title") or "",
                    "season": (p.get("metadata") or {}).get("season") or 0,
                    "episode": (p.get("metadata") or {}).get("episode") or 0,
                    "vodseries": str(p.get("vodTmsSeriesId") or ""),   # for Start Over / look-back
                } for p in (progs or [])]
        return out

    def restart_asset(self, vod_series_id, airtime):
        """The catch-up (Start Over / look-back) VOD asset for a live
        programme: its series looked up at that airtime, the way the website's
        Start Over does. '' when Spectrum offers no restart for it."""
        if not vod_series_id:
            return ""
        j = self._nns("/nns/V1/series/tmsproviderseriesid/%s" % vod_series_id, app="guide",
                      airtimeUtcSec=int(airtime or 0))
        found = [""]

        def walk(node):
            if found[0]:
                return
            if isinstance(node, dict):
                for s in node.get("streamList") or []:
                    if s.get("type") == "ONLINE_ONDEMAND":
                        sp = s.get("streamProperties") or {}
                        if sp.get("providerAssetID") and not sp.get("price"):
                            found[0] = sp["providerAssetID"]
                            return
                aid = node.get("providerAssetID") or node.get("watchListProviderAssetID")
                if aid:
                    found[0] = aid
                    return
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(j)
        return found[0]

    def now_next(self, tms_ids):
        """{tmsId: (now, next)} from the guide, for channel subtitles."""
        g = self.guide(tms_ids, hours=6)
        now = time.time()
        out = {}
        for tms, progs in g.items():
            progs = sorted(progs, key=lambda p: p["start"])
            cur = next((p for p in progs if p["start"] <= now < p["start"] + (p["duration"] or 0)), None)
            later = next((p for p in progs if p["start"] >= now), None)
            out[tms] = (cur, later)
        return out

    # -- On Demand and search ---------------------------------------------------

    def _nns(self, uri, **params):
        """One page of the catalogue. uri: a link from another page, or a
        path; the account's lineup goes along, as the website sends it."""
        loc = self.location()
        where = "In_Home" if loc.get("behindOwnModem") else "In_Market" if loc.get("inMarket") else "Out_Of_Market"
        parts = urlsplit(uri)
        q = {"profile": NNS_PROFILE, "deviceLocation": where, "watchOnDemand": "true", "hideOnDemand": "false",
             "watchLive": "true", "tvodRent": "false", "tvodWatch": "false", "geoDMA": loc.get("geoDMA") or "",
             "profileConfigurationHttpCachingStrategy": "MAX_AGE",
             "profileConfigurationEnablePersonalizedRecommendations": "false"}
        q.update(self.region())
        q.update(parse_qsl(parts.query))
        q.update(params)
        # Personal rows are not on the shared catalogue server.
        return self._get((VID if "/recommendations/personalized" in parts.path else NNS) + parts.path, params=q)

    def region(self):
        """{lineup, vodId, division} of the account, looked up once a day.
        The division is only in the links of the On Demand front page; search
        answers 400 without it."""
        device = self.signin.get("device") or ""        # new with each sign-in, which may be another account
        kept = self._region or self.load_region() or {}
        if not kept.get("division") or kept.get("device") != device or time.time() - float(kept.get("at") or 0) > REGION_AGE:
            j = self._get(VID + "/lantern/api/smarttv/lineup/v1")
            kept = {"lineup": j.get("lineupId") or "", "vodId": j.get("vodId") or ""}
            front = self._get(NNS + FRONT, params=dict(kept, profile=NNS_PROFILE))
            links = [dict(parse_qsl(urlsplit(r.get("uri") or "").query)) for r in front.get("results") or []]
            kept.update(division=next((x["division"] for x in links if x.get("division")), ""), at=time.time(), device=device)
            self.save_region(kept)
        self._region = kept
        return {k: kept[k] for k in ("lineup", "vodId", "division") if kept[k]}

    def on_demand(self, uri="", shelf=None):
        """An On Demand page: (folders, titles). folders: {name, uri, shelf,
        image}: another page, or a shelf of this one (by its place) when
        Spectrum has no page for the whole shelf. shelf: list that shelf."""
        page = self._originals() if uri == ORIGINALS else self._nns(uri or FRONT)
        rows = page.get("results") or []
        if not rows and isinstance(page.get("media"), list):
            rows = page["media"]
        if shelf is not None:
            rows = rows[shelf].get("media") or [] if shelf < len(rows) else []
        folders, titles = [], []
        for i, r in enumerate(rows):
            if r.get("type") in ("episode_list", "event"):
                t = self._title(r)
                if t:
                    titles.append(t)
            elif r.get("media"):
                own = r.get("uri") or ""
                folders.append({"name": r.get("name") or "", "uri": own or uri, "shelf": None if own else i,
                                "image": ""})
            elif r.get("type") == "media_list" and r.get("dynamicUris"):      # "For You" rows
                folders.append({"name": r.get("name") or "", "uri": r["dynamicUris"][0], "shelf": None, "image": ""})
            elif r.get("uri"):
                folders.append({"name": r.get("name") or "", "uri": r["uri"], "shelf": None,
                                "image": image(r.get("image_uri"))})
        return folders, titles

    def _originals(self):
        """Spectrum Originals: a public list in the catalogue's layout."""
        try:
            r = self.s.get(ASSETS + ORIGINALS, timeout=TIMEOUT)
            return r.json() if r.ok else {}
        except (requests.RequestException, ValueError):
            raise ApiError("originals: no answer")

    def vod_rights(self):
        """The On Demand providers the plan includes: {provider: whether
        parental controls lock it}; None when Spectrum does not say. The
        titles' own "entitled" is not to be trusted: it is true for channels
        outside the plan, which the stream call then refuses."""
        if self._rights is None:
            try:
                j = self._get(ACCOUNT + "entitlements/v1/vod")
            except AuthError:
                raise
            except ApiError as exc:
                self.log("On Demand providers: %s" % exc)
                return None
            self._rights = {x.get("product_provider"): lock for k, lock in (("entitled_unlocked", False), ("entitled_locked", True))
                            for x in j.get(k) or []}
        return self._rights

    def _included(self, providers):
        rights = self.vod_rights()
        return None if rights is None or not providers else any(p in rights for p in providers)

    def _about(self, r):
        """What a page says of a movie, episode or series, without how to play it."""
        d = r.get("details") or {}
        series = r.get("type") == "episode_list"
        return {"kind": "series" if series else "episode" if d.get("episode_number") else "movie",
             "title": r.get("title") or "", "uri": r.get("uri") or "", "image": image(r.get("image_uri")),
             "plot": d.get("long_desc") or d.get("short_desc") or "", "year": d.get("year") or 0,
             "genres": [g.get("name") for g in d.get("genres") or [] if g.get("name")],
             "rating": (d.get("allRatings") or [""])[0], "aired": d.get("original_air_date") or "",
             "season": d.get("season_number") or 0, "episode": d.get("episode_number") or 0,
             "show": r.get("seriesTitle") or "", "network": (r.get("network") or {}).get("name") or "",
             "entitled": self._included(d.get("allVPPs")), "asset": "", "duration": 0, "trailer": "",
             "blocked": bool(d.get("parentallyBlocked") or d.get("parentallyBlockedByRating")
                             or d.get("parentallyBlockedByChannel")),
             "series_id": str(r.get("tmsSeriesIdStr") or r.get("tmsSeriesId") or ""),
             "tms": (r.get("tmsProgramIds") or [""])[0], "watch_asset": d.get("watchListProviderAssetID") or "",
             "people": [{"id": c.get("tmsPersonId"), "name": c.get("name") or "", "as": c.get("character") or c.get("role") or "",
                         "kind": "director" if "direct" in (c.get("role") or "").lower() else "actor"}
                        for c in d.get("crew") or [] if c.get("tmsPersonId")]}

    def _title(self, r):
        """A movie, episode or series for a list; None when it only comes as
        a rental, or has no stream at all (live only)."""
        t = self._about(r)
        if t["kind"] == "series":
            return t
        rights = self.vod_rights()
        free = [(s.get("streamProperties") or {}, (s.get("network") or {}).get("product_provider"))
                for s in r.get("streamList") or [] if s.get("type") == "ONLINE_ONDEMAND"]
        free = [(s, p) for s, p in free if not s.get("price") and s.get("providerAssetID")]
        if not free:
            return None
        # The same title can come from several providers: one of the plan's,
        # then one in HD.
        best, provider = max(free, key=lambda x: (x[1] in (rights or {}), "HIGH_DEF" in (x[0].get("attributes") or [])))
        if rights is not None and provider:
            t["entitled"] = provider in rights
            t["blocked"] = t["blocked"] or bool(rights.get(provider))
        t.update(asset=best["providerAssetID"], duration=int(best.get("runtimeInSeconds") or 0),
                 rating=best.get("rating") or t["rating"], blocked=t["blocked"] or bool(best.get("parentallyBlockedByRating")),
                 trailer=best["providerAssetID"] if best.get("ipvsTrailerUrl") else "")
        return t

    def movie(self, uri):
        """A movie's (or single programme's) own page, as a title."""
        page = self._nns(uri, app="ondemand")
        found = (page.get("media") or {}).get("results") or [{}]
        return self._title(found[0])

    def series(self, uri):
        """(series title, [(season name, [episodes])]) with what can be
        played On Demand, newest season first as Spectrum lists them."""
        page = self._nns(uri, app="ondemand")
        out = []
        for s in page.get("seasons") or []:
            eps = [e for e in (self._title(x) for x in s.get("episodes") or []) if e]
            for e in eps:
                e["show"] = page.get("title") or ""
                e["kind"], e["in_series"] = "episode", True
            if eps:
                out.append((s.get("name") or "", eps))
        return self._title(page), out

    # -- the account's own lists --------------------------------------------------

    def positions(self):
        """Where titles were left, on any device: {asset: (seconds, length)}.
        Spectrum keeps the removed (hidden) and finished ones on its list."""
        rows = self._get(ACCOUNT + "bookmarks/v2", params={"tvodRent": "false", "tvodWatch": "false"}).get("result") or []
        return {str(r["providerAssetId"]): (int(r.get("playMarkerSeconds") or 0), int(r.get("runtimeSeconds") or 0))
                for r in rows if r.get("providerAssetId") and not r.get("hidden") and not r.get("complete")}

    def save_position(self, asset, seconds, length):
        """asset: of an On Demand title, or RECORDING + a recording's id."""
        path = "action/dvr/v1/bookmark/" + quote(asset[len(RECORDING):], safe="") if asset.startswith(RECORDING) \
            else "bookmarks/v2/" + quote(asset, safe="")
        self._send("POST", SMARTTV + path, {
            "playMarker": int(seconds), "entertainmentPlayMarker": int(seconds), "runtime": int(length),
            "apiRequestTimestampUTC": int(time.time())})

    def forget_positions(self, assets):
        """Take titles off Continue Watching."""
        self._send("POST", SMARTTV + "bookmarks/v2/hidden", {"providerAssetIds": list(assets)})

    def _pages(self, uris, read):
        """Several title pages at once, in order; the ones no longer there
        are left out."""
        self._access(), self.location(), self.region()          # once, before the threads

        def one(uri):
            try:
                return read(uri)
            except ApiError as exc:
                self.log("a title's page: %s" % exc)
                return None
        with ThreadPoolExecutor(6) as pool:
            found = [t for t in pool.map(one, uris) if t]
        if len(found) < len(uris):
            self.log("%d of %d titles left out: no page, or nothing to play" % (len(uris) - len(found), len(uris)))
        return found

    def continue_watching(self):
        return self._pages(["/nns/V1/event/providerassetid/" + quote(a, safe="") for a in self.positions()], self.movie)

    def _watchlist(self):
        return self._get(ACCOUNT + "watchList/v1", params={"tvodRent": "false", "tvodWatch": "false"}).get("result") or []

    def watchlist(self):
        def read(uri):
            return self.series(uri)[0] if "/series/" in uri else self.movie(uri)
        uris = []
        for r in self._watchlist():
            if r.get("series") or r.get("tmsSeriesId"):
                uris.append("/nns/V1/series/tmsproviderseriesid/%s" % (r.get("tmsSeriesIdStr") or r["tmsSeriesId"]))
            elif r.get("tmsProgramId") or r.get("tmsProgramIds"):
                uris.append("/nns/V1/event/tmsid/%s" % (r.get("tmsProgramId") or r["tmsProgramIds"][0]))
            elif r.get("providerAssetId"):
                uris.append("/nns/V1/event/providerassetid/" + quote(str(r["providerAssetId"]), safe=""))
        return self._pages(uris, read)

    def set_watchlist(self, uri, on):
        """Add or remove a title by its page. The series an episode is from
        is not touched."""
        t = self.series(uri)[0] if "/series/" in uri else self.movie(uri)
        if not t:
            raise ApiError("watchlist: no such title")
        if t["kind"] == "series":
            self._send("POST" if on else "DELETE", SMARTTV + "watchList/v1/series/" + t["series_id"])
        elif on:
            self._send("POST", SMARTTV + "watchList/v1/assets/" + quote(t["watch_asset"] or t["asset"], safe=""))
        else:
            self._send("DELETE", SMARTTV + "watchList/v2/assets/" + t["tms"])
        return t["title"]

    @staticmethod
    def similar_uri(t):
        """The page of titles like this one."""
        if t.get("kind") == "series":
            return "/nns/V1/recommendations/tmsproviderseriesid/%s/similarto" % t["series_id"] if t.get("series_id") else ""
        return "/nns/V1/recommendations/tmsid/%s/similarto" % t["tms"] if t.get("tms") else ""

    def search(self, query):
        """(tmsIds of matching channels, titles, folders) for a search.
        titles: series and movies found On Demand. folders: people, teams."""
        channels, titles, folders = [], [], []
        for group in self._nns("/nns/V1/search/component", searchString=query).get("results") or []:
            for r in group.get("results") or []:
                name, kind = r.get("searchStringMatch") or "", r.get("resultType")
                if kind == "network":
                    channels += [str(x) for x in [r.get("tmsGuideServiceId")] + (r.get("ipTmsGuideServiceIds") or []) if x]
                elif kind in ("product", "series") and r.get("availableOndemand") and r.get("uri") and not r.get("price"):
                    titles.append({"kind": "series" if kind == "series" else "movie", "title": name, "uri": r["uri"],
                                   "image": image(r.get("image_uri")), "rating": (r.get("allRatings") or [""])[0],
                                   "asset": "", "entitled": self._included(r.get("allVPPs")), "tms": r.get("tmsProgramId") or "",
                                   "series_id": str(r.get("tmsSeriesId") or "")})
                elif kind == "results" and r.get("uri"):
                    folders.append({"name": name, "uri": r["uri"], "shelf": None, "image": image(r.get("image_uri"))})
        return channels, titles, folders

    # -- Cloud DVR --------------------------------------------------------------
    # From the code of Spectrum's website and TV app (docs/recon.md); not seen
    # with an account that has it.

    def has_dvr(self):
        """Whether the plan has Cloud DVR, as Spectrum's own apps ask it."""
        return bool((self._get(ACCOUNT + "user/capabilities/v3").get("cdvr") or {}).get("authorized"))

    def _recording(self, r):
        """A recorded (or scheduled) movie, episode or other programme as a
        title, with recording (its id), state ("scheduled", "inProgress",
        "completed", "failed"), start (epoch) and left (seconds); None when
        nothing of it is recorded."""
        found = [s.get("streamProperties") or {} for s in r.get("streamList") or []]
        props = next((p for p in found if (p.get("cdvrRecording") or {}).get("recordingId")), None)
        if not props:
            return None
        rec, mark, t = props["cdvrRecording"], props.get("bookmark") or {}, self._about(r)
        start, stop = int(rec.get("startTimeSec") or 0), int(rec.get("stopTimeSec") or 0)
        t.update(recording=str(rec["recordingId"]), state=rec.get("cdvrState") or "",
                 start=start or int(props.get("startTime") or 0) // 1000,
                 duration=int(props.get("runtimeInSeconds") or 0) or max(0, stop - start), entitled=True,
                 left=0 if mark.get("complete") else int(mark.get("playMarkerSeconds") or 0),
                 rating=props.get("rating") or t["rating"])
        return t

    def recordings(self, scheduled=False):
        """The recorded programmes, or those still to come. A series of which
        more is recorded is one title, whose page has its episodes."""
        page = self._nns("/nns/V1/cdvr/" + ("scheduled" if scheduled else "recorded"), cdvrEnabled="true")
        out = []
        for r in page.get("media") or []:
            latest = (r.get("details") or {}).get("latest_episode") or {}
            if (r.get("tmsSeriesIdStr") or r.get("tmsSeriesId")) and r.get("uri") and not scheduled:
                t = self._about(r)
                t.update(kind="series", count=int(r.get("totalCdvrRecordings") or 0), image=t["image"] or image(latest.get("image_uri")))
            else:
                t = self._recording(r) or self._recording(latest)
                if t and t["title"] != r.get("title") and r.get("title") and not t["show"]:
                    t["show"] = r["title"]
            if t:
                out.append(t)
        return sorted(out, key=lambda t: t["start"]) if scheduled else out

    def recorded_episodes(self, uri):
        """What is recorded of a series, newest season first as Spectrum lists them."""
        page = self._nns(uri, app="ondemand", cdvrEnabled="true")
        out = []
        for s in page.get("seasons") or []:
            for t in (self._recording(e) for e in s.get("episodes") or []):
                if t and t["state"] in ("inProgress", "completed"):
                    t.update(kind="episode", show=page.get("title") or "", in_series=True)
                    out.append(t)
        return out

    def recording_stream(self, recording, pin=""):
        opened = self._stream("/ipvs/api/smarttv/stream/cdvr/v3/" + quote(recording, safe=""), VOD_CSID, VOD_BODY, pin)
        if not opened["license_headers"]["AST-Authorization"]:       # then it is asked for, as Spectrum's app does
            r = self._call("GET", SMARTTV + "ast/cdvr/v2/" + quote(recording, safe=""))
            opened["license_headers"]["AST-Authorization"] = r.headers.get("x-set-ast") or ""
        return opened

    # -- playing ---------------------------------------------------------------

    def _stream(self, path, csid, body, pin=""):
        """Open a stream session: {manifest_url, license_url,
        license_headers, aegis, refresh}. Raises NotEntitled when Spectrum
        does not include it for this account or place. pin: check_pin's."""
        loc = self.location()
        flag = {True: "true", False: "false"}
        q = {"csid": csid, "dai-supported": "false", "drm-supported": "true", "vast-supported": "false",
             "secureTransport": "true", "use_token": "true", "storeToRecents": "false",
             "parentalControlsEnabled": flag[self.parental()["on"]], "stateAbbr": loc.get("stateAbbr") or "",
             "behindOwnModem": flag[bool(loc.get("behindOwnModem"))], "inMarket": flag[bool(loc.get("inMarket"))],
             "OTT": flag[not loc.get("behindOwnModem")]}
        if pin:
            q["parentalControlPIN"] = pin
        r = self._call("POST", VID + path, params=q, json=body)
        if r.status_code == 429:
            raise TooManyStreams(self._reason(r))
        if r.status_code in (403, 451):
            why = self._reason(r)
            raise (NotHere if "blockedOOH" in why else NotEntitled)(why)
        if not r.ok:
            raise ApiError("stream: HTTP %s %s" % (r.status_code, self._reason(r)))
        try:
            j = r.json()
        except ValueError:
            raise ApiError("stream: not JSON")
        address = j.get("streamUrl") or j.get("stream_url")
        if not address:
            raise ApiError("stream: no manifest")
        aegis, seconds = self._session(j)
        return {"manifest_url": address, "license_url": WIDEVINE_LICENCE,
                "license_headers": {"Authorization": "Bearer " + self.signin["access"],
                                    "AST-Authorization": r.headers.get("x-set-ast") or "",
                                    "Content-Type": "application/octet-stream"},
                "aegis": aegis, "refresh": seconds}

    @staticmethod
    def _session(j):
        """(session token, seconds to its refresh) of an answer: an object
        for live channels, plain fields for On Demand and refreshes."""
        a = j.get("aegis") or ""
        if isinstance(a, dict):
            return a.get("aegisToken") or "", int(a.get("aegisTokenRefreshSeconds") or 0)
        return a, int(j.get("token_refresh_seconds") or 0)

    def live_stream(self, channel_id, pin=""):
        return self._stream("/lantern/foc-ipvs/api/smarttv/stream/live/v6/" + channel_id, LIVE_CSID, LIVE_BODY, pin)

    def vod_stream(self, asset, pin=""):
        return self._stream("/ipvs/api/smarttv/stream/vod/v3/" + asset, VOD_CSID, VOD_BODY, pin)

    def trailer_stream(self, asset):
        return self._stream("/ipvs/api/smarttv/stream/vod/trailer/v3/" + asset, VOD_CSID, VOD_BODY)

    @staticmethod
    def _reason_code(r):
        try:
            j = r.json()
            return str(j.get("resultCodeName") or j.get("error_description") or j.get("error") or "")
        except ValueError:
            return ""

    @staticmethod
    def _reason(r):
        try:
            j = r.json()
            return j.get("resultMessage") or j.get("error") or j.get("resultCodeName") \
                or ", ".join(k for k, v in (j.get("context") or {}).items() if v is True) or j.get("failure") or ""
        except ValueError:
            return ""

    def refresh_session(self, aegis):
        """Keep a playing stream's session: (new token, seconds to the next
        refresh)."""
        j = self._get(VID + "/ipvs/api/smarttv/aegis/v1/refresh", params={"aegis": aegis})
        token, seconds = self._session(j)
        return token or aegis, seconds

    def release(self, aegis):
        """Give a stream session back (three at once per account)."""
        if not aegis:
            return False
        try:
            r = self._call("DELETE", VID + "/ipvs/api/smarttv/aegis/v1", params={"aegis": aegis})
        except ApiError as exc:
            self.log("giving the stream session back: %s" % exc)
            return False
        if not r.ok:
            self.log("giving the stream session back: HTTP %s %s" % (r.status_code, self._reason(r)))
        return r.ok
