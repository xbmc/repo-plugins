"""Plex account handling: anonymous token, optional PIN (plex.tv/link) sign-in.

Confirmed by capture (tools/probe.py, run from GitHub Actions):

  POST https://plex.tv/api/v2/users/anonymous   -> 201 {authToken, anonymous: true}
      An anonymous token is enough for the whole free catalogue: hubs,
      metadata, playQueues and the HLS manifests. No account needed.
  POST https://plex.tv/api/v2/pins              -> 201 {id, code (4 chars), authToken: null}
      (?strong=true gives a 25-char code for a QR/redirect flow instead.)
      https://plex.tv/link/?pin=<code> opens with the code filled in, also
      after signing in on the way: what the QR code holds.
  POST https://plex.tv/api/v2/users/signin (form: login, password,
      verificationCode) -> 201 {authToken}; refused: 401, code 1001
  GET  https://plex.tv/api/v2/pins/{id}         -> 200 {authToken: null | "<token>"}
      Same X-Plex-Client-Identifier as the create call. Codes live 15 min.

Signing in is optional: it only makes watch state / Continue Watching belong
to the user's real Plex account instead of a throwaway anonymous one.
"""

import uuid

import requests

from . import kodiutils

PLEX_TV = "https://plex.tv/api/v2"
LINK_URL = "https://plex.tv/link"
# Plex only issues anonymous accounts to client products it knows: with a
# made-up X-Plex-Product, POST /users/anonymous answers 404 (seen in the smoke
# test). These are the Plex Web values every capture succeeded with.
PRODUCT = "Plex Web"
VERSION = "4.145.1"
TIMEOUT = 20


_CLIENT_ID = None
CLIENT_FILE = "client.json"


def client_id():
    """One stable X-Plex-Client-Identifier for this install.

    plex.tv only answers GET /pins/{id} for the client id that created the
    PIN (404 otherwise), and a Kodi setting written with setSetting is not
    always readable again within the same run, so a fresh uuid was minted per
    call and every poll 404'd. Keep it in memory and in a profile file (read
    back reliably), mirroring it into the setting only for display/debug.
    """
    global _CLIENT_ID
    if _CLIENT_ID:
        return _CLIENT_ID
    cid = (kodiutils.read_json(CLIENT_FILE, {}) or {}).get("id") or kodiutils.get_setting("client_id")
    if not cid:
        cid = str(uuid.uuid4())
    kodiutils.write_json(CLIENT_FILE, {"id": cid})
    kodiutils.set_setting("client_id", cid)
    _CLIENT_ID = cid
    return cid


def base_headers():
    return {
        "Accept": "application/json",
        "X-Plex-Client-Identifier": client_id(),
        "X-Plex-Product": PRODUCT,
        "X-Plex-Version": VERSION,
        "X-Plex-Platform": "Chrome",
        "X-Plex-Platform-Version": "131.0",
        "X-Plex-Device": "Linux",
        "X-Plex-Device-Name": "Kodi",
        "X-Plex-Language": "en",
    }


ACCOUNT_FILE = "account.json"


def _account():
    """Tokens and account name live in the profile, not in settings.

    A plugin that calls setSetting while Kodi's Settings dialog is open (the
    Sign in / Sign out actions run from there) cannot read the value back,
    and the dialog writes its own stale copy over it when closed with OK,
    wiping the token. A profile file has neither problem.
    """
    data = kodiutils.read_json(ACCOUNT_FILE, None)
    if data is None:  # migrate from the settings an older build used
        data = {k: kodiutils.get_setting(k) for k in ("plex_token", "anon_token", "account_name")}
        kodiutils.write_json(ACCOUNT_FILE, data)
    return data


def _save_account(**changes):
    data = _account()
    data.update(changes)
    kodiutils.write_json(ACCOUNT_FILE, data)


def account_name():
    return _account().get("account_name") or ""


class PinExpired(Exception):
    pass


class BadLogin(Exception):
    """Plex turned the email and password down."""


class NeedsCode(Exception):
    """The account has two-factor sign-in: its code is missing or wrong."""


class PlexAuth(object):

    def signed_in(self):
        return bool(_account().get("plex_token"))

    def token(self):
        """The user's token if signed in, else a (cached) anonymous one."""
        acct = _account()
        tok = acct.get("plex_token")
        if tok:
            return tok
        tok = acct.get("anon_token")
        if tok:
            return tok
        return self.new_anonymous_token()

    def new_anonymous_token(self):
        resp = requests.post(PLEX_TV + "/users/anonymous", headers=base_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        tok = resp.json().get("authToken") or ""
        _save_account(anon_token=tok)
        return tok

    def invalidate(self):
        """Drop a token the provider rejected (401) so the next call re-mints."""
        if self.signed_in():
            # A 401 with the user's token: ask plex.tv whether the token
            # itself is dead (revoked, password changed) or only refused here.
            tok = _account().get("plex_token")
            try:
                h = base_headers()
                h["X-Plex-Token"] = tok
                status = requests.get(PLEX_TV + "/user", headers=h, timeout=TIMEOUT).status_code
            except requests.RequestException:
                return False
            if status != 401:
                return False
            kodiutils.log("Plex sign-in revoked; continuing anonymously")
            _save_account(plex_token="", account_name="")
            kodiutils.notify(kodiutils.addon().getLocalizedString(32087), time_ms=8000)
            return True
        _save_account(anon_token="")
        return True

    # ---- PIN link flow
    def create_pin(self, headers=None):
        resp = requests.post(PLEX_TV + "/pins", headers=headers or base_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def check_pin(self, pin_id, headers=None):
        """The PIN's authToken once linked, else None. Must be polled with the
        same X-Plex-Client-Identifier that created it."""
        resp = requests.get("%s/pins/%s" % (PLEX_TV, pin_id), headers=headers or base_headers(),
                            timeout=TIMEOUT)
        if resp.status_code == 404:
            raise PinExpired("PIN %s not found for this client (expired or other client id)" % pin_id)
        resp.raise_for_status()
        return resp.json().get("authToken")

    def account(self, token):
        h = base_headers()
        h["X-Plex-Token"] = token
        resp = requests.get(PLEX_TV + "/user", headers=h, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def sign_in(self, login, password, code=""):
        """With an email or username and password; code: from the account's
        authenticator app, when it has two-factor sign-in. Only the token is
        kept. Raises BadLogin, NeedsCode or requests' own errors."""
        form = {"login": login, "password": password}
        if code:
            form["verificationCode"] = code
        resp = requests.post(PLEX_TV + "/users/signin", headers=base_headers(), data=form, timeout=TIMEOUT)
        if resp.status_code in (400, 401, 403, 422):
            if "verification code" in resp.text.lower():
                raise NeedsCode("wrong" if code else "asked")
            raise BadLogin("HTTP %s" % resp.status_code)
        resp.raise_for_status()
        token = resp.json().get("authToken")
        if not token:
            raise BadLogin("no token")
        self.signed_in_with(token)

    def signed_in_with(self, token):
        """Keep the token of a finished sign-in, and whose it is."""
        _save_account(plex_token=token, account_name="")
        try:
            user = self.account(token)
            _save_account(account_name=user.get("username") or user.get("title") or "")
        except (requests.RequestException, ValueError) as exc:
            kodiutils.log_error("account lookup failed: %s" % type(exc).__name__)

    def sign_out(self):
        global _CLIENT_ID
        kodiutils.delete_file(ACCOUNT_FILE)
        kodiutils.delete_file(CLIENT_FILE)
        for key in ("plex_token", "account_name", "anon_token", "client_id"):
            kodiutils.set_setting(key, "")
        _CLIENT_ID = None
