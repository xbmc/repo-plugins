"""Adult Swim web client: free episodes and the NGTV playback chain.

Read off adultswim.com and its player (asvp.js) from GitHub's runners; see
docs/recon.md. In short:

* Shows: /videos is a Next.js page; __NEXT_DATA__ props.pageProps.shows[]
  {title, url, poster}.
* Episodes: a show page's props.pageProps.__APOLLO_STATE__ holds "Video:<id>"
  entries; auth == False marks the free ones (the rest need a TV-provider
  sign-in: lib/tve.py, whose media token goes to token_spe as accessToken).
* Playback (the old api/shows/v1 stream URLs on turner.com are dead):
    video id -> NGTV media id (api/shows/v1/videos/<id>?fields=media_id)
    -> https://medium.ngtv.io/media/<mediaId>/desktop (stream variants; the
       'bulkaes' one is AES-128 HLS, which Kodi plays without DRM)
    -> https://token.ngtv.io/token/token_spe?path=<dir>/*&videoId=&appId=
       (an Akamai 'hdnts' token, 5 minutes) appended to the playlist URL.
  appId is the website player's public NGTV app id; it is read from asvp.js
  rather than hard-coded, so a rotation does not break the add-on. The
  segments and the AES-128 key need no token: Kodi only gets the playlist.
* Live: /streams lists the 24/7 marathon channels (__REDUX_STATE__.streams);
  each one's api/shows/v1 asset is a plain HLS URL on
  adultswim-vodlive.cdn.turner.com.

No Kodi imports, so tools/ can drive it from plain Python.
"""

import base64
import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests

BASE = "https://www.adultswim.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
MEDIA_URL = "https://medium.ngtv.io/media/%s/desktop"
TOKEN_URL = "https://token.ngtv.io/token/token_spe"
APPID_TTL = 24 * 3600
# Stream variants in order of preference: AES-128 or clear HLS first; the
# fairplay/widevine/primetime entries are for DRM players.
PREFERRED = ("bulkaes", "unprotected", "aes", "widevine", "primetime", "fairplay")


CATALOGUE_TTL = 6 * 3600
PAGE = 1000                 # videos asked for at a time; the whole list is some 8 pages
# Collections that are the site's own workings, not shows
NOT_SHOWS = ("", "homepage", "ads", "live-streams")


class ApiError(Exception):
    pass


class AuthRequired(ApiError):
    """token_spe wants a TV-provider media token for this episode."""


class VideoGone(ApiError):
    """Adult Swim still lists the episode, but its video is gone (404)."""


def _next_data(html):
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', html, re.S)
    if not m:
        raise ApiError("page has no __NEXT_DATA__")
    return json.loads(m.group(1))


class AdultSwim(object):
    """state: a dict persisted by the caller between runs (appId cache)."""

    def __init__(self, state=None, session=None, log=None):
        self.state = state if state is not None else {}
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Origin": BASE, "Referer": BASE + "/"})
        self.log = log or (lambda msg: None)
        self.sections = 1              # of the stream checked last (_plays)

    def _page(self, path):
        r = self.s.get(BASE + path, timeout=20)
        r.raise_for_status()
        return r.text

    # -- catalogue ----------------------------------------------------------

    def shows(self):
        pp = _next_data(self._page("/videos")).get("props", {}).get("pageProps", {})
        out = []
        for s in pp.get("shows") or []:
            if s.get("title") and s.get("url"):
                out.append({"title": s["title"], "url": s["url"], "poster": s.get("poster") or ""})
        return out

    def episodes(self, show_url, free_only=True):
        """A show's episodes, in season/episode order: the API's Video dicts."""
        path = show_url if show_url.startswith("/") else "/" + show_url
        st = (_next_data(self._page(path)).get("props", {}).get("pageProps", {})
              .get("__APOLLO_STATE__") or {})
        vids = [v for k, v in st.items() if k.startswith("Video:") and isinstance(v, dict)]
        vids = [v for v in vids if v.get("type", "EPISODE") == "EPISODE" and v.get("id")]
        if free_only:
            vids = [v for v in vids if v.get("auth", True) is False]
        seen, out = set(), []
        for v in sorted(vids, key=lambda v: (v.get("seasonNumber") or 0, v.get("episodeNumber") or 0)):
            if v["id"] not in seen:
                seen.add(v["id"])
                out.append(v)
        return out

    # -- the whole catalogue -------------------------------------------------
    #
    # GraphQL lists every video (some 7,800) in a few seconds, but cannot sort
    # by date, so the newest and the ones leaving are picked here. Only videos
    # with a media id are kept: the rest (old episode cut-ups) have no stream.

    VIDEO_FIELDS = ("id title type auth collectionTitle collectionSlug seasonNumber episodeNumber description"
                    " duration tvRating launchDate expirationDate poster thumbnail mediaID")

    def _videos_page(self, start):
        after = ""
        if start:
            after = ',after:"%s"' % base64.b64encode(b"arrayconnection:%d" % (start - 1)).decode()
        for _try in (0, 1):
            d = self._gql("{videos(first:%d%s){totalCount edges{node{%s}}}}" % (PAGE, after, self.VIDEO_FIELDS))
            if d.get("videos"):
                return d["videos"]["totalCount"] or 0, [e.get("node") or {} for e in d["videos"].get("edges") or []]
        raise ApiError("the list of videos did not load")

    def load_catalogue(self):
        """{"at", "videos": [...], "about": {show slug: description}}, for
        the caller to keep for CATALOGUE_TTL."""
        total, nodes = self._videos_page(0)
        with ThreadPoolExecutor(4) as pool:
            for _total, more in pool.map(self._videos_page, range(PAGE, total, PAGE)):
                nodes += more
        videos = []
        for n in nodes:
            vid = self._video_id(n.get("id"))
            if not vid or not n.get("mediaID") or n.get("type") not in ("EPISODE", "CLIP"):
                continue
            videos.append({"id": vid, "title": n.get("title") or "", "type": n["type"], "auth": bool(n.get("auth")),
                           "show": n.get("collectionTitle") or "", "slug": n.get("collectionSlug") or "",
                           "seasonNumber": n.get("seasonNumber") or 0, "episodeNumber": n.get("episodeNumber") or 0,
                           "description": n.get("description") or "", "duration": n.get("duration") or 0,
                           "tvRating": n.get("tvRating") or "", "launchDate": n.get("launchDate") or "",
                           "expires": n.get("expirationDate") or "", "poster": n.get("poster") or n.get("thumbnail") or ""})
        d = self._gql("{videoCollections(first:500){edges{node{slug description}}}}").get("videoCollections") or {}
        about = {(e.get("node") or {}).get("slug"): (e.get("node") or {}).get("description") or ""
                 for e in d.get("edges") or []}
        return {"at": time.time(), "videos": videos, "about": {k: v for k, v in about.items() if k and v}}

    @staticmethod
    def _utc(seconds=0):
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + seconds))

    @classmethod
    def _episodes_now(cls, cat, free_only):
        now = cls._utc()
        return [v for v in cat["videos"] if v["type"] == "EPISODE" and v["slug"] not in NOT_SHOWS
                and not (free_only and v["auth"]) and (not v["expires"] or v["expires"] > now)]

    @classmethod
    def newest(cls, cat, free_only=True, limit=100):
        """The episodes put up last, newest first."""
        return sorted(cls._episodes_now(cat, free_only), key=lambda v: v["launchDate"], reverse=True)[:limit]

    @classmethod
    def leaving(cls, cat, free_only=True, days=7):
        """The episodes that go within some days, soonest first."""
        end = cls._utc(days * 86400)
        return sorted((v for v in cls._episodes_now(cat, free_only) if v["expires"] and v["expires"] <= end),
                      key=lambda v: (v["expires"], v["show"], v["seasonNumber"], v["episodeNumber"]))

    @staticmethod
    def clips(cat, slug):
        """A show's clips, newest first."""
        return sorted((v for v in cat["videos"] if v["type"] == "CLIP" and v["slug"] == slug),
                      key=lambda v: v["launchDate"], reverse=True)

    @staticmethod
    def clip_shows(cat):
        """[(show, slug, number of clips, poster)], A-Z."""
        found = {}
        for v in cat["videos"]:
            if v["type"] == "CLIP" and v["slug"] not in NOT_SHOWS:
                found.setdefault(v["slug"], []).append(v)
        return sorted(((vs[0]["show"], slug, len(vs), vs[0]["poster"]) for slug, vs in found.items()),
                      key=lambda s: s[0].lower())

    @classmethod
    def unlisted_shows(cls, cat, listed, free_only=True):
        """Shows with episodes but no page in the site's list of shows:
        [{title, url, poster}]. url is the slug, which their episodes() takes."""
        have = {s["url"].rstrip("/").split("/")[-1] for s in listed}
        found = {}
        for v in cls._episodes_now(cat, free_only):
            if v["slug"] not in have:
                found.setdefault(v["slug"], v)
        return [{"title": v["show"], "url": slug, "poster": v["poster"]} for slug, v in found.items()]

    @classmethod
    def listed_episodes(cls, cat, slug, free_only=True):
        """An unlisted show's episodes, from the catalogue: in season and
        episode order, those without numbers by date."""
        return sorted((v for v in cls._episodes_now(cat, free_only) if v["slug"] == slug),
                      key=lambda v: (v["seasonNumber"], v["episodeNumber"], v["launchDate"]))

    # -- search and schedule ------------------------------------------------

    def _gql(self, query):
        """One GraphQL query against the site's Apollo endpoint; {} on any
        failure (search and schedule are extras, never worth an error)."""
        try:
            j = self.s.post(BASE + "/api/search", json={"query": query}, timeout=20).json()
        except (requests.RequestException, ValueError):
            return {}
        return j.get("data") or {}

    @staticmethod
    def _video_id(node_id):
        """The plain video id from a GraphQL node id (base64 of 'VIDEO:<id>')."""
        if not node_id:
            return ""
        try:
            dec = base64.b64decode(node_id + "===").decode("utf-8", "replace")
        except Exception:
            return ""
        return dec.split(":", 1)[1] if dec.startswith("VIDEO:") else ""

    def search(self, term):
        """(shows, videos) matching a term, via the site's GraphQL. shows:
        [{title, url}]; videos: playable [{id, title, show, seasonNumber,
        episodeNumber, auth, poster}]."""
        term = (term or "").strip()
        if not term:
            return [], []
        esc = json.dumps(term)           # safely quote for the inline query
        # Two queries, not one: a bad field in either must not sink the other.
        shows = []
        for e in ((self._gql('{shows(query:%s,first:20){edges{node{title url}}}' % esc + "}")
                   .get("shows") or {}).get("edges") or []):
            n = e.get("node") or {}
            url = n.get("url") or ""
            if n.get("title") and url:
                if url.startswith("http"):
                    url = urllib.parse.urlsplit(url).path
                shows.append({"title": n["title"], "url": url if url.startswith("/") else "/" + url})
        videos = []
        d = self._gql('{videos(query:%s,first:30){edges{node{id title collectionTitle seasonNumber'
                      ' episodeNumber description duration tvRating launchDate type auth poster thumbnail}}}}' % esc)
        for e in (d.get("videos") or {}).get("edges") or []:
            n = e.get("node") or {}
            vid = self._video_id(n.get("id"))
            if not vid or n.get("type") != "EPISODE":
                continue
            videos.append({"id": vid, "title": n.get("title") or "", "show": n.get("collectionTitle") or "",
                           "seasonNumber": n.get("seasonNumber") or 0, "episodeNumber": n.get("episodeNumber") or 0,
                           "description": n.get("description") or "", "duration": n.get("duration") or 0,
                           "tvRating": n.get("tvRating") or "", "launchDate": n.get("launchDate") or "",
                           "auth": n.get("auth"), "poster": n.get("poster") or n.get("thumbnail") or ""})
        return shows, videos

    def rundown(self, feed="as", window=12 * 3600, limit=40):
        """The live linear schedule for an NGTV feed (default 'as', the East
        simulcast): current and upcoming programmes within the window, soonest
        first. [{start, stop (epoch), now, show, title, episode, season, desc,
        rating, year, cast}]."""
        if not feed:
            return []
        try:
            j = self.s.get("https://time.ngtv.io/rundown",
                           params={"feed": feed, "appId": self.app_id()}, timeout=20).json()
        except (requests.RequestException, ValueError):
            return []
        now = j.get("timeUTC") or int(time.time())
        out = []
        for sh in j.get("shows") or []:
            st = sh.get("show_timestamp") or sh.get("scheduled_timestamp") or 0
            end = st + (sh.get("show_duration") or sh.get("scheduled_duration") or 0)
            if not st or end <= now or st > now + window:
                continue
            out.append({"start": st, "stop": end, "now": st <= now < end,
                        "show": sh.get("series_name") or sh.get("title") or "",
                        "title": sh.get("title") or "", "episode": sh.get("episode_number") or "",
                        "season": sh.get("season_number") or "",
                        "desc": sh.get("summary_long") or sh.get("summary") or "",
                        "rating": sh.get("tv_rating") or "", "year": sh.get("release_year") or 0,
                        "cast": [p.get("name") for p in (sh.get("participants") or []) if p.get("name")]})
        out.sort(key=lambda p: p["start"])
        return out[:limit]

    # NGTV rundown feed code per simulcast slug.
    SIMULCAST_FEED = {"live-simulcast-east": "as", "live-simulcast-west": "as-west"}

    def simulcasts(self):
        """The live TV simulcast channels (a TV-provider sign-in is needed to
        play them): [{slug, title, media_id, feed, poster, fanart}]."""
        q = '{streams(types:SIMULCAST,first:10){edges{node{slug title stream poster listPoster}}}}'
        out = []
        for e in ((self._gql(q).get("streams") or {}).get("edges") or []):
            n = e.get("node") or {}
            slug, opaque = n.get("slug"), n.get("stream")
            if not slug or not opaque:
                continue
            mid = self._simulcast_media_id(opaque)
            if mid:
                poster = n.get("poster") or n.get("listPoster") or ""
                out.append({"slug": slug, "title": n.get("title") or slug,
                            "media_id": mid, "feed": self.SIMULCAST_FEED.get(slug, ""),
                            "poster": poster, "fanart": n.get("listPoster") or poster})
        return out

    def _simulcast_media_id(self, opaque_stream_id):
        try:
            r = self.s.get(BASE + "/api/shows/v1/videos/%s" % opaque_stream_id,
                           params={"fields": "media_id"}, timeout=20)
            return (((r.json() or {}).get("data") or {}).get("video") or {}).get("media_id") or ""
        except (requests.RequestException, ValueError):
            return ""

    # -- playback -----------------------------------------------------------

    def media_id(self, video_id):
        """The NGTV media id for an Adult Swim video id: 40 hex characters for
        on-demand, the same with ``me`` in front for clips and some episodes,
        or with ``live`` in front for a live stream.

        The REST API names the field differently depending on what is asked
        for, so ask a few ways and take the first media id under a media-id
        key; then try the site's GraphQL endpoint.
        """
        pat = re.compile(r'"media_?[iI][dD]"\s*:\s*"((?:live|me)?[0-9a-f]{40})"')
        gone = 0
        for fields in ("media_id", "mediaid", "mediaID", None):
            params = {"fields": fields} if fields else None
            try:
                r = self.s.get(BASE + "/api/shows/v1/videos/%s" % video_id, params=params, timeout=20)
            except requests.RequestException as exc:
                self.log("media id lookup (%s): %s" % (fields, type(exc).__name__))
                continue
            m = pat.search(r.text)
            if m:
                return m.group(1)
            gone += r.status_code == 404 or '"errorCode":404' in r.text
        q = '{video(id:"%s"){id mediaID}}' % video_id
        for ep in ("/api/search", "/api/graphql"):
            try:
                m = pat.search(self.s.post(BASE + ep, json={"query": q}, timeout=20).text)
            except requests.RequestException:
                m = None
            if m:
                return m.group(1)
        if gone == 4:   # every lookup: no such video (removed, still listed)
            raise VideoGone("video %s is gone" % video_id)
        raise ApiError("no media id for video %s" % video_id)

    def _own_copy(self, video_id):
        """Adult Swim's own record of a video, with the files of an older copy
        of the same cut; {} when it does not answer."""
        try:
            r = self.s.get(BASE + "/api/shows/v1/videos/%s" % video_id, params={"fields": "auth,stream"}, timeout=10)
            return ((r.json() or {}).get("data") or {}).get("video") or {}
        except (requests.RequestException, ValueError, AttributeError) as exc:
            self.log("own copy: %s" % type(exc).__name__)
            return {}

    @staticmethod
    def _files(video, mime):
        return [re.sub(r"^http:", "https:", a["url"]) for a in (video.get("stream") or {}).get("assets") or []
                if a.get("mime_type") == mime and a.get("url")]

    def captions(self, video_id):
        """The address of the video's WebVTT captions, or "". The files are
        gone for some videos."""
        for url in self._files(self._own_copy(video_id), "text/vtt"):
            try:
                c = self.s.get(url, timeout=10)
                if c.ok and c.text.lstrip("\ufeff").startswith("WEBVTT") and "-->" in c.text:
                    return url
            except requests.RequestException as exc:
                self.log("captions: %s" % type(exc).__name__)
        return ""

    def _backup(self, video_id):
        """The own copy's playlist, when NGTV fails: "" when there is none
        that plays. Free videos only: a locked one's place is behind the
        TV-provider sign-in, whatever its files answer."""
        video = self._own_copy(video_id)
        if video.get("auth") is not False:
            return ""
        return next((u for u in self._files(video, "application/x-mpegURL") if self._plays(u)), "")

    def app_id(self, refresh=False):
        now = time.time()
        if not refresh and self.state.get("app_id") and now - self.state.get("app_id_at", 0) < APPID_TTL:
            return self.state["app_id"]
        html = self._page("/videos")
        srcs = [urllib.parse.urljoin(BASE, s) for s in re.findall(r'<script[^>]+src="([^"]+)"', html)]
        srcs = [s for s in srcs if "asvp" in s] or ["https://static.cdn.adultswim.com/lib/asvp@^6.4.0/asvp.js"]
        for src in srcs:
            js = self.s.get(src, timeout=30).text
            m = re.search(r'companyId:"[^"]+",appId:"([^"]+)"', js) or \
                re.search(r'appId:"(eyJ[^"]+)"', js)
            if m:
                self.state.update(app_id=m.group(1), app_id_at=now)
                return m.group(1)
        raise ApiError("player app id not found")

    def media(self, mid):
        j = self.s.get(MEDIA_URL % mid, timeout=20).json()
        if (j or {}).get("error"):
            raise ApiError("NGTV: %s" % j["error"].get("error"))
        return j

    def page_scripts(self, path="/videos"):
        """The text of a page's script bundles, the player (asvp) excepted."""
        html = self._page(path)
        for src in re.findall(r'<script[^>]+src="([^"]+)"', html):
            src = urllib.parse.urljoin(BASE, src)
            if "asvp" not in src:
                try:
                    yield self.s.get(src, timeout=30).text
                except requests.RequestException as exc:
                    self.log("script %s: %s" % (src, type(exc).__name__))

    def _token(self, path, mid, extra=None):
        for attempt in (0, 1):
            params = {"path": path, "videoId": mid, "appId": self.app_id(refresh=bool(attempt))}
            params.update(extra or {})
            r = self.s.get(TOKEN_URL, params=params, timeout=20)
            m = re.search(r"<token>([^<]+)</token>", r.text)
            if m:
                return m.group(1)
            self.log("token_spe refused (%s); refreshing app id" % r.text[:200])
            if "uthentication" in r.text:
                raise AuthRequired(re.sub(r"<[^>]+>", " ", r.text).strip()[:120])
        raise ApiError("token service refused: %s" % re.sub(r"<[^>]+>", " ", r.text).strip()[:120])

    def _signed(self, entry, mid, extra=None):
        url = entry.get("secureUrl") or entry.get("url")
        if url and entry.get("playlistProtection") == "spe":
            path = re.sub(r"[^/]+$", "*", urllib.parse.urlsplit(url).path)
            url += ("&" if "?" in url else "?") + "hdnts=" + self._token(path, mid, extra)
        return url

    def _plays(self, url):
        """Whether a master playlist's first variant lists segments.

        The variant names (bulkaes, widevine, fairplay ...) do not say which
        CDN copy works: on some titles 'bulkaes' points at tve.cdn.turner.com,
        whose master answers but whose variants are empty, while the
        'widevine'/'fairplay' entries point at warnermediacdn.com with the
        same AES-128 HLS. So check, rather than trust the label.
        """
        try:
            r = self.s.get(url, timeout=15)
            if r.status_code != 200 or not r.text.startswith("#EXTM3U"):
                return False
            var = [l for l in r.text.splitlines() if l and not l.startswith("#")]
            if not var or "#EXT-X-STREAM-INF" not in r.text:
                return "#EXTINF" in r.text
            # Fetch the variant the way Kodi will: only the headers we hand it.
            v = requests.get(urllib.parse.urljoin(r.url, var[0]), headers=self.play_headers(url), timeout=15)
            # Kodi times caption files wrongly after a seek across sections
            self.sections = v.text.count("#EXT-X-DISCONTINUITY\n") + 1
            return v.status_code == 200 and "#EXTINF" in v.text and "SAMPLE-AES" not in v.text
        except requests.RequestException as exc:
            self.log("stream check %s: %s" % (url.split("?")[0], type(exc).__name__))
            return False

    def play_headers(self, url):
        """Headers the player must send: the UA, and the CDN's hdntl cookie.

        The master playlist sets an Akamai 'hdntl' cookie and the variant
        playlists are empty without it, so it is handed to Kodi explicitly
        rather than trusting the player to keep cookies between requests.
        """
        host = urllib.parse.urlsplit(url).hostname or ""
        jar = [c for c in self.s.cookies if host.endswith((c.domain or "").lstrip("."))]
        headers = {"User-Agent": UA}
        if jar:
            headers["Cookie"] = "; ".join("%s=%s" % (c.name, c.value) for c in jar)
        return headers

    def stream(self, video_id, token_params=None):
        """(playlist url, media JSON, headers): the first variant that
        actually plays, warnermediacdn.com copies first. token_params: a
        callable giving token_spe's extra parameters for a locked episode
        (the TV-provider media token); called once, only if needed.
        When NGTV fails, a free video plays from Adult Swim's older copy."""
        try:
            return self.stream_from_media(self.media_id(video_id), token_params)
        except (AuthRequired, VideoGone):
            raise
        except (ApiError, ValueError, AttributeError, requests.RequestException) as exc:
            url = self._backup(video_id)
            if not url:
                raise
            self.log("NGTV failed (%s); playing the older copy" % type(exc).__name__)
            return url, {}, self.play_headers(url)

    def stream_from_media(self, mid, token_params=None, check=True):
        """stream(), but for a media id known up front -- the live simulcast,
        whose id (e.g. ase-nda) is not looked up from a video id.

        check=False skips the playability probe: a live simulcast is AES-128
        HLS that ISA plays directly, and its Akamai hdntl tokens 403 a plain
        requests fetch (the query gets re-encoded), so the probe would wrongly
        reject a stream that in fact plays. Hand ISA the signed master."""
        j = self.media(mid)
        variants = ((j.get("media") or {}).get("desktop") or {})
        entries = [variants[k] for k in PREFERRED if k in variants] + \
            [v for k, v in variants.items() if k not in PREFERRED]
        entries = [e for e in entries if isinstance(e, dict) and (e.get("secureUrl") or e.get("url"))]
        entries.sort(key=lambda e: 0 if "warnermediacdn.com" in (e.get("secureUrl") or e.get("url")) else 1)
        tried, extra = set(), None
        for e in entries:
            raw = e.get("secureUrl") or e.get("url")
            if raw in tried:
                continue
            tried.add(raw)
            try:
                url = self._signed(e, mid, extra)
            except AuthRequired:
                if extra is not None or token_params is None:
                    raise
                extra = token_params()
                url = self._signed(e, mid, extra)
            if not check or self._plays(url):
                return url, j, self.play_headers(url)
            self.log("stream %s does not play; trying the next" % raw.split("?")[0])
        raise ApiError("no playable stream for media %s" % mid)

    # -- live ---------------------------------------------------------------

    def live_streams(self):
        """The 24/7 channels: [{id, title, description, poster, stream}]."""
        props = _next_data(self._page("/streams")).get("props", {})
        red = props.get("__REDUX_STATE__") or props.get("pageProps", {}).get("__REDUX_STATE__") or {}
        return [s for s in red.get("streams") or [] if s.get("stream") and s.get("title")]

    def live_url(self, stream_id):
        r = self.s.get(BASE + "/api/shows/v1/videos/%s" % stream_id, params={"fields": "title,stream"}, timeout=20)
        r.raise_for_status()
        v = ((r.json() or {}).get("data") or {}).get("video") or {}
        for a in ((v.get("stream") or {}).get("assets") or []):
            if a.get("mime_type") == "application/x-mpegURL" and a.get("url"):
                return a["url"]
        raise ApiError("no stream for live channel %s" % stream_id)
