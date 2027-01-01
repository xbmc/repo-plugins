"""NASA+ (plus.nasa.gov): NASA's free streaming service, through the
WordPress REST API the site itself is built on. See docs/recon.md.

* On demand: /wp-json/wp/v2/video -> meta["video-url"] is a clear HLS
  stream on nasaplus.akamaized.net; meta runtime (s), rating, episode-num.
* Series, topics, genres: taxonomies (/wp/v2/series, /wp/v2/topic ...);
  /wp/v2/video?series=<id> lists a series' videos.
* Live: /wp-json/nasaplus/v1/live-streams -> the 24/7 NASA+ channel (AWS
  MediaTailor) plus whatever event is on now (Akamai HLS).
* Events: /wp/v2/scheduled_video -> meta first_aired_date / end_aired_date
  (epoch s) and video-url.

No account, no DRM. No Kodi imports, so tools/ can drive it from plain
Python.
"""

import html
import re
import time
import urllib.parse

import requests

WP = "https://plus.nasa.gov/wp-json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
PER_PAGE = 30
VIDEO_FIELDS = "id,title,content,excerpt,link,date,meta,featured_image,series,topic,genre"
CHANNEL_TITLE = "NASA+"


class ApiError(Exception):
    pass


def text(value):
    """A REST 'rendered' field (or a plain string) -> plain text."""
    if isinstance(value, dict):
        value = value.get("rendered") or ""
    value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


IMAGE_WIDTH = 960


def small(url):
    """A NASA image scaled down by NASA's own server (?w=). The originals run
    to 16000x9000: Kodi unpacks a whole image to make its thumbnail, 549 MB for
    one of those, which a 2 GB box cannot spare (#146)."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if not (host == "nasa.gov" or host.endswith(".nasa.gov")) or "/wp-content/uploads/" not in parts.path:
        return url
    return urllib.parse.urlunsplit(parts._replace(query="w=%d" % IMAGE_WIDTH))


def image(item):
    """The poster URL of a video or event, scaled down (see small)."""
    return small(_image(item))


def _image(item):
    """The poster URL, whatever shape the field has."""
    fi = item.get("featured_image")
    if isinstance(fi, dict):
        fi = fi.get("url") or fi.get("source_url") or fi.get("full") or ""
    if isinstance(fi, list):
        fi = fi[0] if fi and isinstance(fi[0], str) else ""
    if isinstance(fi, str) and fi.startswith("http"):
        return fi
    meta = item.get("meta") or {}
    for k in ("featured-image", "featured-image-with-text"):
        if isinstance(meta.get(k), str) and meta[k].startswith("http"):
            return meta[k]
    pm = ((item.get("parsely") or {}).get("meta") or {})
    return (pm.get("image") or {}).get("url") or pm.get("thumbnailUrl") or ""


def pick_variant(master, base, max_height=0):
    """The URL of one variant of an HLS master playlist: the highest
    resolution with video, up to max_height lines (0 = no limit). Kodi's own
    player opens every variant of a master before it starts (13-24 s for
    NASA+'s nine), so it is handed just one. None if the playlist is not a
    master."""
    lines = master.splitlines()
    best = None
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF") or i + 1 >= len(lines):
            continue
        codecs = (re.search(r'CODECS="([^"]+)"', line) or [None, ""])[1]
        if codecs and not re.search(r"avc1|hvc1|hev1", codecs):
            continue                           # audio-only variant
        m = re.search(r"RESOLUTION=\d+x(\d+)", line)
        height = int(m.group(1)) if m else 0
        bw = int((re.search(r"BANDWIDTH=(\d+)", line) or [None, 0])[1])
        if max_height and height > max_height:
            continue
        if best is None or (height, bw) > best[0]:
            best = ((height, bw), lines[i + 1].strip())
    return urllib.parse.urljoin(base, best[1]) if best else None


class NasaPlus(object):

    def __init__(self, session=None, log=None):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        self.log = log or (lambda msg: None)
        self._tax = None

    def _get(self, path, params=None):
        r = self.s.get(WP + path, params=params, timeout=25)
        if r.status_code == 400 and "rest_post_invalid_page_number" in r.text:
            return [], 0
        if not r.ok:
            raise ApiError("%s: %s %s" % (path, r.status_code, r.text[:160]))
        return r.json(), int(r.headers.get("X-WP-TotalPages") or 0)

    # -- on demand ------------------------------------------------------------

    def videos(self, page=1, **filters):
        """One page of videos, newest first: (items, more). filters: series,
        topic, genre (term ids) or search."""
        params = {"per_page": PER_PAGE, "page": page, "_fields": VIDEO_FIELDS}
        params.update({k: v for k, v in filters.items() if v})
        items, pages = self._get("/wp/v2/video", params)
        items = [v for v in items if (v.get("meta") or {}).get("video-url")]
        return items, page < pages

    def series_videos(self, term_id):
        """Every video of a series, in episode order (else oldest first)."""
        out, page = [], 1
        while page <= 10:
            items, more = self.videos(page, series=term_id)
            out += items
            if not more:
                break
            page += 1

        def order(v):
            ep = (v.get("meta") or {}).get("episode-num") or ""
            m = re.search(r"\d+", str(ep))
            return (0, int(m.group(0)), v.get("date") or "") if m else (1, 0, v.get("date") or "")
        return sorted(out, key=order)

    def video(self, vid):
        items, _ = self._get("/wp/v2/video/%s" % vid, {"_fields": VIDEO_FIELDS})
        return items

    # -- taxonomies -----------------------------------------------------------

    def taxonomy(self, name):
        """[(term id, name, count)] of a taxonomy (series, topic, genre ...),
        the ones with videos, by name."""
        if self._tax is None:
            self._tax, _ = self._get("/wp/v2/taxonomies")
        base = ((self._tax or {}).get(name) or {}).get("rest_base") or name
        out, page = [], 1
        while page <= 10:
            items, pages = self._get("/wp/v2/%s" % base, {"per_page": 100, "page": page, "hide_empty": "true",
                                                         "_fields": "id,name,count,description"})
            out += [(t["id"], html.unescape(t.get("name") or ""), t.get("count") or 0) for t in items]
            if page >= pages:
                break
            page += 1
        return sorted(out, key=lambda t: t[1].lower())

    # -- live -----------------------------------------------------------------

    def live(self):
        """[{title, url}] on now: the 24/7 NASA+ channel first, then events."""
        items, _ = self._get("/nasaplus/v1/live-streams")
        out = []
        for i in items or []:
            url = i.get("live-stream-link")
            if not url:
                continue
            title = text(i.get("title") or "")
            if "mediatailor" in url or title.lower().startswith("mediatailor"):
                title = CHANNEL_TITLE
            out.append({"title": title, "url": url})
        out.sort(key=lambda i: i["title"] != CHANNEL_TITLE)
        return out

    def stream_url(self, url, max_height=0):
        """One variant of a stream (see pick_variant), or the URL itself if
        it is not a master playlist or cannot be read."""
        try:
            r = self.s.get(url, timeout=20)
            pick = pick_variant(r.text, r.url, max_height) if r.ok else None
        except requests.RequestException as exc:
            self.log("master playlist: %r" % exc)
            pick = None
        return pick or url

    def channel_url(self):
        for i in self.live():
            if i["title"] == CHANNEL_TITLE:
                return i["url"]
        raise ApiError("the NASA+ channel is not in live-streams")

    def events(self, now=None, playable=True):
        """Scheduled events that have not ended, soonest first:
        [{id, title, start, end, url, image, plot}] (start/end epoch s).
        playable=False keeps events whose stream link is not out yet (NASA
        adds it close to the start), for the guide."""
        now = now or time.time()
        items, _ = self._get("/wp/v2/scheduled_video", {"per_page": 100, "orderby": "date", "order": "desc",
                                                         "_fields": "id,title,content,meta,featured_image,parsely"})
        out = []
        for e in items or []:
            meta = e.get("meta") or {}
            try:
                start, end = int(meta.get("first_aired_date") or 0), int(meta.get("end_aired_date") or 0)
            except ValueError:
                continue
            if (playable and not meta.get("video-url")) or (end and end < now):
                continue
            out.append({"id": e["id"], "title": text(e.get("title")), "start": start, "end": end,
                        "url": meta.get("video-url") or "", "image": image(e), "plot": text(e.get("content"))})
        return sorted(out, key=lambda e: e["start"])
