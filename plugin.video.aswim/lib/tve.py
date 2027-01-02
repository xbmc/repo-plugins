"""TV-provider sign-in (Adobe Pass clientless REST API, the device flow).

The flow adultswim.com's own "Sign in with your TV provider" uses, done the way
a TV app does it (see docs/recon.md, TV provider):

  1. Register a client with the web app's software statement (read from the
     site's scripts at run time) -> client_id/secret; then a client token.
  2. POST /reggie/v1/AdultSwim/regcode -> a 7-character code.
  3. The user opens the authenticate URL below (Kodi shows it as a QR code;
     adultswim.com/activate, the code-entry page, no longer exists) and signs
     in with their provider.
  4. Poll /api/v1/tokens/authn until the sign-in lands.
  5. Per locked episode: /api/v1/authorize then /api/v1/tokens/media ->
     serializedToken, which the player hands to token.ngtv.io's token_spe as
     accessToken (accessTokenType=adobe), the same as asvp.js does.

No Kodi imports. `state` is a dict the caller persists; it holds the client
registration, the device id and the provider name. No password ever passes
through the add-on: the provider's own page takes it.
"""

import base64
import re
import time
import urllib.parse
import uuid

import requests

ADOBE = "https://api.auth.adobe.com"
REQUESTOR = "AdultSwim"
REQUESTOR_DOMAIN = "turner.com"
MVPD_CONFIG = "https://tvem.cdn.turner.com/v2/getConfig?platform=web&brand=AdultSwim"
# Resources tried, in order, when asking Adobe to authorise an episode. The
# site authorises the plain "AdultSwim" channel (its auth library builds an
# MRSS string only when given episode metadata, which the site does not
# pass); the MRSS form is kept as a fallback.
RESOURCES = (
    "AdultSwim",
    '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel><title>AdultSwim</title>'
    '<item><title>AdultSwim</title><guid>AdultSwim</guid></item></channel></rss>',
)
# Providers listed first in the picker (matched on the display name).
POPULAR = ("youtube", "directv", "xfinity", "spectrum", "dish", "sling", "hulu", "verizon",
           "cox", "optimum", "at&t", "frontier", "philo", "fubo")


class TveError(Exception):
    pass


class NotSignedIn(TveError):
    pass


class NotAuthorized(TveError):
    """Signed in, but the provider account does not include Adult Swim
    (Adobe's authorize answers 403 noAuthz)."""


def decode_token(serialized):
    """Adobe's serializedToken is base64; the website's auth library hands
    the player the decoded text (CryptoJS Utf8.stringify(Base64.parse(t))),
    and token_spe answers 2505 'Invalid token format' to the encoded form."""
    try:
        return base64.b64decode(serialized + "=" * (-len(serialized) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return serialized


class Tve(object):
    def __init__(self, state, page_scripts, session=None, log=None):
        """page_scripts: a callable returning the site's script texts (the
        software statement is read from them, once a day)."""
        self.state = state.setdefault("tve", {}) if isinstance(state, dict) else {}
        self.page_scripts = page_scripts
        self.s = session or requests.Session()
        self.log = log or (lambda m: None)
        if not self.state.get("device_id"):
            self.state["device_id"] = uuid.uuid4().hex

    # -- client registration ------------------------------------------------

    def _statement(self):
        if self.state.get("ss") and time.time() - self.state.get("ss_at", 0) < 86400:
            return self.state["ss"]
        for js in self.page_scripts():
            m = re.search(r'withSoftwareStatement\("([^"]+)"\)', js)
            if m:
                self.state.update(ss=m.group(1), ss_at=time.time())
                return m.group(1)
        raise TveError("software statement not found in the site's scripts")

    def _token(self, force=False):
        st = self.state
        if not force and st.get("at") and st.get("at_exp", 0) > time.time() + 60:
            return st["at"]
        for attempt in (0, 1):
            if attempt or not st.get("client_id"):
                r = self.s.post(ADOBE + "/o/client/register", json={"software_statement": self._statement()},
                                timeout=20)
                if not r.ok:
                    raise TveError("client register: %s %s" % (r.status_code, r.text[:120]))
                j = r.json()
                st.update(client_id=j["client_id"], client_secret=j.get("client_secret", ""))
            r = self.s.post(ADOBE + "/o/client/token", timeout=20, data={
                "grant_type": "client_credentials", "client_id": st["client_id"],
                "client_secret": st.get("client_secret", "")})
            if r.ok:
                j = r.json()
                st.update(at=j["access_token"], at_exp=time.time() + int(j.get("expires_in") or 3600))
                return st["at"]
            self.log("client token %s; registering again" % r.status_code)
        raise TveError("client token: %s %s" % (r.status_code, r.text[:120]))

    def _call(self, method, path, params=None, data=None):
        for attempt in (0, 1):
            headers = {"Authorization": "Bearer " + self._token(force=bool(attempt)), "Accept": "application/json"}
            r = self.s.request(method, ADOBE + path, params=params, data=data, headers=headers, timeout=20)
            if r.status_code != 401:
                return r
        return r

    def _dev(self, **kw):
        kw.update(requestor=REQUESTOR, deviceId=self.state["device_id"])
        return kw

    # -- providers ----------------------------------------------------------

    def providers(self):
        """[(mvpd id, display name)], popular providers first.

        Only the providers the website offers: Turner's config also lists
        ones marked hidden ("visible": false) or switched off for the web
        ("web": {"enabled": false}), which the site's picker leaves out."""
        j = self.s.get(MVPD_CONFIG, timeout=30).json()
        out, seen = [], set()

        def walk(o):
            if isinstance(o, dict):
                mid = o.get("adobeId") or o.get("mvpdId") or o.get("mvpd_id") or o.get("id")
                name = o.get("displayName") or o.get("display_name") or o.get("name") or o.get("title")
                hidden = o.get("visible") is False or (o.get("web") or {}).get("enabled") is False
                if isinstance(mid, str) and isinstance(name, str) and mid not in seen and mid.strip() \
                        and not hidden:
                    seen.add(mid)
                    out.append((mid, name.strip()))
                for v in o.values():
                    if isinstance(v, (dict, list)):
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(j.get("mvpd", j) if isinstance(j, dict) else j)

        def rank(p):
            low = p[1].lower()
            for i, key in enumerate(POPULAR):
                if key in low:
                    return (0, i, low)
            return (1, 0, low)
        return sorted(out, key=rank)

    # -- sign-in --------------------------------------------------------------

    def regcode(self):
        r = self._call("POST", "/reggie/v1/%s/regcode" % REQUESTOR,
                       data={"deviceId": self.state["device_id"], "deviceType": "Kodi", "ttl": "1800"})
        if not r.ok:
            raise TveError("registration code: %s %s" % (r.status_code, r.text[:120]))
        j = r.json()
        exp = j.get("expires")
        try:
            exp = int(exp) / 1000.0 if exp else time.time() + 1800
        except (TypeError, ValueError):
            exp = time.time() + 1800
        return {"code": j["code"], "expires": exp}

    def activation_url(self, code, mvpd):
        """The browser URL that goes straight to the provider's sign-in page."""
        return ADOBE + "/api/v1/authenticate?" + urllib.parse.urlencode({
            "reg_code": code, "requestor_id": REQUESTOR, "mso_id": mvpd, "domain_name": REQUESTOR_DOMAIN,
            "noflash": "true", "no_iframe": "true", "redirect_url": "https://www.adultswim.com/"})

    def delete_code(self, code):
        try:
            self._call("DELETE", "/reggie/v1/%s/regcode/%s" % (REQUESTOR, code))
        except requests.RequestException:
            pass

    def authn(self):
        """The sign-in (authn token JSON) if there is one, else None."""
        r = self._call("GET", "/api/v1/tokens/authn", params=self._dev())
        if r.ok:
            try:
                j = r.json()
            except ValueError:
                j = {}
            if j.get("mvpd"):
                self.state["mvpd"] = j["mvpd"]
            return j or {"ok": True}
        return None

    def poll(self, code):
        """True once the code's sign-in has landed."""
        r = self._call("GET", "/api/v1/checkauthn/%s" % code, params={"requestor": REQUESTOR})
        if r.ok:
            self.authn()
            return True
        return self.authn() is not None

    def signed_in(self):
        return bool(self.state.get("signed_in"))

    def mark_signed_in(self, name):
        self.state.update(signed_in=True, mvpd_name=name)

    def logout(self):
        """Sign out: tell Adobe if it can be reached, and always forget the
        sign-in here -- a failed client token (e.g. the site's script bundle
        renamed) must not leave a person unable to sign out."""
        try:
            self._call("DELETE", "/api/v1/logout", params=self._dev())
        except (requests.RequestException, TveError, KeyError, ValueError) as exc:
            self.log("remote logout failed (signed out here anyway): %s" % type(exc).__name__)
        for k in ("signed_in", "mvpd", "mvpd_name"):
            self.state.pop(k, None)

    # -- playback -------------------------------------------------------------

    def media_token(self):
        """The serialized short media token for the AdultSwim channel."""
        last = ""
        for res in [self.state.get("resource")] + list(RESOURCES):
            if not res:
                continue
            r = self._call("GET", "/api/v1/authorize", params=self._dev(resource=res))
            if r.status_code == 412 or (r.status_code == 403 and "not authenticated" in r.text.lower()):
                self.logout()
                raise NotSignedIn(r.text[:160])
            if r.status_code == 403 and "noauthz" in r.text.lower():
                raise NotAuthorized(r.text[:160])
            if not r.ok:
                last = "authorize %s: %s" % (r.status_code, r.text[:160])
                self.log(last)
                continue
            r = self._call("GET", "/api/v1/tokens/media", params=self._dev(resource=res))
            if not r.ok:
                last = "media token %s: %s" % (r.status_code, r.text[:160])
                self.log(last)
                continue
            tok = (r.json() or {}).get("serializedToken")
            if tok:
                self.state["resource"] = res
                return tok
        raise TveError(last or "no media token")

    def token_params(self):
        """Extra token_spe query parameters for a locked episode."""
        p = {"accessToken": decode_token(self.media_token()), "accessTokenType": "adobe"}
        if self.state.get("mvpd"):
            p["mvpdId"] = self.state["mvpd"]
        return p
