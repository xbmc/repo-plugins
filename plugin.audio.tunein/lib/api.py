"""TuneIn's public directory (opml.radiotime.com, the "RadioTime" API that
VLC, Home Assistant and many internet radios use) and its now-playing
service (api.tunein.com). Browsing and playing need no account.

Signing in uses TuneIn's own "link a device" flow (the one its car and TV
apps use): the add-on gets a short code, the listener enters it at
tunein.com/auto (or scans the QR link), and the add-on then receives a
token for that account. Signing in with username (or email) and password
works too. Favourites ("presets") are then read and changed
on TuneIn, so they match the TuneIn app and website.

Every directory answer is a tree of "outlines":
- type "link": a folder (its URL is another Browse/Tune call),
- type "audio": something to play (a station "s...", a podcast episode
  "t..."), with guide_id, image and a line of subtext,
- no type, with children: a section ("Local Stations", "Shows", ...).
So one lister covers genres, places, languages, local radio, podcasts and
search alike.
"""

import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import requests

OPML = "https://opml.radiotime.com/"
NOW_PLAYING = "https://api.tunein.com/profiles/%s/nowPlaying"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
FORMATS = "aac,mp3,hls,ogg,flac"
PLAYLIST_EXT = (".pls", ".m3u", ".asx", ".xspf")
GUIDE_ID = re.compile(r"^[a-z]\d+$")


PARTNER = "RadioTime"                # TuneIn's own partner id (its website)


class ApiError(Exception):
    pass


class AuthError(ApiError):
    """The sign-in is missing, expired or was removed on TuneIn."""


class TuneIn(object):

    def __init__(self, session=None, log=None, locale="", serial="", token=""):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA})
        self.log = log or (lambda msg: None)
        self.locale = locale
        self.serial = serial          # this Kodi's device id for TuneIn
        self.token = token            # access token once signed in
        self.timeout = 20

    # -- directory --------------------------------------------------------------

    def _get(self, url, params=None, account=False, method="GET", data=None):
        params = dict(params or {})
        params["render"] = "json"
        params.setdefault("formats", FORMATS)
        if self.locale:
            params.setdefault("locale", self.locale)
        headers = {}
        if account:
            params["partnerId"] = PARTNER
            if self.serial:
                params["serial"] = self.serial
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
        url = url.replace("http://opml.radiotime.com/", OPML)
        if not url.startswith(OPML):
            raise ApiError("not a TuneIn address")
        try:
            if method == "POST":
                r = self.s.post(url, params=params, headers=headers, timeout=self.timeout,
                                data=data or b"")
            else:
                r = self.s.get(url, params=params, headers=headers, timeout=self.timeout)
            j = r.json()
        except (requests.RequestException, ValueError) as exc:
            raise ApiError("TuneIn did not answer: %s" % type(exc).__name__)
        head = j.get("head") or {}
        status = str(head.get("status", "200"))
        if status != "200":
            fault = head.get("fault") or "TuneIn answered %s" % status
            if status in ("401", "403") and account:
                raise AuthError(fault)
            raise ApiError(fault)
        return head.get("title") or "", j.get("body") or []

    def browse(self, url=None):
        """(title, outlines) of a directory page; the root when url is None."""
        return self._get(url or OPML + "Browse.ashx")

    def search(self, query):
        return self._get(OPML + "Search.ashx", {"query": query})

    def schedule(self, guide_id, start, stop):
        """A station's shows between two UTC times: [{title, start, stop,
        image}]; empty for the many stations TuneIn has no schedule of."""
        _, body = self._get(OPML + "Browse.ashx", {"c": "schedule", "id": guide_id,
                                                   "start": start.strftime("%Y%m%d"), "stop": stop.strftime("%Y%m%d")})
        out = []
        for b in body:
            m = re.match(r"(\d+)-(\d+)-(\d+)T(\d+):(\d+):(\d+)$", b.get("start_utc") or "")
            if not m or not str(b.get("duration") or "").isdigit():
                continue
            at = datetime(*[int(x) for x in m.groups()], tzinfo=timezone.utc)
            image = b.get("image") or ""
            out.append({"title": b.get("text") or "", "start": at, "stop": at + timedelta(seconds=int(b["duration"])),
                        "image": "" if image.endswith("/s0q.png") else image})     # TuneIn's blank logo
        return out

    # -- account ----------------------------------------------------------------

    def begin_link(self):
        """Start linking this Kodi to a TuneIn account: {code, url, qr,
        device_code, interval, expires}. The listener enters code at url
        (tunein.com/auto) or opens qr."""
        _, body = self._get(OPML + "Account.ashx", {"c": "beginDeviceGrantSession"}, account=True)
        b = body[0] if body else {}
        if not b.get("device_code") or not b.get("user_code"):
            raise ApiError("no link code")
        qr = b.get("verification_uri_complete") or ""
        if qr.startswith("?"):
            qr = "https://tunein.com/authorize" + qr
        return {"code": b["user_code"], "device_code": b["device_code"],
                "url": (b.get("verification_uri") or "https://tunein.com/auto").split("?", 1)[0],
                "qr": qr, "interval": max(3, int(b.get("interval") or 10)),
                "expires": int(b.get("expires_in") or 600)}

    def finish_link(self, device_code):
        """The account's tokens once the listener has entered the code,
        or None while TuneIn is still waiting for them. Raises ApiError
        when the code expired or was refused."""
        try:
            _, body = self._get(OPML + "Account.ashx", {"c": "acceptDeviceGrant",
                                                        "generateAuth": "true",
                                                        "deviceCode": device_code},
                                account=True)
        except AuthError as exc:
            if "pending" in str(exc) or "slow_down" in str(exc):
                return None
            raise ApiError(str(exc))
        return self._tokens(body)

    def login(self, username, password):
        """Sign in with a TuneIn username (or email) and password: the
        account's tokens, as finish_link gives them. Raises AuthError
        for a wrong username or password."""
        _, body = self._get(OPML + "Account.ashx", {"c": "login"}, account=True, method="POST",
                            data={"username": username, "password": password,
                                  "generateAuth": "true"})
        tokens = self._tokens(body)
        tokens.setdefault("username", username)
        return tokens

    @staticmethod
    def _tokens(body):
        tokens = {}
        for b in body:
            if b.get("key") == "oauth" or b.get("access_token") or b.get("accessToken"):
                tokens.update({"access": b.get("access_token") or b.get("accessToken") or "",
                               "refresh": b.get("refresh_token") or b.get("refreshToken") or "",
                               "expires": int(b.get("expires_in") or b.get("expiresIn") or 0)})
            for k in ("username", "user_name", "userName"):
                if b.get(k):
                    tokens["username"] = b[k]
        if not tokens.get("access"):
            raise ApiError("no token")
        return tokens

    def account_name(self):
        """The name of the account this Kodi is linked to, or ''. A sign-in
        with a code does not always come with it."""
        _, body = self._get(OPML + "Account.ashx", {"c": "query"}, account=True)
        for b in body:
            for k in ("username", "user_name", "userName", "displayName", "name", "text"):
                if isinstance(b.get(k), str) and b[k].strip():
                    return b[k].strip()
            self.log("account query: fields %s" % sorted(b))
        return ""

    def sign_out(self):
        """Unlink this Kodi from the account (best effort)."""
        try:
            self._get(OPML + "Account.ashx", {"c": "drop"}, account=True, method="POST")
        except ApiError:
            pass

    def presets(self, username=""):
        """The account's favourites (stations, shows, custom URLs) as a
        directory body. Signed in: this device's account; else the public
        favourites of username."""
        params = {"c": "presets"}
        if username and not self.token:
            params["username"] = username
        _, body = self._get(OPML + "Browse.ashx", params, account=True)
        return body

    def set_favourite(self, guide_id, on):
        if not GUIDE_ID.match(guide_id or ""):
            raise ApiError("bad id")
        self._get(OPML + "favorites.ashx", {"c": "add" if on else "remove", "favoriteId": guide_id,
                                            "id": guide_id}, account=True)

    # -- playing ----------------------------------------------------------------

    def streams(self, guide_id):
        """The stream entries Tune.ashx lists for a station or episode."""
        if not GUIDE_ID.match(guide_id or ""):
            raise ApiError("bad id")
        _, body = self._get(OPML + "Tune.ashx", {"id": guide_id})
        return [b for b in body if b.get("url")]

    def stream_url(self, guide_id):
        """(url, media type) to play: a direct stream, preferring HLS, AAC
        and MP3, and reading a playlist file (.pls/.m3u) only when that is
        all there is."""
        entries = self.streams(guide_id)
        if not entries:
            raise ApiError("no stream")

        def rank(e):
            u = e["url"].split("?", 1)[0].lower()
            playlist = u.endswith(PLAYLIST_EXT) or "/pls/" in u
            kind = {"hls": 0, "aac": 1, "mp3": 2, "ogg": 3, "flac": 4}.get(e.get("media_type"), 5)
            return (playlist, kind, -int(e.get("bitrate") or 0))

        for e in sorted(entries, key=rank):
            url = e["url"]
            if url.split("?", 1)[0].lower().endswith(PLAYLIST_EXT) or "/pls/" in url.lower():
                url = self._from_playlist(url)
            elif e.get("media_type") == "hls":
                url = self._final_hls(url)
            if url:
                return url, e.get("media_type") or ""
        raise ApiError("no playable stream")

    def _final_hls(self, url):
        """The HLS playlist's own address, after redirects. Kodi's audio
        player cannot open an HLS stream behind a redirect: the BBC's
        (open.live.bbc.co.uk/mediaselector/...) failed with "error probing
        input format" on Kodi 22. '' when it does not answer a playlist."""
        try:
            r = self.s.get(url, timeout=15, stream=True)
            head = next(r.iter_content(64), b"")
            r.close()
        except (requests.RequestException, StopIteration):
            return ""
        if r.status_code != 200 or not head.lstrip().startswith(b"#EXTM3U"):
            self.log("HLS stream answered %s, not a playlist" % r.status_code)
            return ""
        return r.url

    def _from_playlist(self, url):
        """First stream address in a .pls/.m3u/.asx playlist, or ''."""
        try:
            text = self.s.get(url, timeout=15).text
        except requests.RequestException:
            return ""
        m = re.search(r"(?im)^File\d+=(\S+)", text) or re.search(r"(?im)^(https?://\S+)", text) \
            or re.search(r'(?i)href="(https?://[^"]+)"', text)
        return m.group(1) if m else ""

    def now_playing(self, guide_id):
        """What a station is playing: {station, title, artist, image, ttl}.
        title/artist are the song when the station sends one, else the
        show or slogan (artist empty)."""
        try:
            j = self.s.get(NOW_PLAYING % urllib.parse.quote(guide_id), params={"formats": FORMATS},
                           timeout=(3, 5)).json()     # Kodi's exit waits for the service
        except (requests.RequestException, ValueError):
            return {}
        head = j.get("Header") or {}
        prim = j.get("Primary") or {}
        sec = j.get("Secondary") or {}
        station = prim.get("Title") or head.get("Title") or ""
        line = sec.get("Title") or head.get("Subtitle") or prim.get("Subtitle") or ""
        artist, title = "", line
        if sec.get("Title") and " - " in line:
            artist, title = [x.strip() for x in line.split(" - ", 1)]
        return {"station": station, "title": title, "artist": artist,
                "image": sec.get("Image") or prim.get("Image") or "",
                "ttl": int(j.get("Ttl") or 60)}


def guide_id_of(outline):
    """The guide id of an outline: its guide_id, else the id= in its URL."""
    gid = outline.get("guide_id") or outline.get("now_playing_id") or ""
    if not gid:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(outline.get("URL") or "").query)
        gid = (q.get("id") or [""])[0]
    return gid if GUIDE_ID.match(gid) else ""


def flatten(body):
    """[(section title or None, outline)] in order: sections' children are
    listed under their title, plain outlines with None."""
    out = []
    for b in body:
        children = b.get("children")
        if children:
            out += [(b.get("text") or "", c) for c in children]
        elif b.get("type") in ("link", "audio"):
            out.append((None, b))
    return out
