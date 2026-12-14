"""Japanese Animated Film Classics (animation.filmarchives.jp): its films,
categories and experts' choices, and each film's stream.

No Kodi imports, so tools/ can test it from plain Python.

The site (the National Film Archive of Japan, built on CakePHP) has no
published API, but answers its own pages as JSON when asked for JSON
(Accept: application/json, X-Requested-With: XMLHttpRequest): the works
list (every film's full record, filtered and searched), one film, and the
four category lists. Three things are only in the HTML: a category's films,
the experts' choices (static pages), and a film's video -- its player page
(/en/works/playen/<id>) names the file on the streaming server,
h10.cs.nii.ac.jp: usually "<id>_en" (English subtitles) and "<id>_jp" (the
Japanese original), sometimes another name. Each file is plain HLS up to
1080p, no DRM.
"""

import html
import json
import os
import re
import time
from urllib.parse import urljoin

import requests

SITE = "https://animation.filmarchives.jp"
STREAMS = "https://h10.cs.nii.ac.jp/stream/nfc/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
JSON_HEADERS = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
TIMEOUT = 30
PAGE_SIZE = 50                  # the largest the works list offers
CATALOGUE_TTL = 24 * 3600       # the whole catalogue is 64 films; read once a day

# The site's four ways to browse, as it names them (its menu "Categories").
KINDS = ("stories", "characters", "motions", "techniques")
ORDERS = ("default", "year_asc", "year_desc")
SOUNDS = ("all", "talkie", "silent")


class ApiError(Exception):
    pass


def text(fragment):
    """Plain text of an HTML fragment: tags out, entities decoded, spaces
    collapsed."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(fragment or "")))).strip()


def absolute(path):
    return path if not path or path.startswith("http") else SITE + "/" + path.lstrip("/")


def image(name):
    return absolute("/images/" + name) if name else ""


def film_id(href):
    m = re.search(r"/works/(?:view|playen|playjp)/(\d+)", href or "")
    return int(m.group(1)) if m else 0


def has_next(page_html):
    """Whether an HTML list page has a page after this one (its pager's
    next arrow is a link, not disabled)."""
    m = re.search(r'<ul class="pager-menu">(.*?)</ul>', page_html, re.S)
    return bool(m) and bool(re.search(r'<li class="next">\s*<a [^>]*href="[^"]+"', m.group(1)))


def person(value):
    """A credit as a name: 'Animation: Yasuji Murata*' -> 'Yasuji Murata'
    (the asterisk marks a name the archive took from other sources);
    'Unknown' and 'None' -> ''."""
    value = re.sub(r"^[A-Za-z][A-Za-z /&]*:\s*", "", text(value)).replace("*", "").strip()
    return "" if value.lower() in ("unknown", "none", "-") else value


def names(value):
    """'Shigeji Ogino、Noburo Ofuji' -> both names."""
    return [n.strip() for n in re.split(r"[、,/]", value or "") if n.strip()]


def year_of(value):
    m = re.search(r"\d{4}", str(value or ""))
    return int(m.group(0)) if m else 0


def film(w):
    """The add-on's film from the site's JSON work record."""
    director = person(w.get("credit_director")) or person(w.get("authors"))
    intertitles = (w.get("subtitles") or "").strip()
    return {
        "id": int(w["id"]),
        "title": text(w.get("title_en") or w.get("title")),
        "original": text(w.get("title")),
        "kana": text(w.get("title_kana")),
        "year": year_of(w.get("manufacture_date")),
        "directors": names(director),
        "studio": person(w.get("production")),
        "minutes": int(w.get("playtime") or 0),
        "sound": w.get("sound") == "sound",
        "color": text(w.get("color")),
        "english": bool(w.get("exist_subtitles")),
        "summary": text(w.get("lead")),
        "story": text(w.get("story")),
        "description": text(w.get("description")),
        # The intertitles, in English for some films ("T1: ... T2: ...").
        "intertitles": intertitles if intertitles.startswith("T1:") else "",
        "thumb": image(w.get("thumbnail")),
    }


class Jafc(object):
    def __init__(self, cache_dir=None, log=None):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA, "Accept-Language": "en"})
        self.cache_dir = cache_dir
        self.log = log or (lambda m: None)

    # -- fetching ----------------------------------------------------------

    def _get(self, path, params=None, headers=None):
        url = absolute(path)
        r = self.session.get(url, params=params, headers=headers, timeout=TIMEOUT)
        self.log("GET %s -> %s" % (r.url, r.status_code))
        if r.status_code != 200:
            raise ApiError("%s: HTTP %s" % (url, r.status_code))
        r.encoding = "utf-8"
        return r

    def page(self, path, params=None):
        return self._get(path, params).text

    def json(self, path, params=None):
        r = self._get(path, params, JSON_HEADERS)
        try:
            return r.json()
        except ValueError:
            raise ApiError("%s: not JSON (%s)" % (path, r.headers.get("Content-Type")))

    # -- films ---------------------------------------------------------------

    def works(self, page=1, order="year_asc", sound="all", keyword=""):
        """([film], more): one page of the works list -- the whole catalogue,
        sound or silent films only, or a search."""
        d = self.json("/en/works", {"orderby": order if order in ORDERS else "default",
                                    "sound": sound if sound in SOUNDS else "all", "num": PAGE_SIZE,
                                    "page": page, "keyword": keyword or ""})
        works = d.get("works") or []
        return [film(w) for w in works], len(works) >= PAGE_SIZE

    def catalogue(self):
        """Every film by id, for the category and expert pages, which name
        only the films. Kept a day."""
        path = os.path.join(self.cache_dir, "catalogue.json") if self.cache_dir else None
        if path and os.path.exists(path) and time.time() - os.path.getmtime(path) < CATALOGUE_TTL:
            try:
                with open(path, encoding="utf-8") as f:
                    return {int(k): v for k, v in json.load(f).items()}
            except (OSError, ValueError):
                pass
        films, page, more = [], 1, True
        while more and page <= 20:
            batch, more = self.works(page)
            films += batch
            page += 1
        found = {f["id"]: f for f in films}
        if path and found:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(found, f)
            except OSError:
                pass
        return found

    def film(self, fid):
        """One film: from the catalogue, else the site's record of it."""
        try:
            known = self.catalogue().get(int(fid))
        except (ApiError, requests.RequestException):
            known = None
        if known:
            return known
        w = self.json("/en/works/view/%d" % int(fid)).get("work")
        if not w:
            raise ApiError("no film %s" % fid)
        return film(w)

    def enrich(self, films):
        """Category and expert pages give an id and a picture (a character
        page captions each film with a character's line, not its title); the
        catalogue gives the rest."""
        try:
            known = self.catalogue()
        except (ApiError, requests.RequestException):
            known = {}
        out = []
        for f in films:
            full = dict(known.get(f["id"]) or {"title": f.get("title") or str(f["id"])})
            full.update({k: v for k, v in f.items() if v and k not in full})
            full["id"] = f["id"]
            if f.get("thumb"):
                full["thumb"] = f["thumb"]
            out.append(full)
        return out

    # -- categories --------------------------------------------------------

    def categories(self, kind):
        """[{id, name, count, thumb, description}] of a way to browse."""
        if kind not in KINDS:
            raise ApiError("unknown category %s" % kind)
        d = self.json("/en/categories/%s" % kind)
        rows = d.get(kind) or next((v for v in d.values() if isinstance(v, list)), [])
        rows = sorted(rows, key=lambda c: c.get("sort_order") or 0)
        return [{"id": int(c["id"]), "name": text(c.get("name")).replace("( ", "(").replace(" )", ")"), "count": int(c.get("works_count") or 0),
                 "thumb": image(c.get("thumbnail")), "description": text(c.get("description"))} for c in rows]

    def category(self, kind, cid):
        """[film]: the films of one category, from all its pages (HTML: the
        JSON of these pages is only the category list). A character or
        motion page has an entry per scene (a film with three dogs is there
        three times, across pages): each film once."""
        if kind not in KINDS:
            raise ApiError("unknown category %s" % kind)
        films, page, more = [], 1, True
        while more and page <= 10:
            h = self.page("/en/categories/%s/%d" % (kind, int(cid)), {"page": page} if page > 1 else None)
            films += self.parse_category(h)
            more = has_next(h)
            page += 1
        seen, unique = set(), []
        for f in films:
            if f["id"] and f["id"] not in seen:
                seen.add(f["id"])
                unique.append(f)
        return self.enrich(unique)

    @staticmethod
    def parse_category(h):
        start = h.find('class="categories')
        body = h[start:] if start >= 0 else h
        body = body[:body.find('class="pager-menu"')] if 'class="pager-menu"' in body else body
        films = []
        for href, inner in re.findall(r'<a href="(/en/works/view/\d+)"[^>]*>(.*?)</a>', body, re.S):
            thumb = re.search(r'<img src="([^"]+)"', inner)
            films.append({"id": film_id(href), "thumb": absolute(thumb.group(1)) if thumb else ""})
        return films

    # -- experts' choice (static HTML pages) -------------------------------

    def experts(self):
        """[{page, name, role, bio, thumb}]: the experts who chose films."""
        h = self.page("/en/works-favorites.html")
        out = []
        for block in re.split(r'<div class="work-favorite">', h)[1:]:
            link = re.search(r'href="(works-favorite-[\w-]+\.html)"', block)
            name = re.search(r"<strong>(.*?)</strong>", block, re.S)
            role = re.search(r"<small>(.*?)</small>", block, re.S)
            bio = re.search(r'<div class="work-favorite-summary">(.*?)</div>', block, re.S)
            thumb = re.search(r'<img[^>]+src="([^"]+)"', block)
            if link and name:
                out.append({"page": link.group(1), "name": text(name.group(1)),
                            "role": text(role.group(1)).strip("()（） ") if role else "",
                            "bio": text(bio.group(1)) if bio else "", "thumb": absolute(thumb.group(1)) if thumb else ""})
        return out

    def expert(self, page):
        """[film]: one expert's choices, each with the reason for it."""
        if not re.match(r"^works-favorite-[\w-]+\.html$", page or ""):
            raise ApiError("bad expert page %r" % page)
        h = self.page("/en/" + page)
        ids = []
        for m in re.finditer(r'href="/en/works/view/(\d+)"', h):
            if int(m.group(1)) not in ids:
                ids.append(int(m.group(1)))
        # Each choice: its title line, then "Choice reason of the work" and
        # the reason, up to the next choice's link.
        reasons = {}
        for i, fid in enumerate(ids):
            at = h.find("/en/works/view/%d" % fid)
            nxt = h.find("/en/works/view/%d" % ids[i + 1]) if i + 1 < len(ids) else len(h)
            chunk = text(h[at:nxt])
            m = re.search(r"Choice reason of the work\s*(.*)", chunk)
            if m:
                reasons[fid] = re.split(r"\s\d+\s[^\s]+\s[^\s]+\s『", m.group(1))[0].strip()
        films = self.enrich([{"id": fid} for fid in ids])
        for f in films:
            if reasons.get(f["id"]):
                f["reason"] = reasons[f["id"]]
        return films

    # -- one film's video --------------------------------------------------

    def stream_file(self, fid):
        """The file name the film's player page plays."""
        h = self.page("/en/works/playen/%d" % int(fid))
        m = re.search(r"fileName=([A-Za-z0-9_]+)", h)
        if not m:
            raise ApiError("no video for film %s" % fid)
        return m.group(1)

    def exists(self, name):
        try:
            r = self.session.head(hls(name), timeout=TIMEOUT)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def stream(self, fid, english=True):
        """(HLS URL, english): the film's stream -- with English subtitles
        when asked and there is one, else the other version."""
        name = self.stream_file(fid)
        base, _, lang = name.rpartition("_")
        if base and lang in ("en", "jp"):
            want = "en" if english else "jp"
            if lang != want and self.exists("%s_%s" % (base, want)):
                name, lang = "%s_%s" % (base, want), want
        return self.best(hls(name)), lang == "en"

    def best(self, master):
        """The master playlist's best quality level. Kodi's own HLS reader
        opens every level of a master before it plays (about 20 s for four
        on a phone); given one level it starts in a second or two. The
        master when it can't be read."""
        try:
            r = self.session.get(master, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException:
            return master
        best, rate = master, -1
        lines = r.text.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"#EXT-X-STREAM-INF:.*?\bBANDWIDTH=(\d+)", line)
            if m and i + 1 < len(lines) and lines[i + 1].strip() and int(m.group(1)) > rate:
                best, rate = urljoin(r.url, lines[i + 1].strip()), int(m.group(1))
        return best


def hls(name):
    return "%s%s/hls/auto/master.m3u8" % (STREAMS, name)
