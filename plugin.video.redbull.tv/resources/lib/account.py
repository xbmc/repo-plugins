# -*- coding: utf-8 -*-
# GNU General Public License v3.0 (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
"""Red Bull account sign-in with an emailed code, the way redbull.com does it
(from the owner's browser capture; docs/recon.md). Auth0 at login.redbull.com,
the website's own public client, authorization code + PKCE:

  1. GET  /authorize?client_id=..&response_type=code&code_challenge=..
          -> 302 .. -> /u/login/identifier?state=<state>
  2. POST /u/login/identifier {state, username: email, ...}
          -> /u/login/passwordless-email-challenge (Red Bull emails a code)
  3. POST /u/login/passwordless-email-challenge {state, code}
          -> /authorize/resume -> 302 https://www.redbull.com/accounts/callback?code=<code>
  4. POST /oauth/token {grant_type: authorization_code, code, code_verifier}
          -> access_token, refresh_token, id_token, expires_in (~10 h)

Renewed with the refresh token. No password passes through Kodi. Only the
standard library, so it runs in Kodi as is.

Red Bull can ask for a Cloudflare captcha on the email step (it always does
from cloud servers; from a home connection it did not). Kodi cannot show
one, so then it offers a code to enter on a phone. That is asked for at
login.redbull.com/oauth/device/code, as Red Bull's 8.x app does, else
at account.redbull.com/api/v1/activation/new-token, whose /poll/<uuid> gives
the tokens once it is entered.
"""

from __future__ import absolute_import, division, unicode_literals

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import ssl
import time
import uuid

try:  # Python 3
    from http.cookiejar import CookieJar
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
    from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
except ImportError:  # pragma: no cover
    raise

LOG = logging.getLogger('account')

LOGIN = 'https://login.redbull.com'
ACCOUNT = 'https://account.redbull.com'
ACTIONS = 'https://actions-service.redbull.com/actions/v3/rbtv'
HISTORY = 'https://history.redbull.com/history/v2/rbtv'
BOOKMARKS = 'https://bookmarks.redbull.com/bookmark/v3/rbtv'
CLIENT_ID = 'uEod68TAgtjHgD8CtcXobNiMa8plQvex'          # redbull.com's public client
DEVICE_CLIENT_ID = 'rNGA9cnxlJRz1VwdKLrJhXY4ljUkTis7'   # the apps' public client, for codes entered on a phone
REDIRECT_URI = 'https://www.redbull.com/accounts/callback'
APPLICATION = 'n4igw1aat'                              # the website's ext-application id
SCOPE = 'openid profile email offline_access'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')
STATE_FILE = 'account.json'


class SignInError(Exception):
    """Something the person should be told (wrong code, captcha ...)."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # pylint: disable=too-many-arguments
        return None


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def claims(jwt):
    """The payload of a JWT (unverified: it came straight from Auth0)."""
    try:
        part = jwt.split('.')[1]
        return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)).decode('utf-8'))
    except (IndexError, ValueError, AttributeError):
        return {}


def _http_json(url, timeout=20):
    from urllib.request import Request, urlopen
    request = Request(url, headers={'User-Agent': 'okhttp/4.12.0', 'Accept': 'application/json'})
    return json.loads(urlopen(request, timeout=timeout).read().decode('utf-8'))


def describe(value, depth=0):  # pylint: disable=unused-argument
    """The shape of a JSON value with secrets masked, for the log: key
    names, types and lengths; a JWT's claim names."""
    if isinstance(value, dict):
        return {k: describe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [describe(v, depth + 1) for v in value[:3]]
    if isinstance(value, str):
        parts = value.split('.')
        if len(parts) == 3 and value.startswith('eyJ'):
            try:
                claims = json.loads(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)).decode('utf-8'))
                return 'JWT(len %d, claims %s)' % (len(value), sorted(claims))
            except (ValueError, UnicodeDecodeError):
                pass
        if len(value) > 16:
            return 'str(len %d, %s...)' % (len(value), value[:3])
        return 'str(len %d)' % len(value)
    return type(value).__name__


class EmailSignIn(object):
    """One sign-in: start(email) sends the code, finish(code) returns tokens."""

    def __init__(self):
        self.jar = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.jar))
        self.manual = build_opener(HTTPCookieProcessor(self.jar), _NoRedirect)
        self.verifier = _b64url(secrets.token_bytes(32))
        self.state = None

    def _open(self, url, data=None, follow=True):
        body = urlencode(data).encode('utf-8') if data is not None else None
        request = Request(url, data=body, headers={'User-Agent': UA, 'Accept-Language': 'en',
                                                   'Accept': 'text/html,application/xhtml+xml,application/json'})
        if body is not None:
            request.add_header('Content-Type', 'application/x-www-form-urlencoded')
            request.add_header('Origin', LOGIN)
        try:
            response = (self.opener if follow else self.manual).open(request, timeout=25)
            return response.getcode(), response.geturl(), response.read().decode('utf-8', 'replace'), response.headers
        except HTTPError as exc:
            return exc.code, url, exc.read().decode('utf-8', 'replace'), exc.headers

    @staticmethod
    def _page_error(html):
        """The error a login page shows, if any (wrong code, captcha ...)."""
        if re.search(r'name="captcha"|data-captcha-sitekey|arkose|hcaptcha-container', html, re.I):
            return 'captcha'
        m = re.search(r'<span[^>]*class="[^"]*(?:ulp-input-error-message|error-message)[^"]*"[^>]*>\s*([^<]+)', html)
        return m.group(1).strip() if m else ''

    def start(self, email):
        """Steps 1-2: open the login page and give it the email address;
        Red Bull then emails a code."""
        self.open_login()
        self.send_email(email)

    def open_login(self):
        """Step 1: the login page; keeps its state."""
        challenge = _b64url(hashlib.sha256(self.verifier.encode('ascii')).digest())
        query = urlencode({'client_id': CLIENT_ID, 'scope': SCOPE, 'audience': 'default', 'redirect_uri': REDIRECT_URI,
                           'ui_locales': 'en', 'screen_hint': 'login', 'source': APPLICATION, 'ext-application': APPLICATION,
                           'response_type': 'code', 'response_mode': 'query', 'state': _b64url(secrets.token_bytes(24)),
                           'nonce': _b64url(secrets.token_bytes(24)), 'code_challenge': challenge,
                           'code_challenge_method': 'S256'})
        status, url, html, _ = self._open(LOGIN + '/authorize?' + query)
        self.state = (parse_qs(urlsplit(url).query).get('state') or [None])[0]
        if status != 200 or '/u/login/identifier' not in url or not self.state:
            raise SignInError('login page: %s %s' % (status, urlsplit(url).path))
        return html

    def send_email(self, email):
        """Step 2: the email address; Red Bull emails a code."""
        status, url, html, _ = self._open(LOGIN + '/u/login/identifier?state=' + self.state, {
            'state': self.state, 'username': email, 'js-available': 'true', 'webauthn-available': 'true',
            'is-brave': 'false', 'webauthn-platform-available': 'false', 'action': 'default'})
        self.last = (status, urlsplit(url).path, html)
        if 'passwordless-email-challenge' not in url:
            raise SignInError(self._page_error(html) or 'unexpected page %s' % urlsplit(url).path)

    def finish(self, code):
        """Steps 3-4: give the emailed code; returns the token answer."""
        status, url, html, headers = self._open(LOGIN + '/u/login/passwordless-email-challenge?state=' + self.state,
                                                {'state': self.state, 'code': code.strip(), 'action': 'default'},
                                                follow=False)
        location = headers.get('Location') or '' if headers else ''
        for _ in range(5):                    # resume -> callback?code=
            if not location or 'code=' in location and location.startswith(REDIRECT_URI):
                break
            status, url, html, headers = self._open(urljoin(LOGIN, location), follow=False)
            location = headers.get('Location') or '' if headers else ''
        if not location.startswith(REDIRECT_URI):
            raise SignInError(self._page_error(html) or 'the code was not accepted')
        auth_code = (parse_qs(urlsplit(location).query).get('code') or [None])[0]
        return token_request({'client_id': CLIENT_ID, 'code_verifier': self.verifier, 'grant_type': 'authorization_code',
                              'code': auth_code, 'redirect_uri': REDIRECT_URI})


def websocket_send(host, path, text):
    """Open a WebSocket (RFC 6455) to host over TLS, send one text message,
    close. Just enough for the progress updates, with no extra add-on."""
    raw = socket.create_connection((host, 443), timeout=5)
    conn = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    try:
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        conn.sendall(('GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                      'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nOrigin: https://www.redbull.tv\r\n'
                      'User-Agent: %s\r\n\r\n' % (path, host, key, UA)).encode('utf-8'))
        head = b''
        while b'\r\n\r\n' not in head and len(head) < 8192:
            chunk = conn.recv(1024)
            if not chunk:
                break
            head += chunk
        status = head.split(b'\r\n', 1)[0]
        if b' 101 ' not in status + b' ':
            raise SignInError('progress socket: %s' % status.decode('latin-1')[:40])

        def frame(opcode, data):
            mask = os.urandom(4)
            size = len(data)
            if size < 126:
                header = bytes([0x80 | opcode, 0x80 | size])
            elif size < 65536:
                header = bytes([0x80 | opcode, 0x80 | 126]) + size.to_bytes(2, 'big')
            else:
                header = bytes([0x80 | opcode, 0x80 | 127]) + size.to_bytes(8, 'big')
            return header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))

        conn.sendall(frame(0x1, text.encode('utf-8')))
        conn.sendall(frame(0x8, (1000).to_bytes(2, 'big')))
    finally:
        try:
            conn.close()
        except (OSError, ssl.SSLError):
            pass


def token_request(data, timeout=25):
    request = Request(LOGIN + '/oauth/token', data=json.dumps(data).encode('utf-8'),
                      headers={'User-Agent': UA, 'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        answer = json.loads(build_opener().open(request, timeout=timeout).read().decode('utf-8'))
    except HTTPError as exc:
        raise SignInError('token: %s %s' % (exc.code, exc.read().decode('utf-8', 'replace')[:120]))
    answer['expires_at'] = time.time() + int(answer.get('expires_in') or 3600)
    return answer


class Account(object):
    """The stored sign-in: tokens, renewed with the refresh token."""

    def __init__(self, profile_dir):
        self.path = os.path.join(profile_dir, STATE_FILE)
        try:
            with open(self.path) as handle:
                self.state = json.load(handle)
        except (IOError, OSError, ValueError):
            self.state = {}

    def save(self):
        if not os.path.isdir(os.path.dirname(self.path)):
            os.makedirs(os.path.dirname(self.path))
        # A new file moved into place: a failed or cut-off write must not
        # leave the sign-in file empty (that would sign the person out).
        # Its own name each time: two saves at once must not share it.
        tmp = '%s.%s' % (self.path, uuid.uuid4().hex)
        try:
            with open(tmp, 'w') as handle:
                json.dump(self.state, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def signed_in(self):
        # Tokens, not just a claimed activation: the data services need them.
        return bool(self.state.get('refresh_token') or self.state.get('id_token') or self.state.get('access_token'))

    @classmethod
    def new_code(cls):
        """A code to enter on a phone or computer: {token, url, expires (epoch
        seconds), and link (what the QR code opens) or qrcode (a picture)}.
        From login.redbull.com, as Red Bull's current apps do, else from
        account.redbull.com, as the older ones did (its page loops since 2027-01)."""
        try:
            return cls._device_code()
        except (SignInError, IOError, ValueError, KeyError) as exc:
            # Not the answer itself: it could hold a code
            LOG.info('device code: %s; the older way instead', exc if isinstance(exc, SignInError) else type(exc).__name__)
        code = _http_json(ACCOUNT + '/api/v1/activation/new-token')
        try:
            from dateutil import parser
            code['expires'] = parser.parse(code.get('expiresAt')).timestamp()
        except Exception:  # pylint: disable=broad-except
            code['expires'] = time.time() + 900
        return code

    @staticmethod
    def _device_code():
        """OAuth 2.0 device authorization (RFC 8628)."""
        request = Request(LOGIN + '/oauth/device/code', headers={'User-Agent': UA, 'Accept': 'application/json'},
                          data=urlencode({'client_id': DEVICE_CLIENT_ID, 'scope': SCOPE}).encode('utf-8'))
        try:
            answer = json.loads(build_opener().open(request, timeout=10).read().decode('utf-8'))
        except HTTPError as exc:
            raise SignInError('refused (%s)' % exc.code)
        return dict(device_code=answer['device_code'], token=answer['user_code'], url=answer['verification_uri'],
                    link=answer.get('verification_uri_complete') or answer['verification_uri'],
                    interval=int(answer.get('interval') or 5), expires=time.time() + int(answer.get('expires_in') or 900))

    @staticmethod
    def poll(code):
        """The tokens once new_code()'s code is entered, else None. SignInError
        if it was turned down or has run out."""
        if code.get('device_code'):
            try:
                return token_request({'client_id': DEVICE_CLIENT_ID, 'device_code': code['device_code'],
                                      'grant_type': 'urn:ietf:params:oauth:grant-type:device_code'}, timeout=5)
            except SignInError as exc:
                if 'slow_down' in str(exc):
                    code['interval'] += 5
                elif 'authorization_pending' not in str(exc):
                    raise
                return None
        # Claimed means the tokens are there, as in Red Bull's own app; its
        # 'claimed' field is not what the app goes by.
        answer = _http_json(ACCOUNT + '/api/v1/activation/poll/' + code['uuid'], timeout=5)
        return answer if answer.get('access_token') else None

    def store(self, answer):
        keep = self.state.get('refresh_token')
        self.state = dict(answer)
        if keep and not self.state.get('refresh_token'):
            self.state['refresh_token'] = keep
        self.save()

    def user(self):
        """id_token claims (sub, email, name ...)."""
        return claims(self.state.get('id_token'))

    def access_token(self):
        """A valid access token, renewed with the refresh token when due."""
        if self.state.get('access_token') and self.state.get('expires_at', 0) > time.time() + 120:
            return self.state['access_token']
        self._renew()
        return self.state['access_token']

    def id_token(self, timeout=25):
        """A valid id_token: what Red Bull's data services take, bare in the
        Authorization header (from the owner's capture of redbull.tv).
        Renewed with the refresh token when due."""
        token = self.state.get('id_token')
        if token and claims(token).get('exp', 0) > time.time() + 120:
            return token
        self._renew(timeout)
        return self.state['id_token']

    def _renew(self, timeout=25):
        """New tokens from the refresh token. Red Bull refusing it (revoked,
        expired, signed out elsewhere) signs out here too, so the add-on
        stops offering an account that no longer works."""
        if not self.state.get('refresh_token'):
            self.sign_out()
            raise SignInError('not signed in')
        # Only the client a login was made with can renew it: the id_token names it
        client = self.user().get('aud') or CLIENT_ID
        if isinstance(client, list):
            client = client[0]
        try:
            answer = token_request({'client_id': client, 'grant_type': 'refresh_token',
                                    'refresh_token': self.state['refresh_token']}, timeout)
        except SignInError as exc:
            if 'invalid_grant' in str(exc) or str(exc).startswith(('token: 400', 'token: 401', 'token: 403')):
                self.sign_out()
            raise
        self.store(answer)

    # -- My List, Continue watching, progress (redbull.tv's own services) -----

    def user_id(self):
        return self.user().get('sub') or ''

    def country(self):
        profile = self.user().get('profile')
        country = profile.get('country_of_residence') if isinstance(profile, dict) else None
        return (country or 'us').lower()

    def _api(self, method, url):
        """JSON (or None for an empty answer) from a Red Bull data service."""
        request = Request(url, method=method, headers={'User-Agent': UA, 'Accept': 'application/json',
                                                       'Authorization': self.id_token(),
                                                       'Origin': 'https://www.redbull.tv'})
        try:
            body = build_opener().open(request, timeout=20).read().decode('utf-8')
        except HTTPError as exc:
            if exc.code == 208:            # 'Already Reported': already in / not in the list
                return None
            raise SignInError('%s %s: %s' % (method, url.split('/users/')[0], exc.code))
        return json.loads(body) if body.strip().startswith(('{', '[')) else None

    def _users(self, base, localized=False):
        from urllib.parse import quote
        where = '/en_US/%s' % self.country() if localized else ''
        return '%s%s/users/%s' % (base, where, quote(self.user_id(), safe=''))

    def my_list(self):
        """redbull.tv's My List rail: {label, cards: [...]}."""
        return self._api('GET', self._users(ACTIONS, True) + '/favorites/v5.3/rail?age_band=') or {}

    def my_list_ids(self):
        return set((self._api('GET', self._users(ACTIONS) + '/favorites') or {}).get('favorites') or [])

    def add_to_list(self, uid):
        self._api('POST', self._users(ACTIONS) + '/favorites/' + uid)

    def remove_from_list(self, uid):
        self._api('DELETE', self._users(ACTIONS) + '/favorites/' + uid)

    def continue_watching(self):
        """redbull.tv's Continue watching rail: {label, cards: [...]}."""
        return self._api('GET', self._users(HISTORY, True) + '/continueWatching/v5.3/rail?age_band=') or {}

    def bookmarks(self):
        """{id: {playhead (ms), percentage, updatedAt}}: how far each video was watched."""
        return (self._api('GET', self._users(BOOKMARKS)) or {}).get('bookmarks') or {}

    def bookmark(self, uid):
        """How far one video was watched: {playhead (ms), isComplete ...} or {}."""
        return (self._api('GET', self._users(BOOKMARKS) + '/' + uid) or {}).get(uid) or {}

    def save_progress(self, uid, position, duration):
        """Tell redbull.tv how far a video was watched (seconds), as its
        player does: a JSON message on wss://bookmarks.redbull.com/ws/bookmark/save
        (docs/recon.md). One short connection per update."""
        from urllib.parse import urlencode as _enc
        # Short: this runs while a video plays, and Kodi's exit waits for it
        token = self.id_token(timeout=5)
        payload = json.dumps({'productId': uid, 'userId': self.user_id(), 'playhead': int(position * 1000),
                              'duration': int(duration * 1000), 'version': 'v1.0'})
        query = _enc({'namespace': 'rbtv', 'uid': self.user_id(), 'token': token})
        websocket_send('bookmarks.redbull.com', '/ws/bookmark/save?' + query, payload)

    def sign_out(self):
        self.state = {}
        try:
            os.remove(self.path)
        except OSError:
            pass
