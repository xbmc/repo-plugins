"""Fawesome for Kodi: router and ListItem building."""

import json
import os
import re
import sys
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests
import xbmc
import xbmcgui
import xbmcplugin

from lib import iptv
from lib import kodiutils as ku
from lib import selftest
from lib.live import LiveApi, LiveError, now_on
from lib.api import (FawesomeApi, FawesomeError, LICENSE_URL, cast_names, coming_soon, is_episode, kind,
                     skip_markers, stream_for, subtitle_tracks, trailer)

SUBTITLE_DIR = "subtitles"
# Hand-off to service.py (Skip Buttons): the title now starting, its intro /
# credits markers and the next episode's node_id.
PLAYING_PROP = "fawesome.playing"
# The next episode, looked up after playback has started (see hand_off).
NEXT_PROP = "fawesome.next"

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.fawesome/"
STATE_FILE = "state.json"
# Menu sections that are not on-demand catalogue on the website.
SKIP_SECTIONS = ("live",)


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode(kw)


def device_id():
    dev = ku.get_setting("device_id")
    if not dev:
        dev = str(uuid.uuid4())
        ku.set_setting("device_id", dev)
    return dev


def get_live():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return LiveApi(device_id(), cache_dir=ku.profile_dir(), log=log)


def get_api():
    state = ku.read_json(STATE_FILE, {}) or {}
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return FawesomeApi(device_id(), state=state, log=log)


def save_state(api):
    ku.write_json(STATE_FILE, api.state)


# -- ListItem mapping ----------------------------------------------------------

def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _year(item):
    m = re.search(r"\b(19|20)\d\d\b", item.get("release_date") or "")
    return int(m.group(0)) if m else 0


def _list(v):
    if isinstance(v, list):
        return [str(x).strip() for x in v if x and str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [x.strip() for x in v.split(",") if x.strip()]
    return []


def _art(item):
    poster = (item.get("bg_image_portrait") or item.get("main_picture") or item.get("hd_image_portrait") or
              item.get("hd_image") or "")
    land = (item.get("bg_image_landscape") or item.get("hero_image") or
            item.get("hd_image_landscape") or item.get("bgimage") or "")
    art = {"poster": poster, "thumb": land or poster, "fanart": land,
           "landscape": land, "icon": poster or land}
    logo = item.get("content_logo")
    if logo and str(logo).startswith("http"):
        art["clearlogo"] = logo
    return {k: v for k, v in art.items() if v}


def _clean_title(item):
    title = item.get("title") or item.get("name") or ""
    ep = (item.get("episode_title") or "").strip()
    if _int(item.get("episode")) and ep:
        return ep
    return title


def _date(iso):
    """'2026-12-01' -> 'Tue 01 Dec' (as the website shows it, short)."""
    try:
        import time
        return time.strftime("%a %d %b", time.strptime(iso, "%Y-%m-%d"))
    except ValueError:
        return iso


def _flag(v):
    return str(v).strip().lower() in ("true", "1", "yes")


def badge(item):
    """What the website overlays on a title, for the label: COMING SOON (with
    its date), LEAVING SOON, NEW."""
    soon = coming_soon(item)
    if soon:
        return "[COLOR gray]%s[/COLOR]" % (ku.localize(32150) if soon == "soon"
                                           else ku.localize(32151) % _date(soon))
    if _flag(item.get("leaving_soon")):
        return "[COLOR orange]%s[/COLOR]" % ku.localize(32152)
    if _flag(item.get("new_overlay")) or _flag(item.get("new_episode_overlay")):
        return "[COLOR lime]%s[/COLOR]" % ku.localize(32153)
    return ""


def video_item(item, label=True):
    title = _clean_title(item)
    mark = badge(item) if label else ""
    li = xbmcgui.ListItem("%s  %s" % (mark, title) if mark else title, offscreen=True)
    li.setArt(_art(item))
    tag = li.getVideoInfoTag()
    season, episode = _int(item.get("season")), _int(item.get("episode"))
    tag.setMediaType("episode" if episode else "movie")
    tag.setTitle(title)
    plot = item.get("description") or ""
    soon = coming_soon(item)
    if soon:
        plot = (ku.localize(32154) % (_date(soon) if soon != "soon" else ku.localize(32150))) + \
            ("\n\n" + plot if plot else "")
    tag.setPlot(plot)
    if item.get("series_name") and episode:
        tag.setTvShowTitle(item["series_name"])
    if season:
        tag.setSeason(season)
    if episode:
        tag.setEpisode(episode)
    if _int(item.get("runtime")):
        tag.setDuration(_int(item.get("runtime")))
    if _year(item):
        tag.setYear(_year(item))
    genres = _list(item.get("content_genre")) or _list(item.get("primary_genre"))
    if genres:
        tag.setGenres(genres)
    moods = _list(item.get("mood_tags"))
    if moods:
        tag.setTags(moods)  # 'Touching, Romantic' -- the website's mood tags
    directors = _list(item.get("directors"))
    if directors:
        tag.setDirectors(directors)
    actors = cast_names(item)
    if actors:
        tag.setCast([xbmc.Actor(a) for a in actors])
    if trailer(item)[0] and item.get("node_id"):
        tag.setTrailer(url_for(action="trailer", nid=item["node_id"]))
    if item.get("age_appropriate_rating"):
        tag.setMpaa(str(item["age_appropriate_rating"]))
    li.setProperty("IsPlayable", "true")
    return li


def folder_item(item):
    title = item.get("title") or item.get("name") or ""
    li = xbmcgui.ListItem(title, offscreen=True)
    art = _art(item)
    if item.get("image") and not item["image"].endswith("/public/"):
        art.setdefault("thumb", item["image"])
    li.setArt(art)
    tag = li.getVideoInfoTag()
    tag.setTitle(title)
    tag.setPlot(item.get("description") or "")
    if item.get("series_name"):
        tag.setMediaType("tvshow")
        tag.setTvShowTitle(item["series_name"])
    return li


def add_items(items, in_mylist=False):
    """Add API items (videos and folders) to the directory; return content type."""
    episodes = movies = shows = 0
    for it in items:
        k = kind(it)
        if k == "video":
            if not it.get("node_id"):
                continue
            li = video_item(it)
            nid = it["node_id"]
            menu = []
            if trailer(it)[0]:
                menu.append((ku.localize(32155), "PlayMedia(%s)" % url_for(action="trailer", nid=nid)))
            menu.append((ku.localize(32156), "Container.Update(%s)" % url_for(action="similar", nid=nid)))
            if in_mylist:
                menu.append((ku.localize(32122), "RunPlugin(%s)" % url_for(action="queue_remove", nid=nid)))
            else:
                menu.append((ku.localize(32121), "RunPlugin(%s)" % url_for(action="queue_add", nid=nid)))
            li.addContextMenuItems(menu)
            if _int(it.get("episode")):
                episodes += 1
            else:
                movies += 1
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", nid=it["node_id"]), li, False)
        elif k == "folder":
            li = folder_item(it)
            if it.get("series_name"):
                shows += 1
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="open", url=it["url"],
                                                        title=it.get("title") or ""), li, True)
    if episodes and episodes >= movies:
        return "episodes"
    if movies:
        return "movies"
    if shows:
        return "tvshows"
    return "files"


def next_page(**kw):
    li = xbmcgui.ListItem(ku.localize(32100), offscreen=True)
    xbmcplugin.addDirectoryItem(HANDLE, url_for(**kw), li, True)


def end(content="videos", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


# -- routes -------------------------------------------------------------------

def root(api):
    li = xbmcgui.ListItem(ku.localize(32130), offscreen=True)
    li.setArt({"icon": "DefaultTVShows.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="live"), li, True)
    for sec in api.sections():
        if sec["name"].strip().lower() in SKIP_SECTIONS:
            continue
        li = xbmcgui.ListItem(sec["name"], offscreen=True)
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="section", parent=sec["name"]), li, True)
    li = xbmcgui.ListItem(ku.localize(32157), offscreen=True)
    li.setArt({"icon": "DefaultMovies.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="popular"), li, True)
    li = xbmcgui.ListItem(ku.localize(32120), offscreen=True)
    li.setArt({"icon": "DefaultPlaylist.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="mylist"), li, True)
    li = xbmcgui.ListItem(ku.localize(32101), offscreen=True)
    li.setArt({"icon": "DefaultAddonsSearch.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="search"), li, True)
    end("files")


def live_channels(live, genre=None):
    """The live line-up: first the genres, then a genre's channels (genre
    "all" lists every channel)."""
    lineup = live.lineup()
    if genre is None:
        li = xbmcgui.ListItem(ku.localize(32131), offscreen=True)
        li.setArt({"icon": "DefaultTVShows.png"})
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="live", genre="all"), li, True)
        genres = sorted(set(ch["genre"] for ch in lineup if ch.get("genre")))
        for g in genres:
            n = sum(1 for ch in lineup if ch.get("genre") == g)
            li = xbmcgui.ListItem("%s (%d)" % (g, n), offscreen=True)
            li.setArt({"icon": "DefaultGenre.png"})
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="live", genre=g), li, True)
        return end("files")
    for ch in lineup:
        if genre != "all" and ch.get("genre") != genre:
            continue
        li = xbmcgui.ListItem(ch["name"], offscreen=True)
        li.setArt({"icon": ch.get("logo"), "thumb": ch.get("logo"), "poster": ch.get("logo"),
                   "fanart": ch.get("fanart") or ch.get("logo")})
        tag = li.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(ch["name"])
        tag.setPlot(ch.get("description") or "")
        if ch.get("genre"):
            tag.setGenres([ch["genre"]])
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_live", id=ch["id"]), li, False)
    end("videos", cache=False)


def play_live(live, cid):
    ch = live.channel(cid)
    url = live.stream(ch)
    title = ch["name"]
    plot = ch.get("description") or ""
    try:
        cur = now_on(live.guide(ch))
    except Exception as exc:  # noqa: BLE001  the guide is a nicety
        ku.log("live guide %s: %r" % (cid, exc))
        cur = None
    if cur:
        title = "%s - %s" % (ch["name"], cur["title"])
        plot = cur.get("description") or plot
    li = xbmcgui.ListItem(title, path=url, offscreen=True)
    li.setArt({"icon": ch.get("logo"), "thumb": ch.get("logo"), "fanart": ch.get("fanart") or ch.get("logo")})
    tag = li.getVideoInfoTag()
    tag.setMediaType("video")
    tag.setTitle(title)
    tag.setPlot(plot)
    li.setMimeType("application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    headers = "User-Agent=" + urllib.parse.quote(live.s.headers["User-Agent"])
    if ku.get_setting_bool("use_isa", True):
        li.setProperty("inputstream", "inputstream.adaptive")
        li.setProperty("inputstream.adaptive.manifest_type", "hls")  # ignored on ISA 21+
        li.setProperty("inputstream.adaptive.manifest_headers", headers)
        li.setProperty("inputstream.adaptive.stream_headers", headers)
    else:
        li.setPath(url + "|" + headers)
    # A live channel is not the hand-off's title: clear it so the Skip
    # Buttons service never offers anything here.
    xbmcgui.Window(10000).clearProperty(PLAYING_PROP)
    ku.log("play live %s %s" % (cid, url))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def section(api, parent):
    for row in api.rows(parent=parent):
        li = xbmcgui.ListItem(row["name"], offscreen=True)
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="open", url=row["url"], title=row["name"]), li, True)
    end("files")


def open_feed(api, url, page=0):
    """Any feed URL: a row (recipes.php), a show or list of lists (shows.php),
    or a sub-category menu (sub-categories.php)."""
    if "sub-categories.php" in url:
        for row in api.rows(url=url):
            li = xbmcgui.ListItem(row["name"], offscreen=True)
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="open", url=row["url"], title=row["name"]), li, True)
        return end("files")
    if "shows.php" in url:
        details, seasons, items = api.series(url)
        if seasons:
            if len(seasons) == 1:
                # A one-season show: skip the pointless single "Season 1" folder
                # and list its episodes directly.
                only = seasons[0]
                return open_feed(api, only.get("feed") or only.get("url"), page)
            for s in seasons:
                it = dict(details)
                it.update((k, v) for k, v in s.items() if v not in ("", None))
                it["url"] = s.get("feed") or s.get("url")
                it["title"] = s.get("title") or s.get("name") or ""
                li = folder_item(it)
                xbmcplugin.addDirectoryItem(HANDLE, url_for(action="open", url=it["url"], title=it["title"]), li, True)
            return end("seasons" if any(s.get("season_no") for s in seasons) else "files")
        if items:
            return end(add_items(items))
    items, more = api.feed(url, page)
    content = add_items(items)
    if more:
        next_page(action="open", url=url, page=page + 1)
    end(content)


def popular(api, page=0):
    items, more = api.popular(page)
    content = add_items(items)
    if more:
        next_page(action="popular", page=page + 1)
    end(content)


def similar(api, nid, page=0):
    """'More like this' (the website's 'You may also like' row)."""
    items, more = api.similar(nid, page)
    if not items and page == 0:
        ku.notify(ku.localize(32158))
    content = add_items(items)
    if more:
        next_page(action="similar", nid=nid, page=page + 1)
    end(content)


def play_trailer(api, nid):
    item = api.detail(nid)
    url, how = trailer(item)
    if not url:
        ku.notify(ku.localize(32111), icon=xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    li = xbmcgui.ListItem(ku.localize(32155) + ": " + _clean_title(item), path=url, offscreen=True)
    li.setArt(_art(item))
    li.setContentLookup(False)
    if how == "hls":
        li.setMimeType("application/vnd.apple.mpegurl")
        if ku.get_setting_bool("use_isa", True):
            li.setProperty("inputstream", "inputstream.adaptive")
    else:
        li.setMimeType("video/mp4")
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def mylist(api):
    items = api.queue_list()
    if not items:
        ku.notify(ku.localize(32125))
    content = add_items(items, in_mylist=True)
    end(content, cache=False)


def queue_change(api, nid, add):
    ok = api.queue_add(nid) if add else api.queue_remove(nid)
    if ok:
        ku.notify(ku.localize(32123 if add else 32124))
        if not add:
            xbmc.executebuiltin("Container.Refresh")  # drop it from the My List view
    else:
        ku.notify(ku.localize(32113), icon=xbmcgui.NOTIFICATION_ERROR)


def search(api, query=None, page=0):
    if query is None:
        # Prompt, then redirect into a results folder whose URL carries the
        # query. Listing the results under this parameter-less folder instead
        # would make Kodi re-open the keyboard every time the folder refreshes
        # -- e.g. when you come back from playing a result.
        text = ku.input_text(ku.localize(32101))
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        if text:
            xbmc.executebuiltin("Container.Update(%s,replace)"
                                % url_for(action="search", q=text))
        return
    items, more = api.search(query, page)
    content = add_items(items)
    if more:
        next_page(action="search", q=query, page=page + 1)
    end(content, cache=False)


def play(api, nid):
    item = api.detail(nid)
    url, how = stream_for(item)
    if not url:
        if how == "soon":
            soon = coming_soon(item)
            ku.notify(ku.localize(32154) % (_date(soon) if soon != "soon" else ku.localize(32150)))
        else:
            ku.notify(ku.localize(32111), icon=xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    li = video_item(item, label=False)
    li.setPath(url)
    headers = "User-Agent=" + urllib.parse.quote(api.s.headers["User-Agent"])
    if how == "dash-drm":
        # Only a Widevine DASH stream: as the web player plays it -- KeyOS,
        # with drm.php's token in a CustomData header.
        li.setMimeType("application/dash+xml")
        li.setContentLookup(False)
        li.setProperty("inputstream", "inputstream.adaptive")
        li.setProperty("inputstream.adaptive.manifest_type", "mpd")  # ignored on ISA 21+
        li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
        li.setProperty("inputstream.adaptive.license_key", "%s|%s&CustomData=%s&Content-Type=%s|R{SSM}|" % (
            LICENSE_URL, headers, urllib.parse.quote(api.drm_customdata()),
            urllib.parse.quote("application/octet-stream")))
        li.setProperty("inputstream.adaptive.manifest_headers", headers)
        li.setProperty("inputstream.adaptive.stream_headers", headers)
    elif how == "hls":
        li.setMimeType("application/vnd.apple.mpegurl")
        li.setContentLookup(False)
        if ku.get_setting_bool("use_isa", True):
            li.setProperty("inputstream", "inputstream.adaptive")
            li.setProperty("inputstream.adaptive.manifest_type", "hls")  # ignored on ISA 21+
            li.setProperty("inputstream.adaptive.manifest_headers", headers)
            li.setProperty("inputstream.adaptive.stream_headers", headers)
        else:
            li.setPath(url + "|" + headers)
    else:
        li.setMimeType("video/mp4")
        li.setContentLookup(False)
        li.setPath(url + "|" + headers)
    # Audio: Fawesome's HLS carries one muxed audio track (no alternate audio
    # renditions), so there is nothing to pick -- label that one track with the
    # title's language so Kodi shows it instead of "Unknown".
    audio_lang = item.get("content_language_iso2") or item.get("content_language")
    if audio_lang:
        try:
            li.addStreamInfo("audio", {"language": str(audio_lang)[:3], "channels": 2})
        except Exception:
            pass
    if ku.get_setting_bool("subtitles", True):
        subs = fetch_subtitles(api, item)
        if subs:
            li.setSubtitles(subs)
    if ku.selftest_playing():
        # Test connection's test play (lib/selftest.py): nothing for
        # service.py -- no Skip intro, no countdown, no next episode looked
        # up, queued or played.
        home = xbmcgui.Window(10000)
        home.clearProperty(PLAYING_PROP)
        home.clearProperty(NEXT_PROP)
        pending = False
    else:
        pending = hand_off(nid, item, url)
    ku.log("play %s (%s) %s" % (nid, how, url))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    if pending:
        hand_off_next(api, nid, item)


def hand_off(nid, item, url):
    """Tell service.py what is starting: the markers for Skip intro and the
    credits countdown. No network here, so playback is never held up.
    Returns True when the next episode still has to be looked up."""
    pending = is_episode(item) and ku.get_setting_bool("autoplay_next", True)
    marks = {k: list(v) if isinstance(v, tuple) else v for k, v in skip_markers(item).items()}
    home = xbmcgui.Window(10000)
    home.clearProperty(NEXT_PROP)
    home.setProperty(PLAYING_PROP, json.dumps(
        {"nid": str(nid), "url": url, "marks": marks, "next": None, "next_pending": bool(pending)}))
    return pending


def hand_off_next(api, nid, item):
    """Look up the next episode after setResolvedUrl -- Kodi is already
    starting the stream while this runs -- and hand it to service.py, which
    matches it to the playing title by nid. An empty next means there is none
    (or the lookup failed): the service then simply does not offer one."""
    nxt = None
    try:
        nxt = api.next_episode(item)
    except Exception as exc:  # noqa: BLE001  never fail playback over it
        ku.log("next episode lookup failed: %r" % (exc,))
    xbmcgui.Window(10000).setProperty(NEXT_PROP, json.dumps({"nid": str(nid), "next": nxt}))


def fetch_subtitles(api, item):
    """Download the title's WebVTT tracks as <iso>.vtt files, so Kodi labels
    them by language, preferred language (Kodi's, then English) first.

    Fawesome serves no subtitles inside the HLS manifest and no language in its
    caption URLs (hashed filenames), and Kodi's setSubtitles() has no language
    argument -- it reads the language only from the filename. So the only way
    to label the tracks is to control the filename: save each as <iso>.vtt in
    the profile dir. The title's own cc_path is in its native language (often
    es/pt), which is why an unlabelled list showed non-English subtitles.
    """
    tracks = subtitle_tracks(item)
    if not tracks:
        return []
    want = ku.subtitle_languages()  # Kodi's language, then 'en'
    tracks.sort(key=lambda t: want.index(t[0]) if t[0] in want else len(want))
    sub_dir = os.path.join(ku.profile_dir(), SUBTITLE_DIR)
    try:
        os.makedirs(sub_dir, exist_ok=True)
        for old in os.listdir(sub_dir):  # clear last play's tracks so stale langs do not linger
            if old.endswith(".vtt"):
                os.remove(os.path.join(sub_dir, old))
    except Exception:
        pass
    first = []  # one track per language; Kodi reads the lang from "<iso>.vtt"
    for code, url in tracks:
        if code not in [c for c, _ in first]:
            first.append((code, url))
    headers = dict(api.s.headers)

    def fetch(track):
        code, url = track
        path = os.path.join(sub_dir, "%s.vtt" % code)
        try:
            # Each its own request (a requests.Session is not thread-safe).
            r = requests.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            # The bytes as served: WebVTT is UTF-8, but the server names no
            # charset, so r.text would decode it as ISO-8859-1 ("Ã©").
            with open(path, "wb") as fh:
                fh.write(r.content)
            return path
        except Exception as exc:
            ku.log_error("subtitle %s failed: %s" % (code, exc))
            return None

    # All at once, so a title with many languages starts as fast as one.
    with ThreadPoolExecutor(max_workers=min(6, len(first))) as pool:
        return [p for p in pool.map(fetch, first) if p]


def test_connection():
    """Settings > Test connection: check the service and show a report without private data."""
    name = ku.localize(32014)
    # Asked first: the test play takes over the screen for a few seconds.
    # Cancelling the question is a No.
    with_playback = bool(xbmcgui.Dialog().yesno(name, ku.localize(32159)))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 10), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, get_api, get_live, with_playback, stopped)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    ku.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def reset_device():
    ku.set_setting("device_id", str(uuid.uuid4()))
    ku.delete_file(STATE_FILE)
    ku.notify(ku.localize(32112))


def main():
    params = dict(urllib.parse.parse_qsl(sys.argv[2][1:] if len(sys.argv) > 2 else ""))
    # IPTV Manager calls /iptv/channels and /iptv/epg with ?port=N and wants
    # the answer on that socket, not a directory listing.
    if iptv.handle(sys.argv[0] if sys.argv else "", params.get("port"), get_live(), log=ku.log):
        return
    action = params.get("action")
    if action == "reset_device":
        return reset_device()
    if action == "test_connection":
        return test_connection()  # RunPlugin from the settings: no directory, no saved state
    # queue_add / queue_remove are invoked via RunPlugin (no directory handle),
    # so they must not end a directory; the rest build one under HANDLE.
    directory = action in (None, "section", "open", "search", "mylist", "live", "popular", "similar")
    api = get_api()
    try:
        page = int(params.get("page") or 0)
        if not action:
            root(api)
        elif action == "section":
            section(api, params["parent"])
        elif action == "open":
            open_feed(api, params["url"], page)
        elif action == "search":
            search(api, params.get("q"), page)
        elif action == "mylist":
            mylist(api)
        elif action == "popular":
            popular(api, page)
        elif action == "similar":
            similar(api, params["nid"], page)
        elif action == "trailer":
            play_trailer(api, params["nid"])
        elif action == "play":
            play(api, params["nid"])
        elif action == "live":
            live_channels(get_live(), params.get("genre"))
        elif action == "play_live":
            play_live(get_live(), params["id"])
        elif action in ("queue_add", "queue_remove"):
            queue_change(api, params["nid"], add=action == "queue_add")
        else:
            ku.log_error("unknown action %r" % action)
    except (FawesomeError, LiveError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action or "root", exc))
        ku.notify(ku.localize(32113), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_live", "trailer"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        elif directory:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    finally:
        save_state(api)


if __name__ == "__main__":
    main()
