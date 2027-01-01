"""iHeartRadio's own web API (us.api.iheart.com), as www.iheart.com uses it.

No Kodi imports, so tools/ can drive it from plain Python.

Sessions: like the website, every client has one. Without an account it is
an anonymous one iHeart creates for the device (follows work on it, and
stay with the device); signing in with an email and password swaps it for
the account's own, so My Stations and My Podcasts are the ones the iHeart
apps show.
"""

import time
import uuid

import requests

from lib.live import empty_image

BASE = "https://us.api.iheart.com"
HOST = "webapp.US"
COUNTRY = "US"
PAGE = 50
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


class ApiError(Exception):
    pass


class BadLogin(ApiError):
    """iHeart refused the email or password; the message says why."""


class IHeart(object):
    def __init__(self, state=None, email="", password="", log=None, session=None):
        # state: {device_id, profile_id, session_id, account} -- saved by the
        # caller between runs.
        self.state = state if state is not None else {}
        self.state.setdefault("device_id", str(uuid.uuid4()))
        self.email, self.password = (email or "").strip(), password or ""
        self.log = log or (lambda m: None)
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json"})

    # -- sessions --------------------------------------------------------------

    @property
    def signed_in(self):
        return bool(self.state.get("account") and self.state.get("session_id"))

    def _form(self, path, data):
        r = self.s.post(BASE + path, data=data, timeout=20)
        try:
            j = r.json()
        except ValueError:
            raise ApiError("%s: HTTP %d" % (path, r.status_code))
        err = (j.get("firstError") or {}) if isinstance(j, dict) else {}
        return j, err

    def login(self):
        """Sign in with the email and password from settings."""
        j, err = self._form("/api/v1/account/login", {
            "userName": self.email, "password": self.password, "deviceId": self.state["device_id"],
            "deviceName": "Kodi", "host": HOST})
        if err or not j.get("sessionId"):
            raise BadLogin(err.get("description") or "Sign-in failed")
        self.state.update(profile_id=j["profileId"], session_id=j["sessionId"], account=self.email.lower())
        self.log("signed in as profile %s" % j["profileId"])

    def _anonymous(self):
        did = self.state["device_id"]
        j, err = self._form("/api/v1/account/loginOrCreateOauthUser", {
            "accessTokenType": "anon", "deviceId": did, "deviceName": "Kodi", "host": HOST, "oauthUuid": did})
        if err or not j.get("sessionId"):
            raise ApiError(err.get("description") or "no anonymous session")
        self.state.update(profile_id=j["profileId"], session_id=j["sessionId"], account="")

    def ensure_session(self, fresh=False):
        """An account session when an email is set, else the device's
        anonymous one. Re-signs in when the account in settings changed."""
        want = self.email.lower()
        if fresh or not self.state.get("session_id") or (self.state.get("account") or "") != want:
            self.state.pop("session_id", None)
            if want:
                self.login()
            else:
                self._anonymous()

    def logout(self):
        for k in ("profile_id", "session_id", "account"):
            self.state.pop(k, None)

    # -- requests --------------------------------------------------------------

    def _auth(self):
        return {"X-IHR-Profile-ID": str(self.state["profile_id"]), "X-IHR-Session-ID": self.state["session_id"],
                "X-hostName": HOST}

    def _req(self, method, path, params=None, json=None, auth=False, ok=(200,)):
        """JSON of a call; None for an empty answer (204, or a 404 that
        means 'nothing yet'). auth: the session headers, made or renewed as
        needed."""
        for attempt in (0, 1):
            headers = {}
            if auth:
                self.ensure_session(fresh=attempt == 1)
                headers = self._auth()
            r = self.s.request(method, BASE + path, params=params, json=json, headers=headers, timeout=20)
            if auth and r.status_code == 401 and attempt == 0:
                self.log("%s: session expired, renewing" % path)
                continue
            break
        if r.status_code in (204,) or (r.status_code == 404 and 404 in ok):
            return None
        if r.status_code not in ok and not (200 <= r.status_code < 300):
            raise ApiError("%s: HTTP %d %s" % (path, r.status_code, r.text[:120]))
        try:
            return r.json()
        except ValueError:
            return None

    def _get(self, path, **kw):
        return self._req("GET", path, **kw)

    # -- live radio ------------------------------------------------------------

    def stations(self, market=None, genre=None, offset=0, limit=PAGE):
        """(stations, total) of live stations, by city (market id) and/or
        genre."""
        p = {"countryCode": COUNTRY, "limit": limit, "offset": offset}
        if market:
            p["marketId"] = market
        if genre:
            p["genreId"] = genre
        d = self._get("/api/v2/content/liveStations", params=p) or {}
        return list(d.get("hits") or []), int(d.get("total") or 0)

    def stations_by_id(self, ids):
        """Full station records, in the order of ids."""
        ids = [str(i) for i in ids if i]
        out = {}
        for i in range(0, len(ids), 50):
            d = self._get("/api/v2/content/liveStations", params={"id": ",".join(ids[i:i + 50]), "limit": 50}) or {}
            out.update({str(h.get("id")): h for h in d.get("hits") or []})
        return [out[i] for i in ids if i in out]

    def station(self, sid):
        got = self.stations_by_id([sid])
        if not got:
            raise ApiError("no station %s" % sid)
        return got[0]

    def markets(self, nearby=False, zip_code=None):
        """Cities with iHeart stations: [{marketId, city, stateAbbreviation,
        stationCount}]. nearby: the closest few, by this device's internet
        address (which can be far off: an ISP's or a VPN's). zip_code: the
        city of a US ZIP code."""
        p = {"countryCode": COUNTRY, "limit": 10 if nearby or zip_code else 10000}
        if zip_code:
            p["zipCode"] = zip_code
        elif nearby:
            p["useIP"] = "true"
            # iHeart's CDN keeps this answer for 17 minutes for everyone,
            # though it depends on who asks: another listener's city, or none
            # ("0 radio channels"). A new address each time is not kept.
            p["_"] = str(int(time.time() * 1000))
        d = self._get("/api/v2/content/markets", params=p) or {}
        return list(d.get("hits") or [])

    def genres(self):
        d = self._get("/api/v3/catalog/genres", params={"genreType": "liveStation"}) or {}
        return sorted(d.get("genres") or [], key=lambda g: g.get("sortOrder", 0))

    def featured(self):
        """Live stations iHeart recommends (for the session's profile)."""
        d = self._get("/api/v3/recs/live-station", params={"limit": 25}, auth=True) or {}
        ids = [str((t.get("meta") or {}).get("contentId") or "") for t in d.get("tiles") or []]
        return self.stations_by_id([i for i in ids if i])

    def now_playing(self, sid):
        """{title, artist, album, imagePath} of the song on air, or None
        (talk stations, ads, station IDs)."""
        try:
            d = self._get("/api/v3/live-meta/stream/%s/currentTrackMeta" % sid, ok=(200, 404, 410))
        except (ApiError, requests.RequestException):
            return None
        return d if d and d.get("title") else None

    def track_history(self, sid, limit=100):
        """Songs the station played, newest first, each with startTime and
        endTime (epoch seconds); the song on air is the first, ending in the
        future. ~100 songs is half a day on a music station; none on talk."""
        try:
            d = self._get("/api/v3/live-meta/stream/%s/trackHistory" % sid, params={"limit": limit},
                          ok=(200, 404, 410))
        except (ApiError, requests.RequestException):
            return []
        return [t for t in (d or {}).get("data") or [] if t.get("startTime") and t.get("endTime")]

    def track(self, track_id):
        """A song's catalogue record: {title, artistName, albumName,
        imageUrl, ...}, or {}."""
        try:
            d = self._get("/api/v3/catalog/tracks/%s" % track_id, ok=(200, 404))
        except (ApiError, requests.RequestException):
            return {}
        return ((d or {}).get("tracks") or [{}])[0]

    def artist(self, artist_id):
        """An artist's catalogue record: {artistName, image, bio, ...}, or
        {}. image is missing for artists without a photo."""
        try:
            d = self._get("/api/v3/catalog/artists/%s" % artist_id, ok=(200, 404))
        except (ApiError, requests.RequestException):
            return {}
        return ((d or {}).get("artists") or [{}])[0]

    def lyrics(self, track_id):
        """A song's lyrics (iHeart's, from Musixmatch): the lyricsBody text,
        timestamped when iHeart has timing; "" when there are none."""
        try:
            d = self._get("/api/v3/catalog/tracks/lyrics", params={"trackId": track_id, "timestamped": "true"},
                          ok=(200, 404))
        except (ApiError, requests.RequestException) as exc:
            self.log("lyrics %s: %r" % (track_id, exc))
            return ""
        return (d or {}).get("lyricsBody") or ""

    def register_listen(self, sid):
        """Tell iHeart a station was played (its history and the 'recently
        played' order of My Stations). Best effort."""
        try:
            self._req("POST", "/api/v1/liveRadio/%s/%s/registerListen" % (self.state.get("profile_id") or 0, sid),
                      auth=True, ok=(200, 204, 400, 404))
        except (ApiError, requests.RequestException) as exc:
            self.log("register listen: %r" % (exc,))

    # -- follows ---------------------------------------------------------------

    def _pages(self, path, key):
        out = []
        for offset in range(0, 500, 25):  # 25 a page at most
            d = self._get(path, params={"limit": 25, "offset": offset}, auth=True, ok=(200, 404)) or {}
            page = d.get(key) or []
            out += page
            if len(page) < 25:
                break
        return out

    def followed_station_ids(self):
        """Ids of the followed live stations (no station records)."""
        return [str(x.get("liveStationId")) for x in self._pages("/api/v3/profiles/follows/live", "data")
                if x.get("liveStationId")]

    def my_stations(self):
        """Followed live stations, most recently played first. follows/live
        is the list itself; follows/combined (which can lag behind a new
        follow) only gives the play order."""
        ids = self.followed_station_ids()
        played = {str(x.get("stationId")): x.get("lastPlayed") or 0
                  for x in self._pages("/api/v3/profiles/follows/combined", "stations") if "artistName" not in x}
        ids.sort(key=lambda i: -played.get(i, 0))
        return self.stations_by_id(ids)

    def follow_station(self, sid):
        self._req("PUT", "/api/v3/profiles/follows/live", json={"liveStationId": int(sid)}, auth=True)

    def unfollow_station(self, sid):
        self._req("DELETE", "/api/v3/profiles/follows/live/%s" % sid, auth=True)

    def my_podcasts(self):
        out, key = [], None
        for _ in range(20):
            p = {"limit": 25}
            if key:
                p["pageKey"] = key
            d = self._get("/api/v3/podcast/follows", params=p, auth=True, ok=(200, 404)) or {}
            out += d.get("data") or []
            key = (d.get("links") or {}).get("next")
            if not key:
                break
        return out

    def follow_podcast(self, pid):
        self._req("PUT", "/api/v3/podcast/follows/%s" % pid, auth=True)

    def unfollow_podcast(self, pid):
        self._req("DELETE", "/api/v3/podcast/follows/%s" % pid, auth=True)

    # -- podcasts --------------------------------------------------------------

    def podcast_categories(self):
        d = self._get("/api/v3/podcast/categories") or {}
        return list(d.get("categories") or [])

    def podcast_category(self, cid):
        d = self._get("/api/v3/podcast/categories/%s" % cid) or {}
        return list(d.get("podcasts") or [])

    def podcast(self, pid):
        return self._get("/api/v3/podcast/podcasts/%s" % pid) or {}

    def episodes(self, pid, page_key=None, oldest=False):
        """(episodes, next page key), newest first (oldest first)."""
        p = {"limit": PAGE, "sortBy": "startDate-asc" if oldest else "startDate-desc"}
        if page_key:
            p["pageKey"] = page_key
        d = self._get("/api/v3/podcast/podcasts/%s/episodes" % pid, params=p) or {}
        return list(d.get("data") or []), (d.get("links") or {}).get("next")

    def episode(self, eid):
        d = self._get("/api/v3/podcast/episodes/%s" % eid) or {}
        return d.get("episode") or {}

    # -- search ----------------------------------------------------------------

    def search(self, query):
        """(stations, podcasts) matching query."""
        d = self._get("/api/v3/search/all", params={
            "bundle": "true", "keyword": "true", "keywords": query, "maxRows": 30, "countryCode": COUNTRY,
            "startIndex": 0, "station": "true", "podcast": "true", "albums": "false", "artist": "false",
            "playlist": "false", "track": "false"}) or {}
        res = d.get("results") or {}
        stations = self.stations_by_id([s.get("id") for s in res.get("stations") or []])
        return stations, list(res.get("podcasts") or [])


def stream_url(station, prefer_hls=False):
    """The station's stream: the direct AAC one (its stream title carries
    the song in step with the audio, which lyrics need), else HLS."""
    st = station.get("streams") or {}
    order = ("secure_hls_stream", "hls_stream", "secure_shoutcast_stream", "shoutcast_stream")
    if not prefer_hls:
        order = order[2:] + order[:2]
    for k in order + ("secure_pls_stream", "pls_stream"):
        if st.get(k):
            return st[k]
    return ""


def logo(station):
    return station.get("logo") or station.get("imageUrl") or ""


def image(url, size=600):
    """iHeart's image service: a square of size px (logos are often huge);
    "" for an image that leads nowhere."""
    if empty_image(url):
        return ""
    if not url or "i.iheart.com" not in url:
        return url or ""
    sep = "&" if "?" in url else "?"
    return "%s%sops=fit(%d,%d)" % (url, sep, size, size) if "ops=" not in url else url
