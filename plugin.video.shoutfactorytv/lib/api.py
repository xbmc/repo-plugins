"""Shout! TV (Shout! Factory TV) client: Endeavor's DICE platform, realm dce.shout.

shoutfactorytv.com now redirects to watch.shout-tv.com, a DICE web app. Read
off that app and confirmed from GitHub's runners; see docs/recon.md. In short:

* Every call goes to https://dce-frontoffice.imggaming.com with the web app's
  public 'x-api-key' (read from the app's own scripts, not hard-coded) and
  'Realm: dce.shout'.
* The free, ad-supported tier needs a (free) account: as a guest every title
  answers accessLevel GRANTED_ON_SIGN_IN with no playback. Sign in with
  POST /api/v2/login {id: email, secret: password} -> authorisationToken
  (Bearer) + refreshToken.
* Catalogue: /api/v4/content/home (rows = "buckets"; types VOD_VIDEO,
  VOD_PLAYLIST, SERIES, SECTION_LINK, LIVE), a row's next page at
  /api/v4/content/home/bucket/<exid>?lastSeen=, a genre at
  /api/v4/content/<sectionName>, a show at /api/v4/series/<id>, a season's
  episodes at /api/v4/season/<id>?lastSeen=.
* Playback: /api/v4/vod/<id> (or /api/v4/event/<id> for a live channel)
  ?includePlaybackDetails=URL -> playerUrlCallback -> HLS (and DASH) URLs on
  Akamai, signed per session, drm null: clear HLS, no DRM module needed.
* Guide: /api/v4/epg?startDate=&endDate= (epoch ms) -> channels[] with
  programmes[], paged by lastSeen.

No Kodi imports, so tools/ can drive it from plain Python.
"""

import json
import re
import time
import urllib.parse

import requests

SITE = "https://watch.shout-tv.com/"
BASE = "https://dce-frontoffice.imggaming.com"
# The web app's current API host (same back end); My List is called here.
WEB_API = "https://web.api.onvesper.com"
REALM = "dce.shout"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
KEY_TTL = 24 * 3600
TOKEN_TTL = 50 * 60          # the token's own lifetime is not stated; refresh well before an hour
RPP = 25
HOME_QUERY = {"bpp": 10, "rpp": RPP, "displaySectionLinkBuckets": "SHOW", "displayEpgBuckets": "HIDE",
              "displayEmptyBucketShortcuts": "SHOW", "displayContentAvailableOnSignIn": "SHOW",
              "displayGeoblocked": "HIDE"}


class ApiError(Exception):
    pass


class LoginRequired(ApiError):
    pass


class BadLogin(LoginRequired):
    """Shout! TV turned the email and password down."""


class NotEntitled(ApiError):
    """The title needs a paid (ad-free) tier: accessLevel DENIED."""


class ShoutTV(object):
    """state: a dict the caller persists between runs (api key, tokens)."""

    def __init__(self, email="", password="", state=None, session=None, log=None):
        self.email, self.password = email or "", password or ""
        self.state = state if state is not None else {}
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Origin": SITE.rstrip("/"), "Referer": SITE})
        self.log = log or (lambda msg: None)

    # -- plumbing -------------------------------------------------------------

    def api_key(self, refresh=False):
        now = time.time()
        if not refresh and self.state.get("api_key") and now - self.state.get("api_key_at", 0) < KEY_TTL:
            return self.state["api_key"]
        html = self.s.get(SITE, timeout=20).text
        for src in re.findall(r'<script[^>]+src="([^"]+)"', html):
            js = self.s.get(urllib.parse.urljoin(SITE, src.replace("&#61;", "=")), timeout=30).text
            m = re.search(r'(?:apiKey|API_KEY|xApiKey)["\']?\s*[:=]\s*["\']([A-Za-z0-9._-]{16,})["\']', js)
            if m:
                self.state.update(api_key=m.group(1), api_key_at=now)
                return m.group(1)
        raise ApiError("the web app's API key was not found")

    def _headers(self, auth=True):
        h = {"x-api-key": self.api_key(), "Realm": REALM, "app": "dice", "Content-Type": "application/json",
             "Accept": "application/json"}
        if auth and self.state.get("token"):
            h["Authorization"] = "Bearer " + self.state["token"]
        return h

    def signed_in(self):
        return bool(self.state.get("token"))

    def login(self):
        if not (self.email and self.password):
            raise LoginRequired("no Shout! TV account set")
        for attempt in (0, 1):
            r = self.s.post(BASE + "/api/v2/login", headers=self._headers(auth=False), timeout=20,
                            json={"id": self.email, "secret": self.password})
            if r.status_code in (401, 403) and attempt == 0:
                self.api_key(refresh=True)
                continue
            try:
                j = r.json() if r.content else {}
            except ValueError:
                j = {}
            if not j.get("authorisationToken"):
                if r.status_code >= 500 or r.status_code == 429:
                    raise ApiError("sign-in: Shout! TV answered %s" % r.status_code)
                # 4xx: the account was turned down (wrong email or password).
                self.logout()
                raise BadLogin("sign-in refused (%s): %s" % (r.status_code, (j.get("messages") or [""])[0]))
            self.state.update(token=j["authorisationToken"], refresh=j.get("refreshToken"),
                              token_at=time.time(), account=self.email)
            return
        raise LoginRequired("sign-in refused")

    def _refresh(self):
        if self.state.get("refresh"):
            r = self.s.post(BASE + "/api/v2/token/refresh", headers=self._headers(), timeout=20,
                            json={"refreshToken": self.state["refresh"]})
            j = r.json() if r.content else {}
            if j.get("authorisationToken"):
                self.state.update(token=j["authorisationToken"], token_at=time.time())
                return
            self.log("token refresh refused (%s); signing in again" % r.status_code)
        self.login()

    def ensure_login(self):
        if self.state.get("account") and self.state.get("account") != self.email:
            self.logout()                      # account changed in the settings
        if not self.state.get("token"):
            self.login()
        elif time.time() - self.state.get("token_at", 0) > TOKEN_TTL:
            self._refresh()

    def logout(self):
        for k in ("token", "refresh", "token_at", "account", "wl_owner"):
            self.state.pop(k, None)

    def _get(self, path, params=None, url=None):
        self.ensure_login()
        for attempt in (0, 1):
            r = self.s.get(url or BASE + path, headers=self._headers(), params=params, timeout=25)
            if r.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            if r.status_code == 404:
                raise ApiError("not found: %s" % (path or "playback"))
            r.raise_for_status()
            return r.json()
        raise ApiError("not authorised")

    # -- catalogue ------------------------------------------------------------

    @staticmethod
    def _buckets(j):
        out = []
        for b in (j or {}).get("buckets") or []:
            items = b.get("contentList") or []
            if b.get("name") and b.get("exid") and (items or b.get("type") == "SECTION_LINK"):
                out.append({"name": b["name"], "exid": b["exid"], "type": b.get("type"), "items": items,
                            "more": bool((b.get("paging") or {}).get("moreDataAvailable")),
                            "last": (b.get("paging") or {}).get("lastSeen")})
        return out

    def home(self):
        return self._buckets(self._get("/api/v4/content/home", HOME_QUERY))

    def section(self, name):
        return self._buckets(self._get("/api/v4/content/%s" % urllib.parse.quote(name), HOME_QUERY))

    def bucket(self, exid, last=None, section=None):
        """One page of a row: (items, more, next lastSeen)."""
        params = {"rpp": RPP}
        if last:
            params["lastSeen"] = last
        paths = ["/api/v4/content/home/bucket/%s" % urllib.parse.quote(exid)]
        if section:
            paths.insert(0, "/api/v4/content/%s/bucket/%s" % (urllib.parse.quote(section), urllib.parse.quote(exid)))
        err = None
        for path in paths:
            try:
                j = self._get(path, params)
            except ApiError as exc:
                err = exc
                continue
            paging = j.get("paging") or {}
            return j.get("contentList") or [], bool(paging.get("moreDataAvailable")), paging.get("lastSeen")
        raise err or ApiError("row %s not found" % exid)

    def series(self, sid):
        j = self._get("/api/v4/series/%s" % sid, {"rpp": RPP})
        seasons = j.get("seasons")
        if isinstance(seasons, dict):
            seasons = seasons.get("seasons")
        return j, seasons or []

    def season(self, sid, last=None):
        params = {"rpp": RPP}
        if last:
            params["lastSeen"] = last
        j = self._get("/api/v4/season/%s" % sid, params)
        paging = j.get("paging") or {}
        return j, j.get("episodes") or [], bool(paging.get("moreDataAvailable")), paging.get("lastSeen")

    def next_episode(self, season_id, episode_id):
        """(episode item, its season id) after episode_id, or (None, None).

        The next one in the season (paging through it), else the first episode
        of the series' next season.
        """
        info, eps, more, last = self.season(season_id)
        found = False
        while True:
            for e in eps:
                if found:
                    return e, season_id
                if str(e.get("id")) == str(episode_id):
                    found = True
            if not (more and last):
                break
            _info, eps, more, last = self.season(season_id, last=last)
        if not found:
            return None, None
        series_id = (info.get("series") or {}).get("seriesId")
        if not series_id:
            return None, None
        _show, seasons = self.series(series_id)
        ids = [str(x.get("id") or x.get("seasonId")) for x in seasons]
        if str(season_id) in ids and ids.index(str(season_id)) + 1 < len(ids):
            nxt = ids[ids.index(str(season_id)) + 1]
            _i, eps, _m, _l = self.season(nxt)
            if eps:
                return eps[0], nxt
        return None, None

    def history(self, page=0):
        """The account's watch history, newest first: (items, more).

        /api/v2/customer/history/vod -> vods[] (each with watchProgress /
        watchedAt), the full list behind the Continue Watching row.
        """
        j = self._get("/api/v2/customer/history/vod", {"rpp": RPP, "p": page + 1, "page": page})
        vods = j.get("vods") or []
        for v in vods:
            v.setdefault("type", "VOD")
        paging = j.get("paging") or j.get("pagingInfo") or {}
        more = bool(paging.get("moreDataAvailable")) if paging else len(vods) >= RPP
        return vods, more

    # -- My List (watchlists) ---------------------------------------------------
    # From the web app (owner's capture plus its own code; docs/recon.md):
    #   GET    /api/v3/user/watchlist?rpp=           the account's lists
    #   POST   /api/v3/user/watchlist {name}         create one -> {id}
    #   PUT    /api/v3/user/watchlist/<id> {name}    rename
    #   DELETE /api/v3/user/watchlist/<ownerExternalId>/<id>   delete
    #   GET    /api/v4/user/watchlist/<id>?rpp=&lastSeen=   a list's titles
    #   POST   /api/v4/user/watchlist/<id>/content {"content": [{"id": "<id>", "contentType": "VOD"}]}
    #   DELETE /api/v4/user/watchlist/<id>/content/<type>/<contentId>

    def _send(self, method, path, body=None):
        self.ensure_login()
        for attempt in (0, 1):
            r = self.s.request(method, WEB_API + path, headers=self._headers(), json=body, timeout=25)
            if r.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            if r.status_code == 409 and "duplicatedContent" in r.text:
                return {}                      # already on the list: nothing to do
            if not r.ok:
                raise ApiError("%s %s: %s %s" % (method, path, r.status_code, r.text[:160]))
            return r.json() if r.content and "json" in r.headers.get("content-type", "") else {}
        raise ApiError("not authorised")

    def watchlists(self):
        """[{id, name, owner}] of the account's own lists (all pages)."""
        out, last = [], None
        for _page in range(20):
            path = "/api/v3/user/watchlist?rpp=%d" % RPP
            if last:
                path += "&lastSeen=%s" % urllib.parse.quote(str(last))
            j = self._send("GET", path)
            out += [{"id": w["watchlistExternalId"], "name": w.get("name") or "", "owner": w.get("ownerExternalId")}
                    for w in j.get("watchlists") or [] if w.get("watchlistExternalId")
                    and w.get("ownership", "OWNED") == "OWNED"]
            paging = j.get("pagingInfo") or {}
            last = paging.get("lastSeen")
            if not (paging.get("moreDataAvailable") and last):
                break
        if out:
            self.state["wl_owner"] = out[0]["owner"]
        return out

    def create_watchlist(self, name):
        j = self._send("POST", "/api/v3/user/watchlist", {"name": name})
        return {"id": j.get("id"), "name": name}

    def _settled(self, method, path, body=None, marker="Unable to find watchlist"):
        """A change to a list (or its titles) made a moment ago can answer
        404 for a second or two: retry those for a few seconds."""
        for attempt in range(5):
            try:
                return self._send(method, path, body)
            except ApiError as exc:
                if marker not in str(exc) or attempt == 4:
                    raise
                time.sleep(2)

    def rename_watchlist(self, lid, name):
        self._settled("PUT", "/api/v3/user/watchlist/%s" % lid, {"name": name})

    def delete_watchlist(self, lid):
        owner = self.state.get("wl_owner") or (self.watchlists() or [{}])[0].get("owner")
        if not owner:
            raise ApiError("list owner id unknown")
        self._settled("DELETE", "/api/v3/user/watchlist/%s/%s" % (urllib.parse.quote(owner, safe=""), lid))

    def watchlist(self, lid, last=None):
        """One page of a list: (name, items, more, next lastSeen)."""
        path = "/api/v4/user/watchlist/%s?rpp=%d" % (lid, RPP)
        if last:
            path += "&lastSeen=%s" % urllib.parse.quote(str(last))
        j = self._send("GET", path)
        items = j.get("content") or []
        paging = j.get("pagingInfo") or {}
        return j.get("name") or "", items, bool(paging.get("moreDataAvailable")), paging.get("lastSeen")

    def watchlist_add(self, lid, cid, ctype="VOD"):
        self._send("POST", "/api/v4/user/watchlist/%s/content" % lid,
                   {"content": [{"id": str(cid), "contentType": ctype}]})

    def watchlist_remove(self, lid, cid, ctype="VOD"):
        self._settled("DELETE", "/api/v4/user/watchlist/%s/content/%s/%s" % (lid, ctype, cid),
                      marker="invalidIndexForContentId")

    # -- playback -------------------------------------------------------------

    def _playback(self, path):
        j = self._get(path, {"includePlaybackDetails": "URL"})
        cb = j.get("playerUrlCallback")
        if not cb:
            raise NotEntitled("not playable on this account (%s)" % j.get("accessLevel"))
        return j, self._get(None, url=cb)

    def vod(self, vid):
        """(info, hls url, subtitles [(lang, url)], skip markers) for a film or episode."""
        info, pj = self._playback("/api/v4/vod/%s" % vid)
        hls = pj.get("hls")
        hls = hls if isinstance(hls, list) else [hls] if hls else []
        pick = next((h for h in hls if isinstance(h, dict) and h.get("url") and not h.get("drm")), None)
        if not pick:
            raise ApiError("no clear HLS stream for %s" % vid)
        tracks = [s for s in pick.get("subtitles") or [] if isinstance(s, dict) and s.get("url")]
        subs = []
        for lang in dict.fromkeys(s.get("language") or "en" for s in tracks):
            mine = [s for s in tracks if (s.get("language") or "en") == lang]
            best = next((s for s in mine if s.get("format") == "vtt"), None) or \
                next((s for s in mine if s.get("format") == "srt"), None)
            if best:
                subs.append((lang, best["url"]))
        return info, pick["url"], subs, pj.get("skipMarkers") or []

    def heartbeat(self, vid, session_id, started_ms, progress):
        """Report the watch position, as the web player does every few
        seconds (from the owner's capture):
          POST https://web.api.onvesper.com/v1/heartbeat
          [{"video": <id>, "cid": <the playback answer's sessionId>,
            "startedAt": <ms when playback began>, "action": 2, "ctx": 0,
            "progress": <seconds>}]  -> 202
        Exactly one object in the list; unknown fields are refused."""
        self._send("POST", "/v1/heartbeat", [{"video": int(vid), "cid": session_id, "startedAt": int(started_ms),
                                               "action": 2, "ctx": 0, "progress": int(progress)}])

    def live(self, event_id):
        info, pj = self._playback("/api/v4/event/%s" % event_id)
        hls = pj.get("hls")
        url = (hls.get("url") if isinstance(hls, dict) else None) or pj.get("hlsUrl")
        if not url:
            raise ApiError("no stream for channel %s" % event_id)
        return info, url

    # -- search ---------------------------------------------------------------
    #
    # The web app searches with Algolia (realm setting contentSearchEngine =
    # ALGOLIA): index "{env}-{realm}-livestreaming-events" =
    # prod-dce.shout-livestreaming-events, with the public search-only
    # app id / key from the app's own config (window.APP_CONF), read here at
    # runtime like the API key. Hits are typed VOD_VIDEO, VOD_SERIES,
    # VOD_PLAYLIST or LIVE_EVENT; they are mapped onto the catalogue's item
    # shapes so the same list code renders them.

    SEARCH_INDEX = "prod-%s-livestreaming-events" % REALM
    HIT_TYPES = {"VOD_VIDEO": "VOD", "VOD": "VOD", "VOD_SERIES": "VOD_SERIES", "SERIES": "VOD_SERIES",
                 "LIVE_EVENT": "LIVE", "LIVE": "LIVE"}

    def search_keys(self, refresh=False):
        now = time.time()
        if not refresh and self.state.get("algolia") and now - self.state.get("algolia_at", 0) < KEY_TTL:
            return self.state["algolia"]
        html = self.s.get(SITE, timeout=20).text
        for src in re.findall(r'<script[^>]+src="([^"]+)"', html):
            js = self.s.get(urllib.parse.urljoin(SITE, src.replace("&#61;", "=")), timeout=30).text
            app = re.search(r'ALGOLIA_APP_ID\s*:\s*"([A-Z0-9]+)"', js)
            key = re.search(r'ALGOLIA_APP_KEY\s*:\s*"([a-f0-9]{16,})"', js)
            if app and key:
                self.state.update(algolia=[app.group(1), key.group(1)], algolia_at=now)
                return self.state["algolia"]
        raise ApiError("the web app's search key was not found")

    @classmethod
    def _hit(cls, hit):
        kind = cls.HIT_TYPES.get(str(hit.get("type") or "").upper())
        hid = hit.get("id") or hit.get("vodId") or hit.get("seriesId") or hit.get("eventId")
        if not hid:
            m = re.search(r"(\d{3,})", str(hit.get("objectID") or ""))
            hid = m.group(1) if m else None
        if not kind or not hid:
            return None
        item = dict(hit)
        # Search hits name the title 'name' (catalogue items say 'title').
        item.update(type=kind, id=hid, title=hit.get("title") or hit.get("name") or "")
        item.setdefault("thumbnailUrl", hit.get("thumbnail") or hit.get("image") or hit.get("posterUrl") or "")
        return item

    SEARCH_KINDS = {"vod": "VOD_VIDEO", "series": "VOD_SERIES", "live": "LIVE_EVENT"}

    def search(self, query, page=0, kind=None):
        """(items, more) for a query; kind 'vod' / 'series' / 'live' filters
        the way the web app's type filter does (facetFilters type:...)."""
        for attempt in (0, 1):
            app, key = self.search_keys(refresh=bool(attempt))
            q = {"query": query, "hitsPerPage": RPP, "page": page}
            if kind in self.SEARCH_KINDS:
                q["facetFilters"] = json.dumps(["type:%s" % self.SEARCH_KINDS[kind]])
            params = urllib.parse.urlencode(q)
            r = self.s.post("https://%s-dsn.algolia.net/1/indexes/%s/query" % (app.lower(), self.SEARCH_INDEX),
                            headers={"X-Algolia-Application-Id": app, "X-Algolia-API-Key": key,
                                     "Content-Type": "application/json"},
                            json={"params": params}, timeout=20)
            if r.status_code in (401, 403) and attempt == 0:
                continue
            r.raise_for_status()
            j = r.json()
            items = [i for i in (self._hit(h) for h in j.get("hits") or []) if i]
            return items, (j.get("page", page) + 1) < (j.get("nbPages") or 0)
        raise ApiError("search refused")

    # -- live and guide ---------------------------------------------------------

    def channels(self):
        """The live line-up: [{id (event id), channel, name, logo, now}]."""
        out, seen = [], set()
        for b in self.home():
            if b["type"] != "LIVE":
                continue
            items, more, last = list(b["items"]), b["more"], b["last"]
            while more and last:
                page, more, last = self.bucket(b["exid"], last)
                items += page
            for i in items:
                if i.get("type") == "LIVE" and i.get("id") and i["id"] not in seen:
                    seen.add(i["id"])
                    info = i.get("programmingInfo") or {}
                    out.append({"id": i["id"], "channel": info.get("channelId"), "name": i.get("title") or "",
                                "logo": info.get("channelLogoUrl") or i.get("thumbnailUrl") or "",
                                "now": info.get("currentProgramme") or {},
                                "next": info.get("nextProgramme") or {}})
        return out

    def guide(self, hours=48):
        """{channelId: [programme dicts]} from now for `hours`."""
        start = int(time.time() * 1000)
        params = {"startDate": start, "endDate": start + hours * 3600 * 1000}
        out, last = {}, None
        for _page in range(20):
            if last:
                params["lastSeen"] = last
            j = self._get("/api/v4/epg", params)
            for ch in j.get("channels") or []:
                out.setdefault(ch.get("channelId"), []).extend(ch.get("programmes") or [])
            paging = j.get("pagingResponse") or {}
            if not paging.get("moreDataAvailable") or not paging.get("lastSeen"):
                break
            last = paging["lastSeen"]
        return out
