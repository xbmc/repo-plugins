"""Apple Music web endpoints.

Verified by the recon workflow (.github/workflows/applemusic-recon.yml):
  * the Apple TV web developer token, read from tv.apple.com's page, is
    accepted by amp-api.music.apple.com (its claims allow any apple.com
    origin); music.apple.com's own token was not found in its page or bundle
  * the catalogue endpoints used below answer with that token alone
  * webPlayback without a user token fails with failureType 2002

From gamdl's source (glomatico/gamdl, 3.x, gamdl/api/apple_music.py):
  * webPlayback / acquireWebPlaybackLicense on play.itunes.apple.com
  * the request bodies, and the media-user-token sent as a cookie
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from . import kodiutils

AMP = "https://amp-api.music.apple.com"
ORIGIN = "https://music.apple.com"
PLAY = "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
TOKEN_FILE = "token.json"
# gamdl's pattern for the token in music.apple.com's index bundle.
MUSIC_TOKEN_RE = re.compile(r'"(eyJ[A-Za-z0-9\-_]+\.eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+)"')
TV_TOKEN_RE = re.compile(r'"developerToken"\s*:\s*"([A-Za-z0-9_.\-]{20,})"')


class AppleMusicError(Exception):
    pass


# Concerts: the web player's cities (music.apple.com's index bundle, the
# concerts hub's location list), by storefront. Each is a geohash the hub
# takes as geoHashLocation. A storefront not listed gets the global list.
CONCERT_CITIES = {
    "us": [("dr5r", "New York"), ("9q5c", "Los Angeles"), ("dp3w", "Chicago"), ("dn6m", "Nashville"),
           ("djgz", "Atlanta"), ("9v6k", "Austin"), ("dhwf", "Miami"), ("9q8y", "San Francisco"),
           ("c23n", "Seattle"), ("9xj6", "Denver")],
    "gb": [("gcpv", "London"), ("gcw2", "Manchester"), ("gcqd", "Birmingham"), ("gcuv", "Glasgow"),
           ("gcwf", "Leeds"), ("gcnh", "Bristol"), ("gcmz", "Liverpool"), ("gcvw", "Edinburgh")],
    "ca": [("dpz8", "Toronto"), ("c2b2", "Vancouver"), ("f25d", "Montreal"), ("c3nf", "Calgary"),
           ("f244", "Ottawa"), ("c3x2", "Edmonton")],
    "au": [("r3gx", "Sydney"), ("r1r0", "Melbourne"), ("r7hg", "Brisbane"), ("qd66", "Perth"),
           ("r1f9", "Adelaide")],
    "de": [("u33d", "Berlin"), ("u281", "Munich"), ("u1x0", "Hamburg"), ("u1hc", "Cologne"),
           ("u0yj", "Frankfurt"), ("u0wt", "Stuttgart")],
    "fr": [("u09t", "Paris"), ("u05k", "Lyon"), ("spey", "Marseille"), ("spc0", "Toulouse"),
           ("ezzx", "Bordeaux"), ("u140", "Lille")],
    "jp": [("xn76", "Tokyo"), ("xn0m", "Osaka"), ("xn32", "Nagoya"), ("wvux", "Fukuoka"),
           ("xpss", "Sapporo")],
}
CONCERT_CITIES_GLOBAL = [("dr5r", "New York"), ("9q5c", "Los Angeles"), ("gcpv", "London"), ("xn76", "Tokyo"),
                         ("u09t", "Paris"), ("r3gx", "Sydney"), ("u33d", "Berlin"), ("dpz8", "Toronto"),
                         ("wydm", "Seoul"), ("dn6m", "Nashville")]
# The hub's sections, in the web player's order; Apple answers with those it
# has for the place (favorite-artists-concerts needs the user token).
CONCERT_SECTIONS = ("concerts-this-week", "concerts-next-week", "popular-concerts",
                    "favorite-artists-concerts", "all-upcoming-concerts", "more-upcoming-concerts")


APPLETV_SESSION = "special://profile/addon_data/plugin.video.appletv/session.json"
_logged_source = []


def _appletv_token():
    """The media-user-token the Apple TV addon's Apple ID sign-in saved
    (its auth.authorize_media stores it in session.json, tokens.media_user_token).
    It is minted for the tv flow; whether Apple Music accepts it is what the
    test build finds out."""
    try:
        import xbmcvfs
        path = xbmcvfs.translatePath(APPLETV_SESSION)
        with open(path, "r", encoding="utf-8") as handle:
            return ((json.load(handle).get("tokens") or {}).get("media_user_token") or "").strip()
    except Exception:
        return ""


def _own_signin_token():
    """The token this addon's own Apple ID sign-in minted (lib/auth.py,
    ported from plugin.video.appletv, saves it in session.json)."""
    return (((kodiutils.read_json("session.json", {}) or {}).get("tokens") or {})
            .get("media_user_token") or "").strip()


def media_user_token():
    own = kodiutils.get_setting("media_user_token", "").strip()
    if own:
        tok, source = own, "this addon's setting"
    elif _own_signin_token():
        tok, source = _own_signin_token(), "this addon's Apple ID sign-in"
    else:
        tok, source = _appletv_token(), "the Apple TV addon's sign-in"
    if tok and not _logged_source:
        _logged_source.append(source)
        kodiutils.log("media-user-token from %s" % source)
    return tok


class Api:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self._sf = None

    # -- tokens ----------------------------------------------------------

    def _scrape_token(self):
        try:
            page = self.s.get(ORIGIN, timeout=20).text
            for path in re.findall(r'/(assets/index[~-][^/"]+\.js)', page):
                m = MUSIC_TOKEN_RE.search(self.s.get(ORIGIN + "/" + path, timeout=30).text)
                if m:
                    kodiutils.log("Developer token: music.apple.com bundle")
                    return m.group(1), True
        except Exception as exc:
            kodiutils.log("music.apple.com token scrape failed: %s" % exc)
        page = self.s.get("https://tv.apple.com", headers={"Accept": "text/html"}, timeout=20).text
        m = TV_TOKEN_RE.search(page)
        if m:
            kodiutils.log("Developer token: tv.apple.com page")
            return m.group(1), False
        raise AppleMusicError("No developer token found")

    def token(self, refresh=False):
        cached = kodiutils.read_json(TOKEN_FILE, {}) or {}
        if not refresh and cached.get("token") and cached.get("until", 0) > time.time():
            return cached["token"]
        tok, music = self._scrape_token()
        # Re-read daily; the token itself lasts months. tv.apple.com's token
        # (used when music.apple.com couldn't be read) doesn't serve lyrics,
        # so music.apple.com is tried again within the hour.
        kodiutils.write_json(TOKEN_FILE, {"token": tok, "until": time.time() + (86400 if music else 3600)})
        return tok

    def tv_token(self):
        """tv.apple.com's developer token: the one auth.tv.apple.com accepts
        when minting a media-user-token after sign-in (and, per the recon,
        accepted by the Music API too)."""
        page = self.s.get("https://tv.apple.com", headers={"Accept": "text/html"}, timeout=20).text
        m = TV_TOKEN_RE.search(page)
        if not m:
            raise AppleMusicError("No tv.apple.com developer token found")
        return m.group(1)

    def enhanced_variant(self, catalog_id, want):
        """The lossless (alac) or Dolby Atmos (ec-3) variant of a song's
        public enhancedHls master: (media playlist url, codec) or None.
        Each format has its own Widevine key (AAC c22, ALAC c23, Atmos c24
        in the recon); whether Apple licenses it to Widevine is what this
        experimental path finds out."""
        attrs = self.get(self.cat("/songs/%s" % catalog_id), {"extend": "extendedAssetUrls"})["data"][0]["attributes"]
        master = (attrs.get("extendedAssetUrls") or {}).get("enhancedHls")
        if not master:
            return None
        lines = self.s.get(master, timeout=30).text.splitlines()
        best = None
        for i, line in enumerate(lines):
            if not line.startswith("#EXT-X-STREAM-INF") or i + 1 >= len(lines):
                continue
            codecs = re.search(r'CODECS="([^"]+)"', line)
            codec = codecs.group(1) if codecs else ""
            if not codec.startswith(want):
                continue
            bw = int((re.search(r"[:,]BANDWIDTH=(\d+)", line) or re.search("(0)", "0")).group(1))
            if best is None or bw > best[0]:
                best = (bw, requests.compat.urljoin(master, lines[i + 1].strip()), codec)
        if not best:
            return None
        # Some Atmos playlists carry only FairPlay keys (skd://); with no
        # Widevine key the stream cannot be decrypted here (seen in a test:
        # "Song keys: []", instant EOF), so fall back to AAC.
        variant = self.s.get(best[1], timeout=30).text
        if "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" not in variant:
            kodiutils.log("%s variant has no Widevine key; using AAC" % want)
            return None
        return best[1], best[2]

    def headers(self, user=False, json_body=False):
        h = {"Authorization": "Bearer " + self.token(), "Origin": ORIGIN,
             "Referer": ORIGIN + "/"}
        mut = media_user_token()
        if user and mut:
            h["Cookie"] = "media-user-token=" + mut
            h["media-user-token"] = mut
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    # -- AMP API ---------------------------------------------------------

    def refresh_user_token(self):
        """Re-mint the media-user-token from this addon's own Apple ID session
        (its saved cookies) when Apple rejects the current one. A token from
        the Apple TV addon is left to that addon. Returns True if renewed."""
        if not _own_signin_token():
            return False
        try:
            from .auth import AppleAuth
            auth = AppleAuth()
            auth.tokens.pop("media_user_token", None)
            tok = auth.authorize_media(self.tv_token())
            kodiutils.log("media-user-token renewed: %s" % bool(tok))
            return bool(tok)
        except Exception as exc:
            kodiutils.log_error("Token renewal failed: %s" % exc)
            return False

    def get(self, path, params=None, user=False):
        # Catalogue requests ask for each item's "library" relationship (the
        # recon found catalogue songs have one: /songs/{id}/library answers
        # "No related resources" without a user token, where an unknown
        # relationship is "Invalid Path Value"), so an item already in the
        # library can offer "Remove from library". Needs the user token.
        forced = False
        if path.startswith("/v1/catalog") and media_user_token():
            params = dict(params or {})
            if "relate=" not in path:
                params.setdefault("relate", "library")
            forced = not user
            user = True
        url = path if path.startswith("http") else AMP + path
        resp = self.s.get(url, params=params, headers=self.headers(user), timeout=30)
        if resp.status_code == 401:
            self.token(refresh=True)
            resp = self.s.get(url, params=params, headers=self.headers(user), timeout=30)
        if resp.status_code in (401, 403) and user and self.refresh_user_token():
            resp = self.s.get(url, params=params, headers=self.headers(user), timeout=30)
        if resp.status_code in (401, 403) and forced:
            # The user token is dead and couldn't be renewed: the catalogue
            # still answers without it.
            kodiutils.log("Catalogue request refused with the user token; retrying without")
            user = False
            params = {k: v for k, v in params.items() if k != "relate"}
            resp = self.s.get(url, params=params, headers=self.headers(user), timeout=30)
        if resp.status_code == 400 and params and params.get("relate") == "library":
            kodiutils.log("relate=library refused for %s; retrying without" % path.split("?")[0])
            params = {k: v for k, v in params.items() if k != "relate"}
            resp = self.s.get(url, params=params, headers=self.headers(user), timeout=30)
        if resp.status_code != 200:
            kodiutils.log_error("GET %s -> HTTP %s %s" % (path.split("?")[0], resp.status_code, resp.text[:600]))
            try:
                detail = (resp.json().get("errors") or [{}])[0].get("detail") or ""
            except ValueError:
                detail = ""
            raise AppleMusicError(("HTTP %s: %s" % (resp.status_code, detail)) if detail else
                                  "HTTP %s" % resp.status_code)
        return resp.json()

    def get_all(self, path, params=None, user=False, pages=5):
        """data[] across up to `pages` pages, following Apple's `next`.

        A later page that fails (Apple answered HTTP 500 deep into a large
        library in a test) is retried once; if it fails again the pages
        already fetched are returned rather than losing the whole list."""
        out = []
        try:
            data = self.get(path, params, user)
        except AppleMusicError as exc:
            kodiutils.log("Page 1 of %s failed (%s); retrying once" % (path.split("?")[0], exc))
            time.sleep(1)
            data = self.get(path, params, user)
        out.extend(data.get("data", []))
        page = 1
        while data.get("next") and page < pages:
            page += 1
            nxt = data["next"]
            try:
                data = self.get(nxt, None, user)
            except AppleMusicError as exc:
                kodiutils.log("Page %d of %s failed (%s); retrying once" % (page, path.split("?")[0], exc))
                time.sleep(1)
                try:
                    data = self.get(nxt, None, user)
                except AppleMusicError as exc2:
                    kodiutils.log_error("Page %d of %s failed again (%s); keeping the %d item(s) fetched"
                                        % (page, path.split("?")[0], exc2, len(out)))
                    break
            out.extend(data.get("data", []))
        if page > 1:
            kodiutils.log("%s: %d item(s) over %d page(s)" % (path.split("?")[0], len(out), page))
        return out

    def _get_retry(self, url, params, user):
        try:
            return self.get(url, params, user)
        except AppleMusicError as exc:
            if "HTTP 4" in str(exc):
                raise          # a refused request fails the same way again
            kodiutils.log("%s failed (%s); retrying once" % (url.split("?")[0], exc))
            time.sleep(1)
            return self.get(url, params, user)

    def get_all_parallel(self, path, params=None, user=False, pages=100, workers=16):
        """get_all, with the later pages fetched `workers` at a time (16: a
        1539-song library's 14 later pages in one batch; many more at once
        risks Apple throttling).

        Apple's next links differ only in offset=, but the first page and
        the rest are different sizes: asked for 100, the first page has 100
        and its next link says offset=100, while the next link drops the
        limit, so later pages have 25 (1539 songs took 59 pages, ~0.45 s
        each, one after another: 26 s in a test). Stepping by the first
        jump skipped 75 songs a page (475 of 1539 in a test). So page 2 is
        fetched first, with the limit put back, and the step is taken from
        it. Order is kept; a page that fails twice ends the list there,
        keeping what came before."""
        started = time.time()
        first = self._get_retry(path, params, user)
        out = list(first.get("data", []))
        nxt = first.get("next") or ""
        m = re.search(r"([?&]offset=)(\d+)", nxt)
        if not m or not out:
            return out if not nxt else out + self._follow(first, path, user, pages)
        # Next links keep only some of the request's parameters: the limit
        # is dropped (see above), and so is include= (library artists asked
        # with include=catalog had their catalogue artwork on page 1 only:
        # 100 of 352). Every parameter missing from the link is put back.
        from urllib.parse import quote, unquote
        have = unquote(nxt)
        for k, v in (params or {}).items():
            if "%s=" % k not in have:
                nxt += "&%s=%s" % (quote(str(k), safe=""), quote(str(v), safe=","))
        m = re.search(r"([?&]offset=)(\d+)", nxt)
        # The link is used as a %-format template for the offset; any "%"
        # already in it (URL escapes such as fields%5Bartists%5D) is doubled.
        template = nxt[:m.start(2)].replace("%", "%%") + "%d" + nxt[m.end(2):].replace("%", "%%")
        second_at = int(m.group(2))
        second = self._page(template % second_at, user)
        page = 2
        if second is None:
            kodiutils.log_error("%s: page 2 failed twice; keeping the %d item(s) fetched" % (path.split("?")[0], len(out)))
            return out
        out.extend(second.get("data", []))
        m2 = re.search(r"[?&]offset=(\d+)", second.get("next") or "")
        step = int(m2.group(1)) - second_at if m2 else 0
        total = (first.get("meta") or {}).get("total")
        done = not m2 or step <= 0 or not second.get("data")
        start = second_at + step
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while not done and page < pages:
                offsets = [start + i * step for i in range(workers)
                           if page + i < pages and (total is None or start + i * step < total)]
                if not offsets:
                    break
                results = list(pool.map(lambda o: self._page(template % o, user), offsets))
                for data in results:
                    page += 1
                    if data is None:
                        kodiutils.log_error("%s: a page failed twice; keeping the %d item(s) fetched"
                                            % (path.split("?")[0], len(out)))
                        done = True
                        break
                    out.extend(data.get("data", []))
                    if not data.get("next") or not data.get("data"):
                        done = True
                        break
                start += len(offsets) * step
        kodiutils.log("%s: %d item(s) over %d page(s) of %s in %.1f s" % (
            path.split("?")[0], len(out), page, step or "?", time.time() - started))
        return out

    def _page(self, url, user):
        try:
            return self._get_retry(url, None, user)
        except AppleMusicError:
            return None

    def _follow(self, first, path, user, pages):
        """The rest of a list whose next links aren't plain offsets."""
        out, data, page = [], first, 1
        while data.get("next") and page < pages:
            page += 1
            data = self._page(data["next"], user)
            if data is None:
                break
            out.extend(data.get("data", []))
        return out

    def library_cached(self, kind):
        """The library list, fresh each time: in parallel it loads in a few
        seconds (1539 songs in 4.0 s in a test), so the short cache builds
        51-52 kept is gone. Their files are removed."""
        for old in ("library_%s.json", "library2_%s.json"):
            kodiutils.delete_file(old % re.sub(r"[^a-z-]", "", kind))
        # 100 a page is Apple's maximum for the library: limit=300 was
        # refused in a test ("Value must be an integer less than or equal
        # to 100"), where the catalogue silently caps at 100 instead.
        return self.get_all_parallel("/v1/me/library/%s" % kind, {"limit": 100}, user=True, pages=200)

    @staticmethod
    def clear_library_cache():
        """Nothing is cached any more; kept so the edit calls stay simple."""

    def storefront(self):
        if self._sf:
            return self._sf
        sf = kodiutils.get_setting("storefront", "auto").strip().lower() or "auto"
        if sf == "auto":
            sf = "us"
            if media_user_token():
                try:
                    sf = self.get("/v1/me/storefront", user=True)["data"][0]["id"]
                except Exception as exc:
                    kodiutils.log_error("Storefront lookup failed, using us: %s" % exc)
        self._sf = sf
        return sf

    def cat(self, path):
        return "/v1/catalog/%s%s" % (self.storefront(), path)

    def search(self, term):
        return self.get(self.cat("/search"), {
            "term": term, "types": "songs,albums,artists,playlists,music-videos", "limit": 25}).get("results", {})

    def charts(self):
        return self.get(self.cat("/charts"), {"types": "songs,albums,playlists", "limit": 50}).get("results", {})

    def album_tracks(self, album_id, library=False):
        if library:
            return self.get_all("/v1/me/library/albums/%s/tracks" % album_id, user=True)
        return self.get_all(self.cat("/albums/%s/tracks" % album_id))

    def playlist_tracks(self, playlist_id, library=False):
        if library:
            return self.get_all_parallel("/v1/me/library/playlists/%s/tracks" % playlist_id, {"limit": 100},
                                         user=True, pages=100)
        return self.get_all(self.cat("/playlists/%s/tracks" % playlist_id), {"limit": 100}, pages=100)

    def artist_albums(self, artist_id):
        return self.get_all(self.cat("/artists/%s/albums" % artist_id))

    # -- concerts (the web player's requests, music.apple.com's index bundle) --

    def concert_cities(self):
        """The web player's cities for this storefront: the default place."""
        return CONCERT_CITIES.get(self.storefront(), CONCERT_CITIES_GLOBAL)

    @staticmethod
    def concert_places():
        """Every city of 15,000 people or more, by country and then state or
        region, largest first (resources/concert_cities.json, built from
        GeoNames by tools/concert_cities.py): {country code: {"name",
        "states": {state: [[city, geohash], ...]}}}."""
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "resources", "concert_cities.json")
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)["countries"]

    def concerts_hub(self, geohash):
        """The concerts hub for a place: [(section id, title, concerts)] in
        Apple's order. GET /v1/concerts/{storefront}/hub, as the web player."""
        params = {"containers": ",".join(CONCERT_SECTIONS), "include[concerts]": "venues,artists",
                  "omit[resource]": "autos", "art[artists:url]": "c", "extend": "editorialArtwork",
                  "geoHashLocation": geohash}
        for section in CONCERT_SECTIONS:
            params["limit[%s]" % section] = 30
        res = self.get("/v1/concerts/%s/hub" % self.storefront(), params,
                       user=bool(media_user_token())).get("results") or {}
        containers = res.get("containers") or {}
        order = ((res.get("meta") or {}).get("containers") or {}).get("order") or list(containers)
        return [(key, containers[key].get("title") or key, containers[key].get("data") or [])
                for key in order if (containers.get(key) or {}).get("data")]

    def concert(self, concert_id):
        """One concert with its artists, venue and ticket sellers (the web
        player's concert page request)."""
        d = self.get(self.cat("/concerts/%s" % concert_id), {
            "include[concerts]": "venues,artists", "fields[artists]": "artwork,name",
            "extend[concerts]": "tickets", "omit[resource]": "autos"})
        return (d.get("data") or [None])[0]

    def artist_concerts(self, artist_id, geohash=None):
        """An artist's upcoming concerts (artist page section
        all-upcoming-concerts), soonest first."""
        params = {"include[concerts]": "venues,artists", "extend[concerts]": "tickets"}
        if geohash:
            params["geoHashLocation"] = geohash
        return self.get(self.cat("/artists/%s/view/all-upcoming-concerts" % artist_id), params).get("data") or []

    def artist_view(self, artist_id, view):
        """An artist page section: top-songs, full-albums, top-music-videos
        (each answered the recon with the developer token alone)."""
        return self.get_all(self.cat("/artists/%s/view/%s" % (artist_id, view)), {"limit": 25}, pages=2)

    def library_artist_albums(self, artist_id):
        return self.get_all("/v1/me/library/artists/%s/albums" % artist_id, user=True)

    def library(self, kind):
        return self.library_cached(kind)

    def song(self, song_id):
        return self.get(self.cat("/songs/%s" % song_id))["data"][0]

    # -- library and playlist edits ------------------------------------------
    # Adding to the library and to a library playlist are documented Apple
    # Music API calls; removing is the web player's DELETE on a library id
    # (Apple developer forums, thread 683035), which the public API lacks.

    def send(self, method, path, params=None, body=None):
        headers = self.headers(user=True, json_body=body is not None)
        resp = self.s.request(method, AMP + path, params=params,
                              data=json.dumps(body) if body is not None else None,
                              headers=headers, timeout=30)
        if resp.status_code in (401, 403) and self.refresh_user_token():
            headers = self.headers(user=True, json_body=body is not None)
            resp = self.s.request(method, AMP + path, params=params,
                                  data=json.dumps(body) if body is not None else None,
                                  headers=headers, timeout=30)
        kodiutils.log("%s %s -> HTTP %s" % (method, path.split("?")[0], resp.status_code))
        if resp.status_code not in (200, 201, 202, 204):
            kodiutils.log_error("%s %s failed: %s" % (method, path, resp.text[:300]))
            # Apple's own reason ("Pins limit exceeded.") reads better in the
            # error notice than the status code alone.
            try:
                detail = (resp.json().get("errors") or [{}])[0].get("detail") or ""
            except ValueError:
                detail = ""
            raise AppleMusicError(("HTTP %s: %s" % (resp.status_code, detail)) if detail else
                                  "HTTP %s" % resp.status_code)
        try:
            return resp.json() if resp.content else {}
        except ValueError:
            return {}

    def library_add(self, kind, item_id):
        """kind: songs, albums, playlists or music-videos (catalogue ids)."""
        self.clear_library_cache()
        return self.send("POST", "/v1/me/library", params={"ids[%s]" % kind: item_id})

    def library_remove(self, kind, library_id):
        """kind: songs, albums, playlists or music-videos (library ids)."""
        self.clear_library_cache()
        return self.send("DELETE", "/v1/me/library/%s/%s" % (kind, library_id))

    def playlist_remove(self, playlist_id, library_song_id, kind="library-songs"):
        """The web player's DELETE on a playlist's tracks (the route answers
        "Authentication required" without a token; a per-track path is 404).
        Not in the public API, so the outcome is logged."""
        return self.send("DELETE", "/v1/me/library/playlists/%s/tracks" % playlist_id,
                         params={"ids[%s]" % kind: library_song_id, "mode": "all"})

    def editable_playlists(self):
        return [p for p in self.library("playlists")
                if (p.get("attributes") or {}).get("canEdit")]

    def playlist_add(self, playlist_id, tracks):
        """tracks: [{"id": ..., "type": "songs"|"library-songs"|"music-videos"|...}]"""
        return self.send("POST", "/v1/me/library/playlists/%s/tracks" % playlist_id, body={"data": tracks})

    def playlist_create(self, name, tracks):
        self.clear_library_cache()
        return self.send("POST", "/v1/me/library/playlists", body={
            "attributes": {"name": name},
            "relationships": {"tracks": {"data": tracks}}})

    # -- discovery ---------------------------------------------------------
    # Documented: recommendations, heavy rotation, recently added, library
    # search, search suggestions, artist/album views. Web player only: the
    # editorial Browse grouping. Each was probed in the recon.

    def recommendations(self):
        return self.get_all("/v1/me/recommendations", {"limit": 10}, user=True, pages=3)

    def heavy_rotation(self):
        return self.get_all("/v1/me/history/heavy-rotation", {"limit": 10}, user=True, pages=3)

    def recently_added(self):
        return self.get_all("/v1/me/library/recently-added", {"limit": 25}, user=True, pages=4)

    def library_search(self, term):
        return self.get("/v1/me/library/search", {
            "term": term, "limit": 25,
            "types": "library-songs,library-albums,library-artists,library-playlists,library-music-videos"},
            user=True).get("results", {})

    def suggestions(self, term):
        res = self.get(self.cat("/search/suggestions"), {"term": term, "kinds": "terms", "limit": 10})
        return [s.get("searchTerm") for s in (res.get("results") or {}).get("suggestions", [])
                if s.get("kind") == "terms" and s.get("searchTerm")]

    def browse(self):
        """The Browse page's shelves (editorial grouping, web player only),
        cached for 15 minutes: [(id, name, items)]."""
        cached = kodiutils.read_json("browse.json", {}) or {}
        if cached.get("until", 0) > time.time() and cached.get("shelves"):
            return cached["shelves"]
        data = self.get("/v1/editorial/%s/groupings" % self.storefront(), {
            "platform": "web", "name": "music",
            "include[editorial-elements]": "children,contents",
            "include[groupings]": "tabs",
            "limit[editorial-elements:children]": "15"})  # Apple: at most 15
        shelves = []
        for tab in ((data.get("data") or [{}])[0].get("relationships") or {}).get("tabs", {}).get("data", []):
            for el in (tab.get("relationships") or {}).get("children", {}).get("data", []):
                name = (el.get("attributes") or {}).get("name")
                rel = el.get("relationships") or {}
                items = list(rel.get("contents", {}).get("data", []))
                for child in rel.get("children", {}).get("data", []):
                    items.extend((child.get("relationships") or {}).get("contents", {}).get("data", []))
                items = [i for i in items if i.get("attributes")]
                if name and items:
                    shelves.append((el.get("id"), name, items))
        kodiutils.write_json("browse.json", {"until": time.time() + 900, "shelves": shelves})
        return shelves

    def artist_latest(self, artist_id):
        """latest-release is refused as a /view/ path (400) but returned as a
        view on the artist itself."""
        d = self.get(self.cat("/artists/%s" % artist_id), {"views": "latest-release"})
        return (((d.get("data") or [{}])[0].get("views") or {}).get("latest-release") or {}).get("data", [])

    def album_view(self, album_id, view):
        try:
            return self.get_all(self.cat("/albums/%s/view/%s" % (album_id, view)), {"limit": 25}, pages=2)
        except AppleMusicError:
            return []

    def playlist_curator(self, playlist_id):
        d = self.get(self.cat("/playlists/%s" % playlist_id), {"include": "curator"})
        cur = (((d.get("data") or [{}])[0].get("relationships") or {}).get("curator") or {}).get("data") or []
        return cur[0] if cur else None

    def curator_playlists(self, kind, curator_id):
        return self.get_all(self.cat("/%s/%s/playlists" % (kind, curator_id)), {"limit": 25}, pages=4)

    # -- more search, autoplay, artist stations, credits, schedules ----------

    def search_type(self, term, kind, offset=0):
        """One result type, a page at a time (25), for the "More" entries."""
        res = self.get(self.cat("/search"), {"term": term, "types": kind, "limit": 25, "offset": offset})
        block = (res.get("results") or {}).get(kind) or {}
        return block.get("data", []), bool(block.get("next"))

    def autoplay(self, seeds):
        """The web player's autoplay station (musickit: POST
        /v1/me/stations/continuous with the songs to seed from, with=tracks):
        (station id, first tracks)."""
        body = {"data": [{"id": i, "type": "library-songs" if i.startswith("i.") else "songs"} for i in seeds]}
        d = self.send("POST", "/v1/me/stations/continuous", params={"with": "tracks"}, body=body)
        res = d.get("results") or {}
        station = res.get("station") or {}
        if isinstance(station, list):
            station = station[0] if station else {}
        tracks = [t for t in (res.get("tracks") or []) if "song" in t.get("type", "")]
        return station.get("id"), tracks

    def artist_station(self, artist_id):
        d = self.get(self.cat("/artists/%s/station" % artist_id))
        return (d.get("data") or [None])[0]

    def song_artist_id(self, catalog_id):
        d = self.get(self.cat("/songs/%s" % catalog_id), {"include": "artists"})
        arts = (((d.get("data") or [{}])[0].get("relationships") or {}).get("artists") or {}).get("data") or []
        return arts[0]["id"] if arts else None

    def credits(self, catalog_id):
        """[(category title, [(name, roles)])] from the song's credits."""
        out = []
        for cat in self.get(self.cat("/songs/%s/credits" % catalog_id)).get("data", []):
            people = [((p.get("attributes") or {}).get("name", ""), ", ".join((p.get("attributes") or {}).get("roleNames") or []))
                      for p in ((cat.get("relationships") or {}).get("credit-artists") or {}).get("data", [])]
            out.append(((cat.get("attributes") or {}).get("title") or "", people))
        return out

    def station_schedule(self, station_id):
        d = self.get(self.cat("/stations/%s" % station_id), {"include": "events"})
        return [(e.get("attributes") or {}) for e in
                (((d.get("data") or [{}])[0].get("relationships") or {}).get("events") or {}).get("data", [])]

    # -- social (routes and parameters from music.apple.com's index bundle) --

    SOCIAL_INCLUDE = "followers,followees,pending-followers,shared-playlists,listening-to"

    def my_profile(self):
        try:
            d = self.get("/v1/me/social/profile", {"include": self.SOCIAL_INCLUDE,
                                                   "extend": "pendingFollowersCount,followState"}, user=True)
        except AppleMusicError as exc:
            if "signature" not in str(exc).lower():
                raise
            # Apple can refuse followees, followers, listening-to and
            # pending-followers without "a valid request signature" (seen with
            # this addon's own sign-in): show the profile with what it allows.
            kodiutils.log("Social profile: %s; retrying with shared playlists only" % exc)
            self.social_limited = True
            d = self.get("/v1/me/social/profile", {"include": "shared-playlists"}, user=True)
        return (d.get("data") or [None])[0]

    def social_profile(self, profile_id):
        d = self.get("/v1/social/%s/social-profiles" % self.storefront(),
                     {"ids": profile_id, "include": "followers,followees,shared-playlists,listening-to",
                      "extend": "followState"}, user=True)
        return (d.get("data") or [None])[0]

    def find_profile(self, handle):
        d = self.get("/v1/social/%s/social-profiles" % self.storefront(),
                     {"filter[handle]": handle.lstrip("@"), "extend": "followState"}, user=True)
        return d.get("data", [])

    def follow(self, profile_id, on=True):
        return self.send("POST" if on else "DELETE", "/v1/me/social/profile/followees",
                         body={"data": [{"id": profile_id, "type": "social-profiles"}]})

    def answer_request(self, profile_id, accept):
        path = "/v1/me/social/profile/followers" if accept else "/v1/me/social/profile/pending-followers"
        return self.send("POST" if accept else "DELETE", path,
                         body={"data": [{"id": profile_id, "type": "social-profiles"}]})

    def share_playlists(self, library_playlist_ids):
        """Replace the playlists shown on your profile (PUT, as the web player)."""
        return self.send("PUT", "/v1/me/social/profile/shared-playlists",
                         body={"data": [{"id": i, "type": "library-playlists"} for i in library_playlist_ids]})

    # -- lyrics ------------------------------------------------------------
    # Catalogue songs have a "lyrics" relationship (the route answers "No
    # related resources" without a user token, where an unknown name is
    # "Invalid Path Value"); the web player reads the TTML from
    # attributes.ttml of the returned lyrics resource.

    # -- web player only: social extras --------------------------------------
    # From music.apple.com's bundle (BlockRequestIntent, UnblockRequestIntent,
    # CancelFollowRequestIntent, removeRecommendedFriendIntent). The bundle
    # has no call that lists blocked profiles or sent requests; those lists
    # are read as profile relationships, and logged if Apple refuses them.

    def block(self, profile_id, on=True):
        return self.send("POST" if on else "DELETE", "/v1/me/social/profile/blocked-profiles",
                         body={"data": [{"id": profile_id, "type": "social-profiles"}]})

    def cancel_request(self, profile_id):
        return self.send("DELETE", "/v1/me/social/profile/pending-followees",
                         body={"data": [{"id": profile_id, "type": "social-profiles"}]})

    def dismiss_suggested_friend(self, profile_id):
        return self.send("DELETE", "/v1/social/recommended-friends",
                         body={"ids": {"socialProfiles": [profile_id]}})

    def my_profile_lists(self, keys):
        """Relationships the bundle never requests (blocked-profiles,
        pending-followees): asked for one at a time, None if refused."""
        out = {}
        for key in keys:
            try:
                d = self.get("/v1/me/social/profile", {"include": key}, user=True)
                prof = (d.get("data") or [{}])[0]
                rel = (prof.get("relationships") or {}).get(key)
                out[key] = None if rel is None else rel.get("data", [])
                kodiutils.log("Profile relationship %s: %s" % (
                    key, "absent" if rel is None else "%d item(s)" % len(out[key])))
            except AppleMusicError as exc:
                kodiutils.log_error("Profile relationship %s refused: %s" % (key, exc))
                out[key] = None
        return out

    def suggested_friends(self):
        """Social profiles in your recommendations (the web player shows
        them as the recommended-friends shelf)."""
        people = []
        for rec in self.recommendations():
            for res in ((rec.get("relationships") or {}).get("contents") or {}).get("data", []):
                if res.get("type") == "social-profiles" and res not in people:
                    people.append(res)
        return people

    # -- web player only: favourites, pins, playlist suggestions --------------

    def favorite(self, kind, item_id, on=True):
        """UpdateFavoritesIntent: POST adds, DELETE removes, ids[<type>]."""
        self.clear_library_cache()     # a favourite is added to the library too
        return self.send("POST" if on else "DELETE", "/v1/me/favorites",
                         params={"ids[%s]" % kind: item_id})

    def ratings(self, items, chunk=100):
        """{item id: personalRating} for catalogue and library items: 1 is a
        favourite, -1 "suggest less". The web player's library-state request
        (requestLibraryRelatonships): GET /v1/catalog/{sf} or /v1/me/library
        with ids[<type>] and fields[<type>]=personalRating, per type."""
        from concurrent.futures import ThreadPoolExecutor
        groups = {}
        for r in items:
            t, i = r.get("type", ""), r.get("id")
            if i and t:
                groups.setdefault(t, []).append(i)
        jobs = []
        for t, ids in groups.items():
            path = "/v1/me/library" if t.startswith("library-") else "/v1/catalog/%s" % self.storefront()
            # Apple's limit per type: playlists 50 ("Too many ids ... (limit:
            # 50)"); songs answered 100.
            step = 50 if "playlist" in t else chunk
            for n in range(0, len(ids), step):
                jobs.append((path, {"ids[%s]" % t: ",".join(ids[n:n + step]),
                                    "fields[%s]" % t: "personalRating", "platform": "web"}))

        def one(job):
            try:
                return self.get(job[0], job[1], user=True).get("data", [])
            except Exception as exc:
                kodiutils.log_error("Favourite states for %s failed: %s" % (list(job[1])[0], exc))
                return []
        out, t0 = {}, time.time()
        with ThreadPoolExecutor(max_workers=8) as pool:
            for data in pool.map(one, jobs):
                for r in data:
                    out[r.get("id")] = (r.get("attributes") or {}).get("personalRating")
        kodiutils.log("Favourite states: %d item(s), %d favourite(s), %d request(s) in %.1f s" % (
            len(out), sum(1 for v in out.values() if v == 1), len(jobs), time.time() - t0))
        return out

    def pins(self):
        """The library's pinned items, with the web player's parameters
        (libraryPinsAPI)."""
        d = self.get("/v1/me/library/pins", {
            "meta": "libraryPin", "limit": 25,
            "include[library-songs]": "albums,playlists,artists",
            "include[library-music-videos]": "albums,playlists,artists",
            "include[library-artists]": "catalog", "fields[artists]": "artwork"}, user=True)
        return d.get("data", [])

    def pin(self, library_id, on=True):
        return self.send("POST" if on else "DELETE", "/v1/me/library/pins/%s" % library_id)

    def pin_move(self, library_id, after=None):
        """Place a pin after another pin, given that pin's position id
        (meta.libraryPin.positionUUID), or first ("top")."""
        return self.send("POST", "/v1/me/library/pins/%s" % library_id, params={"after": after or "top"})

    def playlist_suggestions(self, library_playlist_id):
        """Songs Apple suggests for a library playlist: the web player's POST
        to recommendations/suggested with the playlist as target content."""
        d = self.send("POST", "/v1/me/recommendations/suggested", params={
            "platform": "web", "omit[resource]": "autos", "contexts": "playlist-suggested-songs",
            "include[songs]": "artists", "types": "songs", "meta": "source", "limit": "20"},
            body={"targetContent": {"id": library_playlist_id, "type": "library-playlists"}})
        songs = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "songs" and node.get("attributes") and node not in songs:
                    songs.append(node)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(d)
        kodiutils.log("Playlist suggestions: top-level keys %s, %d song(s)" % (sorted(d), len(songs)))
        return songs

    def lyrics_ttml(self, catalog_id, syllable=False):
        """The song's TTML. syllable=True asks for the word-timed file (the
        "syllable-lyrics" relationship, which exists alongside "lyrics")."""
        rel = "syllable-lyrics" if syllable else "lyrics"
        try:
            d = self.get(self.cat("/songs/%s/%s" % (catalog_id, rel)), user=True)
        except AppleMusicError:
            return None
        data = d.get("data") or []
        attrs = (data[0].get("attributes") or {}) if data else {}
        return attrs.get("ttml") or attrs.get("ttmlLocalizations")

    # -- ratings, Replay, folders, playlist edits --------------------------

    def rate(self, kind, item_id, value):
        """Documented ratings: value 1 love, -1 dislike, None clears."""
        path = "/v1/me/ratings/%s/%s" % (kind, item_id)
        if value is None:
            return self.send("DELETE", path)
        return self.send("PUT", path, body={"type": "rating", "attributes": {"value": value}})

    def replay(self, view):
        """Documented music summaries for the latest year: view is
        top-songs, top-albums or top-artists. Apple returns wrapper items
        without a name whose id is base64 of "year-2026-song-<catalog id>"
        (seen in a test log), so they are resolved to the real catalogue
        resources."""
        d = self.get("/v1/me/music-summaries", {"filter[year]": "latest", "views": view}, user=True)
        items = (((d.get("data") or [{}])[0].get("views") or {}).get(view) or {}).get("data", [])
        if items:
            first = items[0]
            kodiutils.log("Replay %s: %d item(s), first type %s, attributes %s, relationships %s" % (
                view, len(items), first.get("type"), sorted(first.get("attributes") or {}),
                sorted(first.get("relationships") or {})))
        return self.resolve_wrapped(items)

    def resolve_wrapped(self, items):
        import base64 as b64
        out, wanted = [], []
        for it in items:
            if (it.get("attributes") or {}).get("name"):
                out.append(it)
                continue
            rel = next((r.get("data", [None])[0] for r in (it.get("relationships") or {}).values()
                        if r.get("data") and (r["data"][0].get("attributes") or {}).get("name")), None)
            if rel:
                out.append(rel)
                continue
            try:
                raw = b64.urlsafe_b64decode(it.get("id", "") + "=" * (-len(it.get("id", "")) % 4)).decode("utf-8")
                m = re.match(r".*-(song|album|artist|playlist|music-video)-([0-9A-Za-z.]+)$", raw)
            except Exception:
                m = None
            if m:
                wanted.append((m.group(1) + "s", m.group(2)))
                out.append(("pending", m.group(1) + "s", m.group(2)))
        found = {}
        for kind in set(k for k, _ in wanted):
            ids = [i for k, i in wanted if k == kind]
            for start in range(0, len(ids), 100):
                d = self.get(self.cat("/%s" % kind), {"ids": ",".join(ids[start:start + 100])})
                for r in d.get("data", []):
                    found[(kind, r.get("id"))] = r
        resolved = [found.get((x[1], x[2])) if isinstance(x, tuple) else x for x in out]
        return [r for r in resolved if r]

    def folder_children(self, folder_id="p.playlistsroot"):
        return self.get_all("/v1/me/library/playlist-folders/%s/children" % folder_id, {"limit": 100},
                            user=True, pages=5)

    def playlist_edit(self, playlist_id, attributes):
        """Rename / describe (web player only: PATCH answers on the route)."""
        return self.send("PATCH", "/v1/me/library/playlists/%s" % playlist_id, body={"attributes": attributes})

    def playlist_replace(self, playlist_id, tracks):
        """Replace a playlist's track list (web player only: PUT answers on the
        route). Used for reordering, with a check afterwards."""
        return self.send("PUT", "/v1/me/library/playlists/%s/tracks" % playlist_id, body={"data": tracks})

    # -- play reporting ----------------------------------------------------
    # The web player's play activity (MusicKit's "PAF" client, read from
    # music.apple.com's musickit bundle): POST {client_id: JSCLIENT,
    # event_type: JSPLAY, data: [events]} to universal-activity-service with
    # the developer token and media-user-token. Field names and enum values
    # are the bundle's: event-type PLAY_START=1 / PLAY_END=0; end-reason-type
    # NATURAL_END_OF_TRACK=7, TRACK_SKIPPED_FORWARDS=2,
    # PLAYBACK_MANUALLY_PAUSED=3; type ITUNES_STORE_CONTENT=1; media-type
    # AUDIO=0 / VIDEO=1; source-type WEB_APP=16 (what music.apple.com sets).

    ACTIVITY = "https://universal-activity-service.itunes.apple.com/play"

    def play_event(self, start, item_id, is_library, is_video, duration_s, start_s,
                   end_s=None, reason=None):
        now = int(time.time() * 1000)
        offset = -time.altzone if time.localtime().tm_isdst > 0 else -time.timezone
        ids = {"cloud-id": item_id} if is_library else {"subscription-adam-id": item_id}
        ev = {
            "build-version": "MusicKitApp/1.0 Linux/0.0 model/Unavailable build/0.0.0",
            "developer-token": self.token(),
            "event-type": 1 if start else 0,
            "ids": ids,
            "media-duration-in-milliseconds": int(duration_s * 1000),
            "media-type": 1 if is_video else 0,
            "offline": False,
            "persistent-id": "%016x" % (int.from_bytes(__import__("os").urandom(8), "big")),
            "play-mode": {"auto-play-mode": 0, "repeat-play-mode": 0, "shuffle-play-mode": 0},
            "private-enabled": False,
            "sb-enabled": True,
            "siri-initiated": False,
            "source-type": 16,
            "start-position-in-milliseconds": int(start_s * 1000),
            "store-front": self.storefront(),
            "timestamp": now,
            "type": 1,
            "user-agent": UA,
            "user-token": media_user_token(),
            "utc-offset-in-seconds": offset,
        }
        if not start:
            ev["end-position-in-milliseconds"] = int((end_s or 0) * 1000)
            ev["end-reason-type"] = reason if reason is not None else 7
        return ev

    def report_play(self, event):
        event = dict(event)
        event["milliseconds-since-play"] = int(time.time() * 1000) - event["timestamp"]
        body = {"client_id": "JSCLIENT", "event_type": "JSPLAY", "data": [event]}
        resp = self.s.post(self.ACTIVITY, data=json.dumps(body), headers={
            "Authorization": "Bearer " + self.token(), "Content-Type": "application/json",
            "media-user-token": media_user_token(), "Origin": ORIGIN, "Referer": ORIGIN + "/"},
            timeout=20)
        kodiutils.log("Play activity (%s, %s) -> HTTP %s %s" % (
            "start" if event["event-type"] == 1 else "end reason %s" % event.get("end-reason-type"),
            next(iter(event["ids"].values())), resp.status_code, resp.text[:120]))
        return resp.status_code

    # -- recently played ---------------------------------------------------

    def recent_tracks(self):
        return self.get_all("/v1/me/recent/played/tracks", {"types": "songs,library-songs", "limit": 30},
                            user=True, pages=2)

    def recent_played(self):
        """Recently played albums, playlists and stations."""
        return self.get_all("/v1/me/recent/played", {"limit": 10}, user=True, pages=3)

    # -- radio ---------------------------------------------------------------
    # Endpoints as used by music-assistant (live radio, merged PR #7377) and
    # calyx (next-tracks and station lists, PR #121); the recon confirmed
    # each one answers and needs the user token.

    def live_stations(self):
        return self.get_all(self.cat("/stations"), {"filter[featured]": "apple-music-live-radio"})

    def radio_page_live(self):
        """Every live station on Apple's Radio page (the editorial grouping
        "radio", as the web player loads it): Apple's own and the broadcast
        stations it features, about 40 against live_stations' 7. Each comes
        with its schedule (include[stations]=events). Falls back to
        live_stations if the page gives none."""
        page = self.get("/v1/editorial/%s/groupings" % self.storefront(),
                        {"name": "radio", "platform": "web", "include[stations]": "events"})
        found, order = {}, []

        def walk(o):
            if isinstance(o, dict):
                a = o.get("attributes")
                if o.get("type") == "stations" and a:
                    if a.get("isLive") and (a.get("playParams") or {}).get("format") == "stream":
                        if o["id"] not in found:
                            order.append(o["id"])
                            found[o["id"]] = o
                        elif not (found[o["id"]].get("relationships") or {}).get("events") and o.get("relationships"):
                            found[o["id"]] = o    # the copy that carries the schedule
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(page)
        stations = [found[i] for i in order]
        kodiutils.log("Radio page: %d live station(s)" % len(stations))
        return stations or self.live_stations()

    def personal_station(self):
        return self.get_all(self.cat("/stations"), {"filter[identity]": "personal"}, user=True, pages=1)

    def recent_stations(self):
        return self.get_all("/v1/me/recent/radio-stations", {"limit": 10}, user=True, pages=3)

    def station_genres(self):
        return self.get_all(self.cat("/station-genres"), {"limit": 100}, pages=3)

    def genre_stations(self, genre_id):
        return self.get_all(self.cat("/station-genres/%s/stations" % genre_id), {"limit": 25}, pages=4)

    def next_tracks(self, station_id, limit=10):
        """The next songs of a song-based station (POST, empty body)."""
        resp = self.s.post(AMP + "/v1/me/stations/next-tracks/%s" % station_id, params={"limit": limit},
                           headers=self.headers(user=True), timeout=30)
        if resp.status_code not in (200, 201):
            kodiutils.log_error("next-tracks %s -> HTTP %s %s" % (station_id, resp.status_code, resp.text[:200]))
            raise AppleMusicError("station HTTP %s" % resp.status_code)
        return [i for i in resp.json().get("data", []) if "song" in i.get("type", "")]

    def live_asset(self, play_params):
        """A live station's stream (music-assistant: GET play/assets with
        keyFormat=web and the station's playParams, booleans as strings).
        Returns (master url, key server url)."""
        params = {"keyFormat": "web"}
        for k, v in (play_params or {}).items():
            params[k] = ("true" if v else "false") if isinstance(v, bool) else v
        headers = self.headers(user=True)
        headers["music-user-token"] = media_user_token()
        resp = self.s.get(AMP + "/v1/play/assets", params=params, headers=headers, timeout=30)
        if resp.status_code != 200:
            kodiutils.log_error("play/assets -> HTTP %s %s" % (resp.status_code, resp.text[:300]))
            raise AppleMusicError("live radio HTTP %s" % resp.status_code)
        assets = (resp.json().get("results") or {}).get("assets") or []
        if not assets:
            raise AppleMusicError("no live stream")
        kodiutils.log("play/assets OK: asset keys %s" % sorted(assets[0]))
        return assets[0].get("url"), assets[0].get("keyServerUrl")

    def license_live(self, key_server_url, challenge_b64, uri):
        """music-assistant's live licence: the key server from play/assets,
        body {challenge, key-system, uri, event: beats1}, with the user token
        also as x-apple-music-user-token and x-apple-renewal: true."""
        headers = self.headers(user=True, json_body=True)
        headers["x-apple-music-user-token"] = media_user_token()
        headers["x-apple-renewal"] = "true"
        resp = self.s.post(key_server_url, data=json.dumps({
            "challenge": challenge_b64, "key-system": "com.widevine.alpha",
            "uri": uri, "event": "beats1"}), headers=headers, timeout=20)
        try:
            data = resp.json()
        except ValueError:
            raise AppleMusicError("live licence HTTP %s, not JSON" % resp.status_code)
        if data.get("status", 0) != 0 or not data.get("license"):
            kodiutils.log_error("Live licence refused: HTTP %s %s" % (
                resp.status_code, json.dumps({k: v for k, v in data.items() if k != "license"})[:300]))
            raise AppleMusicError("live licence refused")
        return data["license"]

    # -- playback (gamdl's flow) ----------------------------------------

    def web_playback(self, item_id, is_library):
        body = {"universalLibraryId": item_id} if is_library else {"salableAdamId": item_id}
        body["language"] = "en-US"
        resp = self.s.post(PLAY + "webPlayback", json=body,
                           headers=self.headers(user=True, json_body=True), timeout=30)
        try:
            data = resp.json()
        except ValueError:
            raise AppleMusicError("webPlayback HTTP %s, not JSON" % resp.status_code)
        if data.get("failureType") or "songList" not in data:
            kodiutils.log_error("webPlayback failed: HTTP %s failureType=%s message=%s keys=%s" % (
                resp.status_code, data.get("failureType"), data.get("customerMessage"), list(data)))
            raise AppleMusicError(data.get("customerMessage") or "webPlayback failed")
        return data

    def license(self, challenge_b64, uri, adam_id, is_library):
        resp = self.s.post(PLAY + "acquireWebPlaybackLicense", json={
            "challenge": challenge_b64,
            "key-system": "com.widevine.alpha",
            "uri": uri,
            "adamId": adam_id,
            "isLibrary": bool(is_library),
            "user-initiated": True,
        }, headers=self.headers(user=True, json_body=True), timeout=30)
        try:
            data = resp.json()
        except ValueError:
            raise AppleMusicError("licence HTTP %s, not JSON" % resp.status_code)
        if data.get("status") != 0 or not data.get("license"):
            kodiutils.log_error("Licence refused: HTTP %s %s" % (
                resp.status_code, json.dumps({k: v for k, v in data.items() if k != "license"})[:300]))
            raise AppleMusicError("licence refused, status %s" % data.get("status"))
        return data["license"]
