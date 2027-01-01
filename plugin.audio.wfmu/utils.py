from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
import queue
import re
import sys
import threading
import time
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup, NavigableString, Tag
import requests

# WFMU is fronted by Cloudflare; a browser-ish UA keeps us from being treated
# as a suspicious scraper.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36 plugin.audio.wfmu"
)


def build_url(query):
    base_url = sys.argv[0]
    return base_url + "?" + urlencode(query)


# One session so the background offset lookups reuse connections.
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": USER_AGENT})


def get_page(url) -> BeautifulSoup:
    response = _SESSION.get(url, timeout=20)
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser")


playlist_hrefs = re.compile(r"^/playlists/[A-Z]{2,4}$")


def is_playlist_anchor(tag: Tag) -> bool:
    return (
        tag.name == "a"
        and "href" in tag.attrs
        and playlist_hrefs.search(tag.attrs["href"]) is not None
    )


def is_djs_playlists_header(tag: Tag) -> bool:
    return tag.name == "b" and tag.get_text() == "DJ Playlists & Archives"


@dataclass
class PlaylistLink:
    title: str
    description: str
    source: str


@dataclass
class EpisodeMediaLink:
    date: datetime
    title: str
    # A page that still has to be resolved to a playable media URL. Either a
    # legacy /listen.m3u playlist or a /flashplayer.php (AccuPlayer) link.
    source: str
    playlist: str


def resolve_media(url: str, timeout: int = 20) -> Tuple[Optional[str], int]:
    """Resolve a listen link to ``(media_url, start_offset_seconds)``.

    ``/listen.m3u`` returns a one-line m3u playlist (already offset by the
    server for shared archives); ``/flashplayer.php`` redirects to the
    AccuPlayer page, which embeds the media URL and the show's offset within a
    shared archive. Returns ``(None, 0)`` when no media can be found.
    """
    if "/flashplayer.php" in url:
        query = parse_qs(urlparse(url).query)
        show = (query.get("show") or [""])[0]
        archive = (query.get("archive") or [""])[0]
        if show and archive:
            # Skip the flashplayer -> archiveplayer redirect.
            url = f"{WFMU_BASE}/archiveplayer/?show={show}&archive={archive}"
    response = _SESSION.get(url, timeout=timeout)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "")
    body = response.text.strip()
    if "mpegurl" in content_type or body.startswith(("#EXTM3U", "http")):
        for line in body.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line, 0
        return None, 0
    page = BeautifulSoup(response.text, "html.parser")
    return media_url_from_player_page(page), player_start_offset(page)


def _safe_resolve(source: str) -> Tuple[Optional[str], int]:
    try:
        return resolve_media(source, timeout=5)
    except Exception:  # noqa: BLE001 - a single failure must not fail the batch
        return None, 0


def resolve_media_many(sources, monitor, workers: int = 16, limit: int = 8) -> dict:
    """Resolve several listen links at once, for at most ``limit`` seconds.

    Returns ``{source: (media_url, start_offset)}``. Used when building a
    listing so episodes can be handed to Kodi as direct media items (Kodi
    honours StartOffset on a plain item, unlike a plugin-resolved one).

    Plain daemon threads, not a pool: a lookup that does not answer must not
    hold Kodi's exit, and ``monitor`` stops the wait when Kodi quits. Episodes
    that are not looked up in time keep their plugin url and are resolved on
    play.
    """
    todo = queue.SimpleQueue()
    for source in dict.fromkeys(source for source in sources if source):
        todo.put(source)
    found = {}
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            try:
                source = todo.get_nowait()
            except queue.Empty:
                return
            found[source] = _safe_resolve(source)

    threads = [
        threading.Thread(target=worker, daemon=True)
        for _ in range(min(workers, todo.qsize()))
    ]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline and any(t.is_alive() for t in threads):
        if monitor.waitForAbort(0.1):
            break
    stop.set()
    return dict(found)


def resolve_media_url(url: str) -> Optional[str]:
    """Resolve a listen link to a playable URL (offset appended as ``#t=``)."""
    media, offset = resolve_media(url)
    if media and offset:
        return f"{media}#t={offset}"
    return media


def media_url_from_player_page(page: BeautifulSoup) -> Optional[str]:
    """Extract the playable media URL from an AccuPlayer page."""
    player = page.find(id="audio-player")
    if player is None:
        return None
    return player.attrs.get("src") or None


def player_start_offset(page: BeautifulSoup) -> int:
    """Seconds into the media file where this show/segment begins.

    Archives can be shared between episodes, in which case the AccuPlayer
    records the show start as ``data-offset`` (and an optional
    ``data-starttime`` for playlist segments).
    """
    body = page.find("body")
    if body is None:
        return 0

    def as_int(attr: str) -> int:
        try:
            return int(body.attrs.get(attr, 0))
        except (TypeError, ValueError):
            return 0

    return as_int("data-offset") + as_int("data-starttime")


whitespace_dash = re.compile(r"[\s\-]+")
starting_with_the = re.compile(r"^The ")


# WFMU episode dates are rendered as e.g. "May 8, 2023".
_MONTHS = {
    "January": 1,
    "February": 2,
    "March": 3,
    "April": 4,
    "May": 5,
    "June": 6,
    "July": 7,
    "August": 8,
    "September": 9,
    "October": 10,
    "November": 11,
    "December": 12,
}


def parse_episode_date(text: str) -> datetime:
    """Parse an episode date such as ``"May 8, 2023"``.

    Deliberately avoids ``datetime.strptime``: its lazy ``_strptime`` hook is
    unreliable inside Kodi's embedded interpreter, where it raises
    ``TypeError: 'NoneType' object is not callable`` once an addon has been
    re-invoked a few times. The format is fixed, so a direct construction is
    both simpler and dependable.
    """
    month_name, day, year = text.replace(",", "").split()
    return datetime(int(year), _MONTHS[month_name], int(day))


WFMU_BASE = "https://wfmu.org"
# Per-show metadata, generated by tools/build_show_index.py and shipped inside
# the add-on (an add-on rule: do not fetch this from the author's own server).
SHOWS_INDEX_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "resources", "shows.json"
)

_UI_IMAGE = re.compile(r"(/Gfx/|playbuttont|star_|feed-icon|favicon)", re.I)
_TITLE_SUFFIX = re.compile(r"\s*:?\s*(Playlists and Archives|Archives)\s*$", re.I)
_HEADER_JUNK = re.compile(
    r"On\s+WFMU\s*\|.*?(?:k MP3|wfmu\.org)|"
    r"WFMU LIVE Audio Streams.*?(?:k MP3|Get help\)\s*:?)|"
    r"View\s+[^.]*?'s profile|"
    r"Also available as an MP3 podcast.*?page\s*\.|"
    r"More info at our Podcast Central page\s*\.?|"
    r"Click Here to (?:Listen|subscribe)[^.]*\.?|"
    r"RSS feeds.*?MP3 archives feed|"
    r"Playlists and Archives|"
    r"\|\s*\d+k (?:AAC|MP3)|"
    r"\b\d+k (?:AAC|MP3)\b",
    re.I | re.S,
)
_HEADER_NOISE = re.compile(
    r"Playlists and Archives|WFMU LIVE|\d+k AAC|\d+k MP3|RSS feeds|"
    r"View .{0,40} profile|On\s+WFMU\s*\||Get help|<div|href=|http%3A",
    re.I,
)


@dataclass
class ShowMetadata:
    title: str = ""
    host: str = ""
    description: str = ""
    image: str = ""


def _header_nodes(show_page: BeautifulSoup):
    """Elements between the show heading and the episode list."""
    showlist = show_page.find(class_="showlist")
    start = show_page.find("h2") or show_page.body or show_page
    for node in start.next_elements:
        if showlist is not None and node is showlist:
            break
        yield node


def _clean_description(text: str, title: str = "") -> str:
    text = re.sub(r"\s+", " ", text)
    if title:
        text = text.replace(title, " ")
    text = _HEADER_JUNK.sub(" ", text)
    text = re.sub(r"^(?:Archives|Playlists and Archives)\b\s*", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip(" -:|")


def _header_description(show_page: BeautifulSoup, title: str) -> str:
    parts = [
        re.sub(r"\s+", " ", str(node)).strip()
        for node in _header_nodes(show_page)
        if isinstance(node, NavigableString)
        and str(node).strip()
        and getattr(node.parent, "name", None) not in ("script", "style")
    ]
    return _clean_description(" ".join(parts), title)


def parse_show_metadata(show_page: BeautifulSoup, base: str = WFMU_BASE) -> ShowMetadata:
    """Extract a show's title, host, description and artwork from its page.

    The blurb lives in ``div.everything`` on most pages; the rest only expose
    it as loose header text, so it is best-effort and empty when it cannot be
    read cleanly.
    """
    title = ""
    heading = show_page.find("h2")
    if heading is not None:
        title = _TITLE_SUFFIX.sub(
            "", re.sub(r"\s+", " ", heading.get_text(" ", strip=True))
        ).strip(" :")
    host = ""
    match = re.search(r"\bwith\s+(.+)$", title)
    if match:
        host = match.group(1).strip()

    description = ""
    everything = show_page.find("div", class_="everything")
    if everything is not None:
        for paragraph in everything.find_all("p"):
            candidate = _clean_description(paragraph.get_text(" ", strip=True))
            if len(candidate) > 15 and not _HEADER_NOISE.search(candidate):
                description = candidate
                break
    if not description:
        candidate = _header_description(show_page, title)
        if len(candidate) > 15 and not _HEADER_NOISE.search(candidate):
            description = candidate

    image = ""
    meta = show_page.find("meta", attrs={"property": "og:image"})
    if meta is not None and meta.get("content"):
        image = meta["content"].strip()
    if not image:
        for node in _header_nodes(show_page):
            if getattr(node, "name", None) == "img":
                src = node.get("src", "")
                if src and not _UI_IMAGE.search(src):
                    image = src
                    break
    if image:
        image = urljoin(base, image)
    return ShowMetadata(title=title, host=host, description=description, image=image)


def load_show_index() -> dict:
    """Read the per-show metadata index shipped with the add-on."""
    try:
        with open(SHOWS_INDEX_FILE, encoding="utf-8") as index:
            data = json.load(index)
    except (OSError, ValueError):
        return {}
    shows = data.get("shows") if isinstance(data, dict) else None
    return shows if isinstance(shows, dict) else {}


_year_playlists = re.compile(r"^\d{4} playlists$")


def parse_show_subpages(show_page: BeautifulSoup) -> List[PlaylistLink]:
    """Find links to a show's per-year archive pages.

    Older WFMU programmes list only the current year on their main page and
    link the rest as e.g. ``2021 playlists``; without these the show looks
    almost empty.
    """
    subpages: List[PlaylistLink] = []
    seen = set()
    for anchor in show_page.find_all(name="a", href=True):
        href = anchor.attrs["href"]
        label = anchor.get_text().strip()
        if not _year_playlists.match(label):
            continue
        if not href.startswith("/playlists/") or href in seen:
            continue
        seen.add(href)
        subpages.append(PlaylistLink(title=label, description="", source=href))
    return subpages


_MONTH_NAMES = {number: name for name, number in _MONTHS.items()}
_MONTH_PATTERN = "|".join(_MONTHS)
_FULL_DATE = re.compile(r"\b(" + _MONTH_PATTERN + r")\s+(\d{1,2}),?\s+(\d{4})\b")
_MONTH_DAY = re.compile(r"\b(" + _MONTH_PATTERN + r")\s+(\d{1,2})\b")
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[./](\d{1,2})[./](\d{2,4})\b")
_YEAR = re.compile(r"\b(19\d{2}|20\d{2})\b")
# How far back to look for the very first episode's metadata.
_HEADER_WINDOW = 200


def is_listen_link(href: str) -> bool:
    """True for links that resolve to a playable archive.

    ``/flashplayer.php`` (the AccuPlayer pop-up) is used by current pages;
    older ones also offer ``/listen.m3u?...&archive=...``. Plain live-stream
    m3u links carry no archive id and are ignored.
    """
    return href.startswith("/flashplayer.php") or (
        href.startswith("/listen.m3u") and "archive=" in href
    )


def _valid_date(year, month, day) -> Optional[tuple]:
    """Return ``(year, month, day)`` or None if it is not a real date."""
    try:
        datetime(year, month, day)
    except (TypeError, ValueError):
        return None
    return (year, month, day)


def date_from_text(text: str, current_year: Optional[int]):
    """Best-effort episode date from the text around a listen link.

    Understands ``May 8, 2023``, numeric ``11.26.14`` and a month/day with no
    year (``July 24:``), the year then coming from a nearby year heading.
    Returns ``None`` for impossible dates such as ``February 30, 2020``.
    """
    match = None
    for match in _FULL_DATE.finditer(text):
        pass
    if match:
        return _valid_date(
            int(match.group(3)), _MONTHS[match.group(1)], int(match.group(2))
        )
    for match in _NUMERIC_DATE.finditer(text):
        pass
    if match:
        year = int(match.group(3))
        if year < 100:
            year += 2000 if year <= datetime.now().year % 100 else 1900
        return _valid_date(year, int(match.group(1)), int(match.group(2)))
    for match in _MONTH_DAY.finditer(text):
        pass
    if match:
        years = _YEAR.findall(text)
        year = int(years[-1]) if years else current_year
        if year:
            return _valid_date(year, _MONTHS[match.group(1)], int(match.group(2)))
    return None


def episode_metadata(window, current_year):
    """Pull ``(date, title, playlist, year)`` out of one episode's nodes."""
    chunks = []
    title = ""
    playlist = ""
    for node in window:
        parent = getattr(node, "parent", None)
        parent_name = getattr(parent, "name", None)
        if parent_name == "b" or (parent_name == "a" and parent.attrs.get("href")):
            continue  # already covered by the parent label
        if isinstance(node, NavigableString):
            text = str(node).strip()
        elif isinstance(node, Tag) and node.name in ("a", "b"):
            text = node.get_text(" ", strip=True)
        else:
            continue
        if not text:
            continue
        chunks.append(text)
        if date_from_text(text, current_year) is not None:
            # A new episode starts here; do not carry an earlier title over
            # (an untitled episode must not inherit the previous one's title).
            title = ""
        if isinstance(node, Tag) and node.name == "b" and not _YEAR.fullmatch(text):
            title = text
        if isinstance(node, Tag) and node.name == "a" and "/playlists/shows/" in node.attrs.get("href", ""):
            playlist = "https://wfmu.org" + node.attrs["href"]
    text = " ".join(chunks)
    years = _YEAR.findall(text)
    return (
        date_from_text(text, current_year),
        title,
        playlist,
        int(years[-1]) if years else current_year,
    )


def _parse_playable_episodes(show_page: BeautifulSoup) -> List[EpisodeMediaLink]:
    """Episodes that expose a listen link (an actual archive to play).

    WFMU uses several generations of markup: ``<ul>`` lists, layout tables and
    hand-written ``<div class="showlist">`` blocks, some without any
    ``KDBepisode`` markers. Rather than depend on any of that, episodes are
    located by their listen link -- the date, title and playlist link always
    come before it, so the nodes between one listen link and the next describe
    exactly one episode.
    """
    scope = show_page.find(class_="showlist") or show_page
    nodes = list(scope.descendants)
    positions = {id(node): index for index, node in enumerate(nodes)}
    listen_links = [
        node
        for node in nodes
        if isinstance(node, Tag)
        and node.attrs.get("href")
        and is_listen_link(node.attrs["href"])
    ]

    episodes: List[EpisodeMediaLink] = []
    current: Optional[EpisodeMediaLink] = None
    current_year: Optional[int] = None
    for index, anchor in enumerate(listen_links):
        end = positions[id(anchor)]
        previous = listen_links[index - 1] if index else None
        start = (
            positions[id(previous)] + 1
            if previous is not None
            else max(0, end - _HEADER_WINDOW)
        )
        date, title, playlist, current_year = episode_metadata(
            nodes[start:end], current_year
        )
        href = anchor.attrs["href"]
        if date is not None:
            if current is not None:
                episodes.append(current)
            year, month, day = date
            current = EpisodeMediaLink(
                date=datetime(year, month, day),
                title=title or f"{_MONTH_NAMES[month]} {day}, {year}",
                source="https://wfmu.org" + href,
                playlist=playlist,
            )
        elif current is None:
            # A listen link with no episode metadata before it (e.g. a live
            # stream); nothing to attach it to.
            continue
        # Some episodes expose both an m3u and an AccuPlayer link; the latter
        # resolves to a cleaner URL, so upgrade to it when we see one.
        if href.startswith("/flashplayer.php") and not current.source.startswith(
            "https://wfmu.org/flashplayer.php"
        ):
            current.source = "https://wfmu.org" + href
    if current is not None:
        episodes.append(current)
    return episodes


def _preferred_listen_href(nodes) -> str:
    """First AccuPlayer link among ``nodes``, else the first other listen link."""
    other = ""
    for node in nodes:
        if not isinstance(node, Tag) or node.name != "a":
            continue
        href = node.attrs.get("href", "")
        if href.startswith("/flashplayer.php"):
            return href
        if not other and is_listen_link(href):
            other = href
    return other


def _episodes_from_spans(show_page: BeautifulSoup) -> List[EpisodeMediaLink]:
    """List every episode the page shows, even those with no archive.

    Some shows (e.g. Alan Watts Lecture Series) list dated episodes with no
    listen link at all; without this they look completely empty. Their
    ``source`` is left empty so the UI can show them as unavailable.
    """
    scope = show_page.find(class_="showlist") or show_page
    nodes = list(scope.descendants)
    positions = {id(node): index for index, node in enumerate(nodes)}
    spans = [
        node
        for node in nodes
        if isinstance(node, Tag)
        and node.name == "span"
        and "KDBepisode" in (node.get("class") or [])
    ]
    episodes: List[EpisodeMediaLink] = []
    for index, span in enumerate(spans):
        start = positions[id(span)]
        end = (
            positions[id(spans[index + 1])] if index + 1 < len(spans) else len(nodes)
        )
        window = nodes[start:end]
        date, title, playlist, _ = episode_metadata(window, None)
        if date is None:
            continue
        year, month, day = date
        href = _preferred_listen_href(window)
        episodes.append(
            EpisodeMediaLink(
                date=datetime(year, month, day),
                title=title or f"{_MONTH_NAMES[month]} {day}, {year}",
                source=("https://wfmu.org" + href) if href else "",
                playlist=playlist,
            )
        )
    return episodes


def parse_show_page(show_page: BeautifulSoup) -> List[EpisodeMediaLink]:
    """Parse a show's episode list, preferring episodes that can be played.

    Falls back to listing dated episodes that have no archive, so a show WFMU
    has on record does not appear as an empty folder.
    """
    episodes = _parse_playable_episodes(show_page)
    if episodes:
        return episodes
    return _episodes_from_spans(show_page)


def parse_shows_page(shows_page: BeautifulSoup) -> List[PlaylistLink]:
    shows: List[PlaylistLink] = []
    try:
        dj_archives = (
            shows_page.find(is_djs_playlists_header)
            .find_parent(name="font")  # type: ignore
            .find_next_sibling(name="ul")  # type: ignore
            .find_all(is_playlist_anchor)  # type: ignore
        )
    except AttributeError:
        return []
    for dj in dj_archives:
        dj_data = dj.find_parent(name="font")
        shows.append(
            PlaylistLink(
                title=dj_data.find("b").get_text(),
                description=whitespace_dash.sub(" ", dj.previous_sibling).strip(),
                source=dj.attrs["href"],
            )
        )
    return sorted(shows, key=lambda playlist: starting_with_the.sub("", playlist.title))
