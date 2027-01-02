"""Plex free on-demand catalogue (tv.plex.provider.vod) API.

Every call here is confirmed by capture (tools/probe.py run from GitHub
Actions, US region, anonymous token):

  Provider list   GET plex.tv/media/providers  -> tv.plex.provider.vod at
                  baseURL https://vod.provider.plex.tv (read at runtime, the
                  constant below is only the fallback)
  Home rows       GET {vod}/hubs                -> ~73 Hub placeholders, each
                  key /hubs/sections/movies/<slug>
  Row contents    GET {vod}<hub key>            -> Metadata[] (paged with
                  X-Plex-Container-Start / -Size)
  Genres          GET {vod}/library/sections/movies/genre?type=1|2
                  -> Directory[] whose key is
                  /library/sections/movies/all?genre=<id>&type=1|2
                  (.../all without a genre answers 404)
  Title           GET {vod}/library/metadata/<ratingKey>
  Seasons/eps     GET {vod}/library/metadata/<ratingKey>/children
  Search          GET discover.provider.plex.tv/library/search
                  ?searchProviders=discover,plexAVOD -> SearchResults[] where
                  id == "plex" is "Free On Demand"
  Stream          Media[].Part[].key = /library/parts/<id>-hls.m3u8 and
                  -dash.mpd on the VOD host; the manifest needs X-Plex-Token
                  (401 without), segments are on vod-content.plexvideos.com
  Ads             Metadata.Ad[] = {type: vmap, url: {vod}/vmap?...}; client
                  side, nothing is stitched into the stream.
  Continue        GET {vod}/hubs/continueWatching -> Hub[].Metadata[] with
  Watching        viewOffset (filled by /timeline reports)
  Resume point    GET discover.provider.plex.tv/library/metadata/<rk>/userState
                  -> UserState[{viewOffset, viewCount, viewState}]
                  (/library/metadata on the VOD host carries no viewOffset)
  Trailers        Metadata.primaryExtraKey (/library/metadata/<rk>/extras/<id>)
                  -> Media[].Part[].key .../parts/hls.m3u8, which redirects to
                  an open HLS on vod-content.plexvideos.com
  Markers         GET /library/metadata/<rk>?includeMarkers=1 -> Marker[]
                  {type: intro|credits, startTimeOffset, endTimeOffset} (ms)
  Up next         POST {vod}/playQueues?uri=provider://tv.plex.provider.vod
                  /library/metadata/<rk>&type=video&continuous=1 -> the rest of
                  the show in order (Metadata[])
  Actions         PUT {vod}/actions/scrobble|unscrobble|removeFromContinueWatching
                  |addToWatchlist|removeFromWatchlist ?ratingKey=<rk>
  Rating          PUT {vod}/actions/rate?ratingKey=<rk>&rating=0..10 (-1 clears);
                  shows up as userState.userRating
  Dislikes        PUT {vod}/actions/addToDislikes|removeFromDislikes?ratingKey=
                  -> 200, but write-only: no list, not in userState/metadata
  Watchlist       GET discover.provider.plex.tv/library/sections/watchlist/all
                  (paged; works for the anonymous account too)
  Sort            genre listings take sort=titleSort|titleSort:desc|
                  audienceRating:desc (year/decade/contentRating filters are
                  ignored by the provider)
  Brands          GET {vod}/library/sections/channels/all -> Directory[] (Plex
                  calls them channels: AMC Networks, FilmRise, Hallmark, ...)
                  with key /library/channels/<id> (paged titles) and a PNG/JPG
                  thumb. From the user's app.plex.tv capture.
  Categories      GET {vod}/library/sections/categories/all -> Directory[] with a
                  ready key (genre, type=99 movies+shows, availabilityType=free)
                  and a PNG thumb.
  Genre icons     Directory.icon (provider-static.plex.tv/icons/categories/*.svg)
                  answers 403 to everyone, even images.plex.tv's transcoder
                  (probe round 15), so genre folders carry no icon.
  Images          images.plex.tv/photo?url=<art>&width=&height= (no token);
                  a 920 KB poster comes back at ~29 KB for 300x450
  Search          limit=100 honoured, offset ignored
  Store (TVOD)    GET {vod}/hubs/sections/store -> rows incl.
                  /hubs/sections/store/myRentalsAndPurchases (the account's
                  rentals); items carry rentalPrice, purchasePriceLabel,
                  viewableDuration (h), publicPagesURL. Same Widevine DASH as
                  free DRM titles; without an active order the manifest
                  answers 404 "User has no active order for this rental".
  Related         GET {vod}/library/metadata/<rk>/similarTitles and
                  /more-from-credits -> 30 free titles each ("You Might Also
                  Like", "More From This Cast & Crew"). /library/people/<id>
                  has no filmography, so cast browsing goes through the latter.

The VOD base is read from plex.tv/media/providers once per run (falls back to
the constant; the Advanced setting overrides both).
"""

from concurrent.futures import ThreadPoolExecutor

import requests

from . import kodiutils
from .auth import PlexAuth, base_headers

VOD_BASE = "https://vod.provider.plex.tv"
DISCOVER_BASE = "https://discover.provider.plex.tv"
VOD_ID = "tv.plex.provider.vod"
PAGE_SIZE = 50
TIMEOUT = 25

TYPE_MOVIE = 1
TYPE_SHOW = 2


class PlexApiError(Exception):
    pass


# Kinds of offer in where_to_watch, in the order they are shown
OFFERS = ("free", "subscription", "rent", "buy")


class PlexVodApi(object):

    def __init__(self):
        self.auth = PlexAuth()
        self.session = requests.Session()
        self.base = kodiutils.get_setting("base_url_override").rstrip("/") or _provider_base(self)

    # ---- transport
    def headers(self):
        h = base_headers()
        h["X-Plex-Token"] = self.auth.token()
        return h

    def _get(self, url, params=None, method="GET", retry=True):
        if not url.startswith("http"):
            url = self.base + url
        try:
            resp = self.session.request(method, url, params=params, headers=self.headers(), timeout=TIMEOUT)
        except requests.RequestException as exc:
            # Offline, DNS, timeout, TLS...: report it like any other API
            # failure so the router can end the directory cleanly.
            raise PlexApiError("%s %s -> %s" % (method, url.split("?")[0], exc.__class__.__name__))
        if resp.status_code == 401 and retry and self.auth.invalidate():
            return self._get(url, params, method, retry=False)
        if resp.status_code >= 400:
            raise PlexApiError("%s %s -> HTTP %s" % (method, url.split("?")[0], resp.status_code))
        try:
            data = resp.json()
        except ValueError:
            raise PlexApiError("non-JSON answer from %s" % url.split("?")[0])
        return data.get("MediaContainer") or {}

    @staticmethod
    def page_params(start):
        return {"X-Plex-Container-Start": int(start or 0), "X-Plex-Container-Size": PAGE_SIZE}

    # ---- browse
    def hubs(self):
        return [h for h in self._get("/hubs").get("Hub") or [] if h.get("key")]

    def brands(self):
        return self._get("/library/sections/channels/all").get("Directory") or []

    def categories(self):
        return self._get("/library/sections/categories/all").get("Directory") or []

    def owns_any(self):
        """Whether the account has any rental or purchase (one small call)."""
        try:
            c = self._get("/hubs/sections/store/myRentalsAndPurchases",
                          {"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 1})
        except PlexApiError as exc:
            kodiutils.log("my rentals check: %s" % exc)
            return False
        return _total(c) > 0 or bool(c.get("Metadata"))

    def store_hubs(self):
        return [h for h in self._get("/hubs/sections/store").get("Hub") or [] if h.get("key")]

    def hub_items(self, key, start=0):
        c = self._get(key, self.page_params(start))
        return c.get("Metadata") or [], _total(c)

    def genres(self, media_type):
        return self._get("/library/sections/movies/genre", {"type": media_type}).get("Directory") or []

    def listing(self, key, start=0, sort=None):
        params = self.page_params(start)
        if sort:
            params["sort"] = sort
        # Genre listings mix store (rental) titles in with the free ones;
        # availabilityType=free makes Plex return only free titles, so totals
        # and paging stay right (probe round 14: 4461 -> 3937, 0 priced).
        if key.startswith("/library/sections/") and "availabilityType=" not in key:
            params["availabilityType"] = "free"
        c = self._get(key, params)
        return c.get("Metadata") or [], _total(c)

    def metadata(self, rating_key, markers=False):
        params = {"includeMarkers": 1} if markers else None
        items = self._get("/library/metadata/%s" % rating_key, params).get("Metadata") or []
        if not items:
            raise PlexApiError("no metadata for %s" % rating_key)
        return items[0]

    def children(self, rating_key, start=0):
        c = self._get("/library/metadata/%s/children" % rating_key, self.page_params(start))
        return c.get("Metadata") or [], _total(c)

    def search(self, query):
        c = self._get(DISCOVER_BASE + "/library/search", {
            "query": query, "searchTypes": "movies,tv", "searchProviders": "discover,plexAVOD",
            "includeMetadata": 1, "limit": 100})
        out = []
        for section in c.get("SearchResults") or []:
            if section.get("id") != "plex":
                continue
            for result in section.get("SearchResult") or []:
                meta = result.get("Metadata")
                if meta and meta.get("ratingKey"):
                    out.append(meta)
        return out


    # ---- watch state
    def continue_watching(self):
        c = self._get("/hubs/continueWatching")
        items = list(c.get("Metadata") or [])
        for hub in c.get("Hub") or []:
            items.extend(hub.get("Metadata") or [])
        return items

    def user_state(self, rating_key):
        try:
            c = self._get(DISCOVER_BASE + "/library/metadata/%s/userState" % rating_key)
        except PlexApiError as exc:
            kodiutils.log("userState %s: %s" % (rating_key, exc))
            return {}
        return (c.get("UserState") or [{}])[0]

    def related(self, rating_key, kind="similarTitles"):
        """kind: similarTitles | more-from-credits (both free VOD titles)."""
        return self._get("/library/metadata/%s/%s" % (rating_key, kind), {"count": 50}).get("Metadata") or []

    def watchlist_keys(self):
        """ratingKeys on the account's watchlist (one call, up to 300), so any
        listing can offer Remove instead of Add: userState has no watchlist flag."""
        try:
            c = self._get(DISCOVER_BASE + "/library/sections/watchlist/all",
                          {"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 300})
        except PlexApiError as exc:
            kodiutils.log("watchlist keys: %s" % exc)
            return set()
        return set(m.get("ratingKey") for m in c.get("Metadata") or [] if m.get("ratingKey"))

    def watchlist(self, start=0):
        c = self._get(DISCOVER_BASE + "/library/sections/watchlist/all", self.page_params(start))
        return c.get("Metadata") or [], _total(c)

    def region(self):
        """Two-letter country Plex places this connection in, or ''."""
        try:
            resp = self.session.get("https://plex.tv/api/v2/geoip", headers=self.headers(), timeout=TIMEOUT)
            return (resp.json() or {}).get("code") or ""
        except Exception:
            return ""

    def user_states(self, rating_keys):
        """{ratingKey: UserState} for many titles in one call (comma-joined)."""
        out = {}
        keys = [k for k in rating_keys if k]
        for i in range(0, len(keys), 50):
            chunk = keys[i:i + 50]
            try:
                c = self._get(DISCOVER_BASE + "/library/metadata/%s/userState" % ",".join(chunk))
            except PlexApiError as exc:
                kodiutils.log("userState batch: %s" % exc)
                continue
            for st in c.get("UserState") or []:
                out[st.get("ratingKey")] = st
        return out

    def subtitle_url(self, stream_key, fmt="srt"):
        """Open CDN URL of a subtitle stream (/library/streams/<id>-<lang>);
        the provider redirects ?format=srt|vtt to vod-static.plex.tv."""
        url = stream_key if stream_key.startswith("http") else self.base + stream_key
        resp = self.session.get(url, params={"format": fmt}, headers=self.headers(), timeout=TIMEOUT,
                                stream=True)
        resp.close()
        return resp.url if resp.status_code == 200 else None

    def action(self, name, rating_key, **extra):
        params = {"ratingKey": rating_key}
        params.update(extra)
        return self._get("/actions/%s" % name, params, method="PUT")

    def rate(self, rating_key, rating):
        """rating 0..10 (Plex scale), or -1 to clear."""
        return self.action("rate", rating_key, rating=int(rating))

    # ---- Discover (titles on any service; most are not free on Plex)
    def discover_hubs(self):
        """Discover's rows. Two of them are made from the services chosen on a
        Plex account, and are empty without one."""
        personal = () if self.auth.signed_in() else ("home.preferred-services", "home.recommended-on-services")
        return [h for h in self._get(DISCOVER_BASE + "/hubs").get("Hub") or []
                if h.get("key") and h.get("hubIdentifier") not in personal]

    def discover_list(self, key, start=0):
        """(folders, titles, entries on this page, total) of a Discover key: a
        row of titles, or genres, awards and decades that lead to more rows.
        Plex puts advertising tiles (type placeholder) among the titles."""
        if not key.startswith("/"):
            raise PlexApiError("not a Discover key")
        c = self._get(DISCOVER_BASE + key, self.page_params(start))
        folders = [f for f in (c.get("Hub") or []) + (c.get("Directory") or []) if f.get("key")]
        entries = c.get("Metadata") or []
        return folders, [m for m in entries if m.get("type") in ("movie", "show", "season", "clip")], \
            len(entries), _total(c)

    def discover_metadata(self, rating_key):
        items = self._get(DISCOVER_BASE + "/library/metadata/%s" % rating_key).get("Metadata") or []
        if not items:
            raise PlexApiError("no metadata for %s" % rating_key)
        return items[0]

    def free_here(self, rating_keys):
        """Which of these titles play free on Plex. Its VOD host leaves out
        shows it does not have; a movie it has comes with its Media, also when
        it is for rent, and then with a price."""
        keys = list(dict.fromkeys(k for k in rating_keys if k))

        def ask(some):
            try:
                found = self._get("/library/metadata/%s" % ",".join(some)).get("Metadata") or []
            except PlexApiError as exc:
                kodiutils.log("free titles: %s" % exc)      # none of these: 404
                return []
            return [m.get("ratingKey") for m in found if not is_store_item(m)
                    and (m.get("leafCount") if m.get("type") == "show" else m.get("Media"))]
        # Plex answers for the first 20 and says nothing of the others
        self.auth.token()                       # once, before the threads ask for it
        with ThreadPoolExecutor(5) as pool:
            return {k for some in pool.map(ask, [keys[i:i + 20] for i in range(0, len(keys), 20)]) for k in some}

    def availabilities(self, rating_key):
        """Plex's record of each offer of a title, on any service."""
        return self._get(DISCOVER_BASE + "/library/metadata/%s/availabilities" % rating_key).get("Availability") or []

    def where_to_watch(self, rating_key, records=None):
        """[(service, "free" | "subscription" | "rent" | "buy", lowest price as
        "$4.99" or "", logo)], a service once per kind, in that order."""
        found = {}
        for a in self.availabilities(rating_key) if records is None else records:
            kind, name = a.get("offerType") or "", a.get("title") or a.get("platform")
            if not name or kind not in OFFERS:
                continue
            price, old = a.get("price"), found.get((kind, name))
            if old is None or (price and (not old[0] or price < old[0])):
                found[(kind, name)] = (price, a.get("platformColorThumb") or "", "$" if a.get("country") == "US" else "")
        return sorted(((name, kind, "%s%.2f" % (sign, float(price)) if price else "", logo)
                       for (kind, name), (price, logo, sign) in found.items()),
                      key=lambda w: (OFFERS.index(w[1]), w[0].lower()))

    def clip_url(self, key):
        """(title, address) of a Discover trailer; the address needs no token."""
        for clip in self._get(DISCOVER_BASE + key).get("Metadata") or []:
            for media in clip.get("Media") or []:
                if str(media.get("url") or "").startswith("https://"):
                    return clip.get("title") or "Trailer", media["url"]
        return None

    def discover_trailer(self, rating_key):
        """As trailer(), for a title that is not on Plex's VOD host."""
        key = self.discover_metadata(rating_key).get("primaryExtraKey")
        return self.clip_url(key) if key else None

    # ---- extras / up next
    def trailer(self, item):
        """(title, playable url) of the title's trailer, or None."""
        key = item.get("primaryExtraKey")
        extras = []
        if key:
            extras = self._get(key).get("Metadata") or []
        if not extras:
            extras = self._get("/library/metadata/%s/extras" % item["ratingKey"]).get("Metadata") or []
        extras.sort(key=lambda e: 0 if e.get("subtype") == "trailer" else 1)
        for extra in extras:
            for media in extra.get("Media") or []:
                for part in media.get("Part") or []:
                    if part.get("key"):
                        url = part["key"] if part["key"].startswith("http") else self.base + part["key"]
                        # The part answers with a redirect to an open HLS URL on
                        # the CDN; hand Kodi that, so no token rides along.
                        resp = self.session.get(url, headers=self.headers(), timeout=TIMEOUT)
                        if resp.status_code == 200:
                            return extra.get("title") or "Trailer", resp.url
        return None

    def next_item(self, rating_key):
        """The item after rating_key in a continuous play queue (next episode)."""
        uri = "provider://%s/library/metadata/%s" % (VOD_ID, rating_key)
        c = self._get("/playQueues", {"uri": uri, "type": "video", "continuous": 1}, method="POST")
        items = c.get("Metadata") or []
        for i, m in enumerate(items):
            if m.get("ratingKey") == rating_key:
                return items[i + 1] if i + 1 < len(items) else None
        return None


_PROVIDER_BASES = {}


def _provider_base(api, identifier=VOD_ID, fallback=VOD_BASE):
    """A provider's baseURL from plex.tv/media/providers (cached per run):
    tv.plex.provider.vod (on demand) or tv.plex.provider.epg (Live TV)."""
    if identifier in _PROVIDER_BASES:
        return _PROVIDER_BASES[identifier]
    _PROVIDER_BASES[identifier] = fallback
    try:
        h = base_headers()
        h["X-Plex-Token"] = api.auth.token()
        resp = api.session.get("https://plex.tv/media/providers", headers=h, timeout=TIMEOUT)
        data = resp.json() if resp.status_code == 200 else []
        providers = data if isinstance(data, list) else (data.get("MediaContainer") or {}).get("MediaProvider") or []
        for p in providers:
            if p.get("identifier") == identifier and str(p.get("baseURL", "")).startswith("https://"):
                _PROVIDER_BASES[identifier] = p["baseURL"].rstrip("/")
    except Exception as exc:
        kodiutils.log("provider list unavailable, using %s: %s" % (fallback, exc))
    return _PROVIDER_BASES[identifier]


def image(url, width, height):
    """Resized artwork through Plex's image transcoder (no token needed)."""
    if not url or not url.startswith("http") or not kodiutils.get_setting_bool("resize_art", True):
        return url
    from urllib.parse import urlencode
    return "https://images.plex.tv/photo?" + urlencode(
        {"url": url, "width": width, "height": height, "minSize": 1, "upscale": 1})


def is_store_item(m):
    """A rental/purchase title (carries prices) rather than a free one."""
    return bool(m.get("rentalPrice") or m.get("purchasePrice") or m.get("currency"))


def _total(container):
    try:
        return int(container.get("totalSize") or container.get("size") or 0)
    except (TypeError, ValueError):
        return 0
