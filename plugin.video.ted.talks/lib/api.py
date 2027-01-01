"""TED (ted.com) through the GraphQL API its own website uses, plus the two
lists the website renders server-side. See docs/recon.md.

* graphql.ted.com (no account; introspection is off, so the fields below are
  the ones confirmed to exist):
  - videos(first, after, language)      newest talks, cursor paging
  - topic(slug) { videos(first, after) } a topic's talks
  - playlists(first, after); playlist(slug) { videos { nodes } }
  - search(q, page, perPage)            SearchTalk results, page paging
  - video(slug) { playerData }          JSON: an HLS master (every subtitle
                                        language as a track) and MP4s
* www.ted.com/topics and /speakers?page=N: the A-Z topic list and the speaker
  directory, read from the pages' __NEXT_DATA__.

The ted.com scraping the Kodi-repository add-on (5.0.0) did no longer works:
the talk page's talkPage.init data, /watch/topics and the old list markup are
gone, and its RSS feed is now TED's audio podcast.

No Kodi imports, so tools/ can drive it from plain Python.
"""

import json
import re

import requests

GQL = "https://graphql.ted.com/"
SITE = "https://www.ted.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
PER_PAGE = 24
VIDEO_FIELDS = ("id slug title description duration presenterDisplayName publishedAt recordedOn videoContext "
                "viewedCount featured hasDubbedStreams type { name } "
                "primaryImageSet { url aspectRatioName } topics { nodes { name slug } } "
                "speakers { nodes { slug firstname middlename lastname photoUrl whoTheyAre } }")


class ApiError(Exception):
    pass


def image(talk, ratio="16x9"):
    """A talk's image in the wanted aspect ratio (16x9 thumbnails, 4x3 posters)."""
    images = talk.get("primaryImageSet") or []
    for img in images:
        if img.get("aspectRatioName") == ratio and img.get("url"):
            return img["url"]
    return images[0].get("url", "") if images else (talk.get("thumb") or "")


def speaker_names(talk):
    """['Ken Robinson', ...] from a talk's speakers, or its presenter name."""
    names = []
    for s in ((talk.get("speakers") or {}).get("nodes") or []) if isinstance(talk.get("speakers"), dict) else []:
        name = " ".join(p for p in (s.get("firstname"), s.get("middlename"), s.get("lastname")) if p)
        if name:
            names.append(name)
    if not names and isinstance(talk.get("speakers"), list):
        names = [str(s) for s in talk["speakers"] if s]
    if not names and talk.get("presenterDisplayName"):
        names = [talk["presenterDisplayName"]]
    return names


def speaker_people(talk):
    """[(name, photo url, who they are)] of a talk's speakers."""
    out = []
    conn = talk.get("speakers")
    for s in (conn.get("nodes") or []) if isinstance(conn, dict) else []:
        name = " ".join(p for p in (s.get("firstname"), s.get("middlename"), s.get("lastname")) if p)
        if name:
            out.append((name, s.get("photoUrl") or "", re.sub(r"<[^>]+>", "", s.get("whoTheyAre") or "").strip()))
    return out


def kind(talk):
    """'TED Stage Talk', 'TED-Ed', 'Podcast (audio only)' ..."""
    return ((talk.get("type") or {}).get("name") or "").strip()


def dubbed_streams(player):
    """{language code: HLS master} of a talk's dubbed versions (AI-dubbed
    'Multilingual TED Talks')."""
    streams = player.get("dubbedVideoStreams") or {}
    return {k: v for k, v in streams.items() if isinstance(v, str) and v.startswith("http")} \
        if isinstance(streams, dict) else {}


def pick_streams(player):
    """(hls master, best MP4) from a talk's playerData."""
    res = player.get("resources") or {}
    hls = (res.get("hls") or {}).get("stream") or ""
    mp4s = sorted(res.get("h264") or [], key=lambda f: f.get("bitrate") or 0)
    return hls, (mp4s[-1].get("file") if mp4s else "")


class Ted(object):

    def __init__(self, session=None, log=None, language="en"):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA, "Origin": SITE, "Referer": SITE + "/"})
        self.log = log or (lambda msg: None)
        self.language = language or "en"

    # -- plumbing -------------------------------------------------------------

    def _gql(self, query, variables=None):
        r = self.s.post(GQL, json={"query": query, "variables": variables or {}}, timeout=25)
        try:
            body = r.json()
        except ValueError:
            raise ApiError("GraphQL %s: not JSON" % r.status_code)
        if body.get("errors") and not body.get("data"):
            raise ApiError("GraphQL: %s" % "; ".join(str(e.get("message") if isinstance(e, dict) else e)
                                                     for e in body["errors"])[:300])
        if body.get("errors"):
            self.log("GraphQL partial answer: %s" % str(body["errors"])[:300])
        return body.get("data") or {}

    def _page_data(self, path):
        """A ted.com page's server-rendered props (its __NEXT_DATA__)."""
        r = self.s.get(SITE + path, timeout=25)
        if not r.ok:
            raise ApiError("%s: %s" % (path, r.status_code))
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            raise ApiError("%s: no page data" % path)
        return ((json.loads(m.group(1)).get("props") or {}).get("pageProps") or {})

    @staticmethod
    def _args(**kw):
        """GraphQL arguments written inline (introspection is off, so the
        argument types -- String, ID, enum -- are not known for sure; a
        literal fits whichever it is). Strings are JSON-escaped."""
        out = []
        for k, v in kw.items():
            if v is None:
                continue
            out.append("%s: %s" % (k, json.dumps(v) if isinstance(v, str) else int(v)))
        return ", ".join(out)

    @staticmethod
    def _edges(conn):
        conn = conn or {}
        items = [e.get("node") for e in conn.get("edges") or [] if e.get("node")] or list(conn.get("nodes") or [])
        info = conn.get("pageInfo") or {}
        return items, (info.get("endCursor") if info.get("hasNextPage") else None)

    # -- lists ----------------------------------------------------------------

    def newest(self, after=None):
        """(talks, cursor of the next page or None), newest first."""
        data = self._gql("{ videos(%s) { edges { node { %s } } pageInfo { hasNextPage endCursor } } }"
                         % (self._args(first=PER_PAGE, after=after, language=self.language), VIDEO_FIELDS))
        return self._edges(data.get("videos"))

    def topics(self):
        """[(name, slug)] of every topic, A-Z (ted.com/topics)."""
        out = []
        for group in self._page_data("/topics").get("list") or []:
            for t in group.get("items") or []:
                if t.get("slug"):
                    out.append((t.get("name") or t["slug"], t["slug"]))
        return out

    def topic_talks(self, slug, after=None):
        data = self._gql("{ topic(%s) { name videos(%s) { edges { node { %s } } pageInfo { hasNextPage endCursor } } } }"
                         % (self._args(slug=slug), self._args(first=PER_PAGE, after=after), VIDEO_FIELDS))
        return self._edges((data.get("topic") or {}).get("videos"))

    def playlists(self, after=None):
        data = self._gql("{ playlists(%s) { edges { node { slug title description } } pageInfo { hasNextPage endCursor } } }"
                         % self._args(first=PER_PAGE, after=after))
        return self._edges(data.get("playlists"))

    def playlist_talks(self, slug):
        data = self._gql("{ playlist(%s) { title description videos { nodes { %s } } } }"
                         % (self._args(slug=slug), VIDEO_FIELDS))
        return list(((data.get("playlist") or {}).get("videos") or {}).get("nodes") or [])

    def ribbons(self):
        """[(name, talks)] of ted.com's home-page rows ("Editor's Picks",
        "Multilingual TED Talks ..."): curated, only on the page."""
        out = []
        for rb in self._page_data("/").get("programmerRibbons") or []:
            if rb.get("live") is False:
                continue
            talks = [n.get("video") for n in ((rb.get("slots") or {}).get("nodes") or []) if (n.get("video") or {}).get("slug")]
            if rb.get("name") and talks:
                out.append((rb["name"].strip(), talks))
        return out

    def ribbon_talks(self, index, name):
        """One home-page row's talks, completed (see complete())."""
        rows = self.ribbons()
        talks = next((t for n, t in rows if n == name), None) or (rows[index][1] if index < len(rows) else [])
        return self.complete(list(talks))

    def related(self, slug):
        """Talks like this one (the talk page's 'Watch next')."""
        data = self._gql("{ video(%s) { relatedVideos { %s } } }" % (self._args(slug=slug), VIDEO_FIELDS))
        return list((data.get("video") or {}).get("relatedVideos") or [])

    def speakers(self, page=1):
        """([{slug, fullName, avatar, description}], more) from the speaker
        directory (30 a page)."""
        d = self._page_data("/speakers?page=%d" % page).get("directory") or {}
        info = d.get("pageInfo") or {}
        return list(d.get("speakers") or []), bool(info.get("hasNextPage"))

    def search(self, query, page=1):
        """(talks, more). Search results carry no image or duration, so a
        page's talks are completed in one batched video() query."""
        data = self._gql("{ search(%s) { results { ... on SearchTalk { slug title description speakers publishedAt } }"
                         " pageInfo { page pageCount } } }" % self._args(q=query, page=page, perPage=PER_PAGE))
        res = data.get("search") or {}
        talks = [t for t in res.get("results") or [] if t.get("slug")]
        info = res.get("pageInfo") or {}
        return self.complete(talks), (info.get("page") or page) < (info.get("pageCount") or 0)

    def complete(self, talks):
        """Every field a talk node has (VIDEO_FIELDS), in one query, for
        talks from lists that carry fewer: search results (no images,
        speakers as names) and the home-page rows (no speaker photos or
        bios, no recording date, no audio)."""
        slugs = [t["slug"] for t in talks]
        if not slugs:
            return talks
        parts = " ".join('v%d: video(%s) { %s }' % (i, self._args(slug=s), VIDEO_FIELDS) for i, s in enumerate(slugs))
        try:
            data = self._gql("{ %s }" % parts)
        except (ApiError, requests.RequestException) as exc:
            self.log("search details: %r" % (exc,))
            return talks
        for i, t in enumerate(talks):
            full = data.get("v%d" % i) or {}
            t.update({k: v for k, v in full.items() if v not in (None, "", [], {})})
        return talks

    def speaker_talks(self, name, pages=3):
        """A speaker's talks: a search for their name, keeping talks they
        give (ted.com's speaker pages carry no talk list)."""
        out, want = [], name.strip().lower()
        for page in range(1, pages + 1):
            talks, more = self.search(name, page)
            out += [t for t in talks if any(want == s.strip().lower() for s in speaker_names(t))]
            if not more:
                break
        return out

    # -- playback -------------------------------------------------------------

    def player(self, slug):
        """A talk's playerData (title, duration, thumb, resources ...)."""
        data = self._gql("{ video(%s) { title description playerData } }" % self._args(slug=slug))
        video = data.get("video") or {}
        if not video.get("playerData"):
            raise ApiError("no player data for %s" % slug)
        player = json.loads(video["playerData"])
        player.setdefault("description", video.get("description") or "")
        return player
