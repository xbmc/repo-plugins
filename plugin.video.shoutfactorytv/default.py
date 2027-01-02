"""Shout! TV for Kodi: router and ListItem building."""

import copy
import os
import sys
import time
import urllib.parse

import requests
import xbmc
import xbmcgui
import xbmcplugin

from lib import iptv
from lib import kodiutils as ku
from lib import qr
from lib.api import CODE_PAGE, LOGIN_KEYS, ApiError, BadLogin, LoginRequired, NotEntitled, ShoutTV

SYNC_EVERY = 30                                # seconds between position reports
HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.shoutfactorytv/"
STATE_FILE = "state.json"
CODE_EVERY = 5                                 # seconds between asking whether the code was entered


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode(kw)


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    api = ShoutTV(ku.get_setting("email"), ku.get_setting("password"),
                  state=ku.read_json(STATE_FILE, {}) or {}, log=log)
    api.loaded = copy.deepcopy(api.state)
    return api


def save_state(api, new_login=False):
    """Save what this call changed. Other calls may have saved since it began
    (a play or the TV guide can take long): what it did not change stays as
    they left it, and so does a login or logout made meanwhile, unless this
    call is the one that logs in or out (new_login)."""
    stored, loaded = ku.read_json(STATE_FILE) or {}, getattr(api, "loaded", {})
    theirs = bool(stored) and not new_login and stored.get("token") != loaded.get("token")
    for key in set(loaded) | set(api.state) | set(LOGIN_KEYS):
        if key in LOGIN_KEYS and theirs:
            continue
        if api.state.get(key) != loaded.get(key) or key not in stored or (new_login and key in LOGIN_KEYS):
            if key in api.state:
                stored[key] = api.state[key]
            else:
                stored.pop(key, None)
    ku.write_json(STATE_FILE, stored)
    if not theirs:
        api.loaded = copy.deepcopy(api.state)


def end(content="videos", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def _art(item):
    poster = item.get("posterUrl") or item.get("thumbnailUrl") or ""
    land = item.get("coverUrl") or item.get("thumbnailUrl") or poster
    art = {"poster": poster, "thumb": item.get("thumbnailUrl") or land, "fanart": land, "landscape": land,
           "icon": poster or land}
    if item.get("titleUrl"):
        art["clearlogo"] = item["titleUrl"]
    return {k: v for k, v in art.items() if v}


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def resume_offset(info):
    """Seconds to start at: Shout! TV's saved position, if the viewer wants it.

    Offered only when it is worth it -- past the first 30 s and not within the
    last 2 minutes (where Shout! TV counts a title as watched).
    """
    pos, total = _int(info.get("watchProgress")), _int(info.get("duration"))
    if info.get("watchStatus") == "FULLY_WATCHED" or pos < 30 or (total and pos > total - 120):
        return 0
    stamp = "%d:%02d:%02d" % (pos // 3600, pos % 3600 // 60, pos % 60) if pos >= 3600 else \
        "%d:%02d" % (pos // 60, pos % 60)
    choice = xbmcgui.Dialog().contextmenu([ku.localize(32120) % stamp, ku.localize(32121)])
    if choice < 0:
        return None                            # cancelled
    return pos if choice == 0 else 0


def kodi_resume(info):
    """The start position, asked once. A list item with a resume point makes
    Kodi ask "Resume from ..." itself and pass the answer as the call's
    fourth argument (resume:true / resume:false) -- then that answer stands
    and the add-on does not ask again. Otherwise (no resume point in the
    list, or an older Kodi) the add-on asks. Test connection's play starts
    at 0, unasked."""
    if ku.selftest_playing():
        return 0
    said = sys.argv[3] if len(sys.argv) > 3 else ""
    if said == "resume:false":
        return 0
    if said == "resume:true":
        return _int(info.get("watchProgress"))
    return resume_offset(info)


def _rating(item):
    r = item.get("rating") or item.get("contentRating") or {}
    return r.get("rating") if isinstance(r, dict) else ""


def folder(label, url, art=None, plot=""):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt(art or {"icon": "DefaultFolder.png"})
    if plot:
        li.getVideoInfoTag().setPlot(plot)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


def _genres(item):
    out = []
    for key in ("categories", "tags", "genres"):
        for g in item.get(key) or []:
            g = g.get("name") or g.get("title") if isinstance(g, dict) else g
            if isinstance(g, str) and g.strip() and g.strip() not in out:
                out.append(g.strip())
    return out


HAVE = {"account": False}                      # set by router()
LOCKED = ("DENIED", "GRANTED_ON_SUBSCRIPTION", "GRANTED_ON_PURCHASE")
# Pages and changes that are an account's own: a guest is asked to log in
ACCOUNT_ONLY = ("history", "favourites", "fav_set", "fav_channel", "lists", "watchlist", "wl_add", "wl_remove",
                "wl_new", "wl_rename", "wl_delete")


def list_menu(li, i, in_list=None, favourite=False):
    """Context menu: add to / remove from My List (films, episodes, shows)
    and Shout! TV's favourites (films and episodes)."""
    if not HAVE["account"]:
        return
    ctype = i.get("type")
    if in_list:
        entry = (ku.localize(32151), "RunPlugin(%s)" % url_for(action="wl_remove", lid=in_list, id=i["id"], t=ctype))
    else:
        entry = (ku.localize(32150), "RunPlugin(%s)" % url_for(action="wl_add", id=i["id"], t=ctype))
    entries = [entry]
    if ctype == "VOD":
        on = not (favourite or i.get("favourite"))
        entries.append((ku.localize(32171 if on else 32172),
                        "RunPlugin(%s)" % url_for(action="fav_set", id=i["id"], on=int(on))))
    li.addContextMenuItems(entries)


def add_items(items, section=None, season_id=None, in_list=None, favourites=False):
    """API items -> directory entries; returns the content type."""
    films = episodes = shows = 0
    for i in items:
        kind = i.get("type")
        title = i.get("title") or ""
        if i.get("accessLevel") in LOCKED:
            # Premium-only on this account: hidden unless the viewer asks to see them.
            if not ku.get_setting_bool("show_premium", False):
                continue
            title = "%s  [COLOR gray](%s)[/COLOR]" % (title, ku.localize(32115))
        if kind == "VOD":
            li = xbmcgui.ListItem(title, offscreen=True)
            li.setArt(_art(i))
            tag = li.getVideoInfoTag()
            ep = i.get("episodeInformation") or {}
            if ep.get("episodeNumber") or ep.get("seasonNumber"):
                tag.setMediaType("episode")
                episodes += 1
                if ep.get("seasonNumber"):
                    tag.setSeason(int(ep["seasonNumber"]))
                if ep.get("episodeNumber"):
                    tag.setEpisode(int(ep["episodeNumber"]))
                if ep.get("seriesTitle"):
                    tag.setTvShowTitle(ep["seriesTitle"])
            else:
                tag.setMediaType("movie")
                films += 1
            tag.setTitle(i.get("title") or "")
            tag.setPlot(i.get("longDescription") if i.get("longDescription") not in (None, "", "Missing translation")
                        else i.get("description") or "")
            if _genres(i):
                tag.setGenres(_genres(i))
            if i.get("duration"):
                tag.setDuration(int(i["duration"]))
            if _rating(i):
                tag.setMpaa(_rating(i))
            # Shout! TV's own watch position (watchProgress, seconds): the
            # partly-watched marker in lists, and the resume offer on play.
            pos, total = _int(i.get("watchProgress")), _int(i.get("duration"))
            if i.get("watchStatus") == "FULLY_WATCHED":
                tag.setPlaycount(1)
            elif pos and total:
                tag.setResumePoint(pos, total)
            li.setProperty("IsPlayable", "true")
            list_menu(li, i, in_list, favourites)
            kw = {"action": "play", "id": i["id"]}
            if season_id:
                kw["sid"] = season_id
            xbmcplugin.addDirectoryItem(HANDLE, url_for(**kw), li, False)
        elif kind == "VOD_SERIES":
            li = xbmcgui.ListItem(title, offscreen=True)
            li.setArt(_art(i))
            tag = li.getVideoInfoTag()
            tag.setMediaType("tvshow")
            tag.setTitle(title)
            tag.setTvShowTitle(title)
            tag.setPlot(i.get("longDescription") or i.get("description") or "")
            if _rating(i):
                tag.setMpaa(_rating(i))
            shows += 1
            list_menu(li, i, in_list)
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="series", id=i["id"]), li, True)
        elif kind == "SECTION_LINK" and i.get("sectionName"):
            art = {"thumb": i.get("thumbnailUrl"), "icon": i.get("thumbnailUrl")} if i.get("thumbnailUrl") else None
            folder(title or i["sectionName"], url_for(action="section", name=i["sectionName"]), art)
        elif kind == "PLAYLIST":
            folder(title, url_for(action="playlist", id=i["id"]), _art(i), i.get("description") or "")
        elif kind == "LIVE":
            add_channel(i)
    if episodes and episodes >= films:
        return "episodes"
    if films:
        return "movies"
    if shows:
        return "tvshows"
    return "videos"


def add_channel(i, favourite=None):
    """favourite: whether it is one, or None when that is not known."""
    info = i.get("programmingInfo") or {}
    now = info.get("currentProgramme") or {}
    label = i.get("title") or ""
    if now.get("episode"):
        label = "%s  [COLOR gray]%s[/COLOR]" % (label, now["episode"])
    li = xbmcgui.ListItem(label, offscreen=True)
    logo = info.get("channelLogoUrl") or i.get("thumbnailUrl") or ""
    li.setArt({"icon": logo, "thumb": now.get("thumbnailUrl") or logo, "fanart": now.get("thumbnailUrl") or logo})
    tag = li.getVideoInfoTag()
    tag.setMediaType("video")
    tag.setTitle(i.get("title") or "")
    nxt = info.get("nextProgramme") or {}
    plot = []
    if now.get("episode"):
        plot.append("[B]%s[/B] %s" % (ku.localize(32130), now["episode"]))
    if now.get("description"):
        plot.append(now["description"])
    if nxt.get("episode"):
        plot.append("")
        plot.append("[B]%s[/B] %s %s" % (ku.localize(32131), _clock(nxt.get("startDate")), nxt["episode"]))
    tag.setPlot("\n".join(plot))
    if favourite is not None and info.get("channelId"):
        li.addContextMenuItems([(ku.localize(32172 if favourite else 32171), "RunPlugin(%s)" % url_for(
            action="fav_channel", id=info["channelId"], on=int(not favourite)))])
    li.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_live", id=i["id"]), li, False)


def _clock(iso, fmt="%H:%M"):
    """'2026-11-29T21:30:01.000Z' (or epoch ms) -> local 'HH:MM'."""
    import datetime
    if isinstance(iso, (int, float)):
        return time.strftime(fmt, time.localtime(iso / 1000.0))
    try:
        t = datetime.datetime.strptime(str(iso)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
        return t.astimezone().strftime(fmt)
    except (TypeError, ValueError):
        return ""


def next_page(**kw):
    folder(ku.localize(32100), url_for(**kw), {"icon": "DefaultFolder.png"})


# -- routes ------------------------------------------------------------------

def login_entry():
    li = xbmcgui.ListItem("[B]%s[/B]" % ku.localize(32195), offscreen=True)
    li.setArt({"icon": ku.addon().getAddonInfo("icon"), "fanart": ku.addon().getAddonInfo("fanart")})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="sign_in"), li, False)


def first_page(api):
    try:
        buckets = api.home()
    except BadLogin:
        raise
    except LoginRequired:
        # A sign-in by code ended and could not be renewed: say so, go on as a guest
        HAVE["account"] = api.has_account()
        ku.notify(ku.localize(32112))
        buckets = api.home()
    rows(buckets, extras=api.extras())


def rows(buckets, section=None, extras=()):
    if section is None:
        if not HAVE["account"]:
            login_entry()
        folder(ku.localize(32102), url_for(action="search_menu"), {"icon": "DefaultAddonsSearch.png"})
        if HAVE["account"]:
            folder(ku.localize(32104), url_for(action="history"), {"icon": "DefaultRecentlyAddedEpisodes.png"})
            folder(ku.localize(32152), url_for(action="lists"), {"icon": "DefaultPlaylist.png"})
            folder(ku.localize(32170), url_for(action="favourites"), {"icon": "DefaultFavourites.png"})
        folder(ku.localize(32173), url_for(action="browse_menu"), {"icon": "DefaultMovieTitle.png"})
        for name, label in (("popular", 32180), ("upcoming", 32181)):
            if name in extras:
                folder(ku.localize(label), url_for(action=name), {"icon": "DefaultRecentlyAddedMovies.png"})
    for b in buckets:
        if b["type"] == "LIVE":
            folder(ku.localize(32101), url_for(action="live"), {"icon": "DefaultTVShows.png"})
        else:
            kw = {"action": "bucket", "exid": b["exid"], "name": b["name"]}
            if section:
                kw["section"] = section
            folder(b["name"], url_for(**kw))
    # A guest's first page is not cached: it changes with a login made elsewhere
    end("files", cache=section is not None or HAVE["account"])


def bucket(api, exid, name, section=None, last=None):
    items, more, nxt = api.bucket(exid, last=last, section=section)
    content = add_items(items, section)
    if more and nxt:
        kw = {"action": "bucket", "exid": exid, "name": name, "last": nxt}
        if section:
            kw["section"] = section
        next_page(**kw)
    end(content)


def series(api, sid):
    show, seasons = api.series(sid)
    title = show.get("title") or ""
    if len(seasons) == 1:
        return season(api, seasons[0].get("id") or seasons[0].get("seasonId"), title)
    for s in seasons:
        label = s.get("title") or "Season %s" % (s.get("seasonNumber") or "")
        art = _art(s) or _art(show)
        folder(label, url_for(action="season", id=s.get("id") or s.get("seasonId"), show=title), art,
               s.get("description") or "")
    end("seasons")


def season(api, sid, show="", last=None):
    info, eps, more, nxt = api.season(sid, last=last)
    show = show or (info.get("series") or {}).get("title") or ""
    for e in eps:
        e.setdefault("episodeInformation", {})
        e["episodeInformation"].setdefault("seriesTitle", show)
        e["episodeInformation"].setdefault("seasonNumber", info.get("seasonNumber"))
    add_items(eps, season_id=sid)
    if more and nxt:
        next_page(action="season", id=sid, show=show, last=nxt)
    end("episodes")


def search_menu():
    for label, kind in ((32140, ""), (32141, "vod"), (32142, "series"), (32143, "live")):
        folder(ku.localize(label), url_for(action="search", kind=kind), {"icon": "DefaultAddonsSearch.png"})
    end("files")


def search(api, query=None, page=0, kind=""):
    if query is None:
        query = ku.input_text(ku.localize(32102))
        if not query:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
            return
    items, more = api.search(query, page=page, kind=kind or None)
    if not items:
        ku.notify(ku.localize(32113))
    content = add_items(items)
    if more:
        next_page(action="search", q=query, page=page + 1, kind=kind)
    end(content, cache=False)


def history(api, page=0):
    items, more = api.history(page)
    content = add_items(items)
    if more:
        next_page(action="history", page=page + 1)
    end(content, cache=False)


def favourites(api, page=1):
    items, more = api.favourites(page)
    if not items and page == 1:
        ku.notify(ku.localize(32179))
    content = add_items(items, favourites=True)
    if more:
        next_page(action="favourites", page=page + 1)
    end(content, cache=False)


def browse_menu():
    for label, kind, sort in ((32174, "VOD", "title"), (32175, "VOD", ""), (32176, "SERIES", "title"),
                              (32177, "SERIES", ""), (32178, "PLAYLIST", "title")):
        folder(ku.localize(label), url_for(action="browse", kind=kind, sort=sort), {"icon": "DefaultMovieTitle.png"})
    end("files")


def browse(api, kind, sort="", last=None):
    items, nxt = api.browse(kind, sort, last)
    content = add_items(items)
    if nxt:
        next_page(action="browse", kind=kind, sort=sort, last=nxt)
    end(content)


def playlist(api, pid, last=None):
    _info, items, more, nxt = api.playlist(pid, last)
    content = add_items(items)
    if more and nxt:
        next_page(action="playlist", id=pid, last=nxt)
    end(content)


def popular(api):
    end(add_items(api.popular()), cache=False)


def upcoming(api, page=1):
    items, more = api.upcoming(page)
    for i in items:
        # Not on yet: an entry to read, not one to play
        when = _clock(i.get("startDate"), "%a %d %b %H:%M")
        li = xbmcgui.ListItem("%s  [COLOR gray]%s[/COLOR]" % (i.get("title") or "", when), offscreen=True)
        li.setArt(_art(i))
        li.getVideoInfoTag().setPlot(i.get("description") or "")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="noop"), li, False)
    if more:
        next_page(action="upcoming", page=page + 1)
    end("videos", cache=False)


def lists(api):
    """My List: the account's lists (rename / delete in their context menu)
    and New list."""
    for w in api.watchlists():
        li = xbmcgui.ListItem(w["name"] or str(w["id"]), offscreen=True)
        li.setArt({"icon": "DefaultPlaylist.png"})
        li.addContextMenuItems([
            (ku.localize(32158), "RunPlugin(%s)" % url_for(action="wl_rename", lid=w["id"], name=w["name"])),
            (ku.localize(32159), "RunPlugin(%s)" % url_for(action="wl_delete", lid=w["id"], name=w["name"]))])
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="watchlist", lid=w["id"]), li, True)
    li = xbmcgui.ListItem(ku.localize(32157), offscreen=True)
    li.setArt({"icon": "DefaultAddSource.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="wl_new"), li, False)
    end("files", cache=False)


def new_list(api):
    name = ku.input_text(ku.localize(32157))
    if not name or not name.strip():
        return None
    w = api.create_watchlist(name.strip())
    ku.notify(ku.localize(32160).replace("%s", name.strip()))
    return w


def refresh_soon(ms=1500):
    xbmc.sleep(ms)                     # the lists read back a change a moment later
    xbmc.executebuiltin("Container.Refresh")


def watchlist(api, lid, last=None):
    _name, items, more, nxt = api.watchlist(lid, last)
    if not items and not last:
        ku.notify(ku.localize(32153))
    content = add_items(items, in_list=lid)
    if more and nxt:
        next_page(action="watchlist", lid=lid, last=nxt)
    end(content, cache=False)


def pick_list(api):
    """The list to add to: the only one, the chosen one, a new one, or a new
    'My List' when the account has none."""
    wls = api.watchlists()
    if not wls:
        return api.create_watchlist(ku.localize(32152))
    if len(wls) == 1:
        return wls[0]
    i = xbmcgui.Dialog().select(ku.localize(32154), [w["name"] or str(w["id"]) for w in wls] + [ku.localize(32157)])
    if i == len(wls):
        return new_list(api)
    return wls[i] if i >= 0 else None


def live(api):
    channels, marked = api.channels(), None
    if HAVE["account"]:
        try:
            marked = api.favourite_channels(channels)
        except (ApiError, requests.RequestException) as exc:
            ku.log("favourite channels: %s" % type(exc).__name__)
    channels.sort(key=lambda c: c["channel"] not in (marked or []))      # favourites first
    for ch in channels:
        add_channel({"id": ch["id"], "title": ch["name"], "thumbnailUrl": ch["logo"],
                     "programmingInfo": {"channelId": ch["channel"], "channelLogoUrl": ch["logo"], "currentProgramme": ch["now"],
                                         "nextProgramme": ch.get("next") or {}}},
                    favourite=None if marked is None else ch["channel"] in marked)
    end("videos", cache=False)


def widevine(li, licence):
    """Set up InputStream Adaptive for a DASH stream with Widevine; False when
    this device cannot play one (inputstreamhelper has told the viewer)."""
    try:
        import inputstreamhelper
        if not inputstreamhelper.Helper("mpd", drm="com.widevine.alpha").check_inputstream():
            return False
    except ImportError:
        pass                                   # optional: Kodi may have all it needs
    server, headers = licence
    li.setMimeType("application/dash+xml")
    li.setProperty("inputstream", "inputstream.adaptive")
    li.setProperty("inputstream.adaptive.manifest_type", "mpd")  # ignored on ISA 21+
    li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
    li.setProperty("inputstream.adaptive.license_key", "%s|%s|R{SSM}|" % (
        server, urllib.parse.urlencode(headers, quote_via=urllib.parse.quote)))
    return True


def resolve(url, title="", subs=None, start=0, licence=None):
    li = xbmcgui.ListItem(title, path=url, offscreen=True)
    if start:
        li.setProperty("StartOffset", str(start))
    li.setContentLookup(False)
    if licence:
        if not widevine(li, licence):
            xbmcplugin.setResolvedUrl(HANDLE, False, li)
            return False
    else:
        li.setMimeType("application/vnd.apple.mpegurl")
    if not licence and ku.get_setting_bool("use_isa", True):
        li.setProperty("inputstream", "inputstream.adaptive")
        li.setProperty("inputstream.adaptive.manifest_type", "hls")  # ignored on ISA 21+
    if subs:
        li.setSubtitles([u for _lang, u in subs])
    ku.log("play %s" % url.split("?")[0])
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    return True


def sync_progress(api, vid, session_id, url):
    """Stay with the playback and report the position to Shout! TV, so
    Continue Watching and resume match the website and apps. Runs in this
    plugin call after the stream is handed to Kodi; ends when this stream
    stops (or another one starts). Not for Test connection's play
    (ku.SELFTEST_PLAY): that is never reported. Nor is a guest's."""
    if not (session_id and api.has_account() and ku.get_setting_bool("sync_progress", True)):
        return
    if ku.selftest_playing():
        ku.log("progress sync: Test connection's play, nothing reported")
        return
    player, mon = xbmc.Player(), xbmc.Monitor()
    started = int(time.time() * 1000)
    file_now = None
    for _ in range(60):                         # up to 30 s for playback to start
        if player.isPlayingVideo():
            file_now = player.getPlayingFile()
            break
        if mon.waitForAbort(0.5):
            return
    if not file_now:
        ku.log("progress sync: playback did not start; nothing reported")
        return
    stem = url.split("?")[0]
    if stem not in file_now and file_now.split("?")[0] != stem:
        # Something else is playing (this title has not started yet, or the
        # viewer moved on): its position is not this title's.
        # Its path stays out of the log: a network share's can hold a login.
        ku.log("progress sync: something else is playing, not this stream; nothing reported")
        return
    pos, sent_at, sent_pos = 0, 0, -1

    def send(p):
        if ku.selftest_playing() or not api.has_account():     # the login can end while playing
            return
        try:
            api.heartbeat(vid, session_id, started, p)
            ku.log("progress sync: %s at %ds" % (vid, p))
        except Exception as exc:  # noqa: BLE001  never interrupt playback
            ku.log("progress sync: %r" % exc)
    while not mon.abortRequested():
        try:
            if not player.isPlayingVideo() or player.getPlayingFile() != file_now:
                break
            pos = int(player.getTime())
        except RuntimeError:
            break
        if time.time() - sent_at >= SYNC_EVERY and pos != sent_pos:
            send(pos)
            sent_at, sent_pos = time.time(), pos
        if mon.waitForAbort(1):
            break
    if pos and pos != sent_pos:
        send(pos)                               # where the viewer stopped
    save_state(api)


def queue_next(api, season_id, episode_id):
    """Autoplay: put the next episode in Kodi's video playlist, so it plays
    when this one ends (and queues the one after it in turn). Never after
    Test connection's play (ku.SELFTEST_PLAY)."""
    if not (season_id and ku.get_setting_bool("autoplay_next", True)):
        return
    if ku.selftest_playing():
        return
    try:
        nxt, nsid = api.next_episode(season_id, episode_id)
    except Exception as exc:  # noqa: BLE001  autoplay is a nicety
        ku.log("next episode: %r" % exc)
        return
    if not nxt:
        return
    pl = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
    url = url_for(action="play", id=nxt["id"], sid=nsid, auto=1)
    if any(pl[i].getPath() == url for i in range(pl.size())):
        return
    li = xbmcgui.ListItem(nxt.get("title") or "", offscreen=True)
    li.setArt(_art(nxt))
    li.setProperty("IsPlayable", "true")
    tag = li.getVideoInfoTag()
    tag.setMediaType("episode")
    tag.setTitle(nxt.get("title") or "")
    tag.setPlot(nxt.get("description") or "")
    pl.add(url, li)
    ku.log("autoplay: queued %s" % nxt.get("title"))


def need_login(api, exc=None, home=False):
    """An account is needed: asks how to sign in. A saved email or password
    that Shout! TV refuses says so; the first page is then just Login."""
    if home:
        login_entry()
        end("files", cache=False)
    if isinstance(exc, BadLogin):
        ku.ok_dialog(ku.localize(32116))
    if not home and sign_in(api):
        xbmc.executebuiltin("Container.Refresh")


def keep_login(email, password):
    """What the settings hold for signing in again: nothing after a code."""
    ku.set_setting("email", email)
    ku.set_setting("password", password)


def sign_in(api):
    """Login: with email and password, a code to type in or one to scan; True
    when signed in."""
    i = xbmcgui.Dialog().contextmenu([ku.localize(32189), ku.localize(32188), ku.localize(32197)])
    if i == 0:
        return password_login(api)
    return code_login(api, CodeDialog if i == 1 else QrWindow) if i > 0 else False


def password_login(api):
    """Ask for the email and password; kept only when Shout! TV takes them."""
    email = (xbmcgui.Dialog().input(ku.localize(32001), defaultt=ku.get_setting("email")) or "").strip()
    password = ku.input_text(ku.localize(32002), hidden=True) if email else None
    if not password:
        return False
    fresh = ShoutTV(email, password, state={k: v for k, v in api.state.items() if k.startswith(("api_key", "algolia"))})
    try:
        fresh.login()
    except BadLogin:
        ku.ok_dialog(ku.localize(32116))
        return False
    except (ApiError, ValueError, requests.RequestException) as exc:
        ku.log_error("sign-in: %s" % type(exc).__name__)
        ku.ok_dialog(ku.localize(32111))
        return False
    api.logout()
    api.email, api.password = email, password
    api.state.update(fresh.state)
    save_state(api, new_login=True)
    keep_login(email, password)
    ku.notify(ku.localize(32193))
    return True


class CodeDialog(object):
    """Device Code: the code to type in, in Kodi's own progress dialog."""

    def __init__(self, pin):
        self.text = ku.localize(32191).format(page=CODE_PAGE, code=pin)
        self.dialog = xbmcgui.DialogProgress()
        self.dialog.create(ku.localize(32188), self.text)

    def update(self, left, lifetime):
        self.dialog.update(int(100 * left / lifetime), self.text)

    def given_up(self):
        return self.dialog.iscanceled()

    def done(self):
        self.dialog.close()


class QrWindow(xbmcgui.WindowDialog):
    """QR Code: a card with the picture to scan, over whatever Kodi is showing.
    It opens CODE_PAGE with the code filled in, which the page then enters by
    itself. Back gives up. Laid out on 1280x720, which Kodi scales."""

    BACK = (9, 10, 92)                         # parent folder, previous menu, back

    def __init__(self, pin):
        super().__init__()
        self.cancelled = False
        # A name of its own: Kodi keeps showing the first picture of a name
        self.image = os.path.join(ku.profile_dir(), "login-%d.png" % int(time.time() * 1000))
        qr.png("https://%s?pin=%s" % (CODE_PAGE, pin), self.image)
        # One white square, stretched and tinted, is every plain shape here
        white = "special://home/addons/%s/resources/media/white.png" % ku.ADDON_ID

        def box(left, top, width, height, color):
            return xbmcgui.ControlImage(left, top, width, height, white, colorDiffuse=color)

        def line(top, height, text, color):
            # 2 centres it across, 4 down
            return xbmcgui.ControlLabel(390, top, 500, height, text, font="font13", textColor=color, alignment=2 | 4)
        self.clock = line(608, 42, "", "FFBBBBBB")
        self.addControls([
            box(0, 0, 1280, 720, "99000000"), box(390, 60, 500, 600, "FF1C1C1C"), box(390, 60, 500, 58, "FFD80018"),
            line(60, 58, ku.localize(32190), "FFFFFFFF"), xbmcgui.ControlImage(405, 133, 470, 470, self.image),
            self.clock])
        self.show()

    def onAction(self, action):
        if action.getId() in self.BACK:
            self.cancelled = True

    def update(self, left, lifetime):
        self.clock.setLabel(ku.localize(32198).format(time="%d:%02d" % divmod(int(left), 60)))

    def given_up(self):
        return self.cancelled

    def done(self):
        self.close()
        try:
            os.remove(self.image)              # it holds the code
        except OSError:
            pass


def wait_for_code(api, screen, code):
    """Show the code until it is entered: True, False if given up, None if it
    ran out. Counted on a clock that setting the time does not move."""
    lifetime = _int(code.get("expiry")) / 1000.0 - time.time()
    if not 0 < lifetime < 3600:                # missing, or this device's clock is off
        lifetime = 300
    monitor, shown = xbmc.Monitor(), screen(str(code["pin"]))
    began = asked = time.monotonic()
    try:
        while True:
            left = lifetime - (time.monotonic() - began)
            if left <= 0:
                return None
            shown.update(left, lifetime)
            if monitor.waitForAbort(0.5) or shown.given_up():
                return False
            if time.monotonic() - asked < CODE_EVERY:
                continue
            try:
                if api.redeem_code(code):
                    return True
            except (ValueError, requests.RequestException) as exc:
                ku.log("sign-in code: %s" % type(exc).__name__)      # asked again soon
            asked = time.monotonic()
    finally:
        shown.done()


def code_login(api, screen=CodeDialog):
    """Sign in with a code, typed in on Shout! TV's website or scanned; True
    when signed in."""
    try:
        while True:
            entered = wait_for_code(api, screen, api.request_code())
            if entered is not None:
                break
            if not xbmcgui.Dialog().yesno(ku.ADDON_NAME, ku.localize(32192)):
                return False
    except (ApiError, OSError, ValueError, requests.RequestException) as exc:
        ku.log_error("sign-in code: %s" % type(exc).__name__)
        ku.ok_dialog(ku.localize(32111))
        return False
    if entered:
        api.email = api.password = ""
        api.state["account"] = ""
        save_state(api, new_login=True)
        keep_login("", "")
        ku.notify(ku.localize(32193))
    return entered


def show_plan(api):
    """Settings > Show my plan."""
    if not api.has_account():
        ku.ok_dialog(ku.localize(32200))
        return
    try:
        have = [name for name, active in api.plans() if active]
    except LoginRequired as exc:
        need_login(api, exc)
        return
    except (ApiError, requests.RequestException) as exc:
        ku.log_error("plan: %s" % type(exc).__name__)
        ku.ok_dialog(ku.localize(32111))
        return
    ku.ok_dialog(ku.localize(32186) % ", ".join(have) if have else ku.localize(32187))


def test_connection(api):
    """Settings > Test connection: checks what the add-on needs and shows a
    report without private data (lib/selftest.py); asks first whether to also
    play a title for a few seconds."""
    from lib import selftest
    name = ku.localize(32004)
    # Playing is only done when chosen; a cancelled dialog answers False too
    with_playback = xbmcgui.Dialog().yesno(name, ku.localize(32006))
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
        failed, report = selftest.run(on_step, api, with_playback=with_playback)
    finally:
        progress.close()
        save_state(api)
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    xbmc.log("[%s] test, %d failed:\n%s" % (ku.ADDON_ID, failed, report), xbmc.LOGINFO)
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def router(paramstring):
    params = dict(urllib.parse.parse_qsl(paramstring))
    action = params.get("action")
    api = get_api()
    HAVE["account"] = api.has_account()
    # IPTV Manager calls /iptv/channels and /iptv/epg with ?port=N and wants
    # the answer on that socket, not a directory listing.
    try:
        if iptv.handle(sys.argv[0] if sys.argv else "", params.get("port"), api, log=ku.log):
            return
    except Exception as exc:  # noqa: BLE001  login refused, or the service down
        ku.log_error("IPTV Manager: %r" % (exc,))
        return
    finally:
        save_state(api)
    if action == "test_connection":
        test_connection(api)
        return
    if action == "sign_in":
        if sign_in(api):
            xbmc.executebuiltin("Container.Refresh")
        return
    if action == "plan":
        show_plan(api)
        save_state(api)
        return
    if action == "logout":
        api.logout()
        save_state(api, new_login=True)
        keep_login("", "")                     # or the next page would sign in again
        ku.notify(ku.localize(32112))
        xbmc.executebuiltin("Container.Refresh")
        return
    try:
        if action in ACCOUNT_ONLY and not HAVE["account"]:
            raise LoginRequired("needs an account")
        if action is None:
            first_page(api)
        elif action == "section":
            rows(api.section(params["name"]), section=params["name"])
        elif action == "bucket":
            bucket(api, params["exid"], params.get("name", ""), params.get("section"), params.get("last"))
        elif action == "series":
            series(api, params["id"])
        elif action == "season":
            season(api, params["id"], params.get("show", ""), params.get("last"))
        elif action == "live":
            live(api)
        elif action == "search_menu":
            search_menu()
        elif action == "search":
            search(api, params.get("q"), int(params.get("page", 0)), params.get("kind", ""))
        elif action == "history":
            history(api, int(params.get("page", 0)))
        elif action == "favourites":
            favourites(api, int(params.get("page", 1)))
        elif action == "fav_set":
            on = params.get("on") == "1"
            api.set_favourite(params["id"], on)
            ku.notify(ku.localize(32182 if on else 32183))
            if not on:
                refresh_soon(4000)             # favourites take a few seconds
            return
        elif action == "fav_channel":
            on = params.get("on") == "1"
            api.set_favourite_channel(params["id"], on)
            ku.notify(ku.localize(32182 if on else 32183))
            save_state(api)                    # before the list is drawn again
            xbmc.executebuiltin("Container.Refresh")
            return
        elif action == "browse_menu":
            browse_menu()
        elif action == "browse":
            browse(api, params["kind"], params.get("sort", ""), params.get("last"))
        elif action == "playlist":
            playlist(api, params["id"], params.get("last"))
        elif action == "popular":
            popular(api)
        elif action == "upcoming":
            upcoming(api, int(params.get("page", 1)))
        elif action == "noop":
            return
        elif action == "lists":
            lists(api)
        elif action == "watchlist":
            watchlist(api, params["lid"], params.get("last"))
        elif action == "wl_add":
            w = pick_list(api)
            if w:
                api.watchlist_add(w["id"], params["id"], params.get("t") or "VOD")
                ku.notify(ku.localize(32155).replace("%s", w["name"] or ku.localize(32152)))
            return
        elif action == "wl_remove":
            api.watchlist_remove(params["lid"], params["id"], params.get("t") or "VOD")
            ku.notify(ku.localize(32156))
            refresh_soon()
            return
        elif action == "wl_new":
            if new_list(api):
                refresh_soon()
            return
        elif action == "wl_rename":
            name = xbmcgui.Dialog().input(ku.localize(32158), defaultt=params.get("name", ""))
            if name and name.strip():
                api.rename_watchlist(params["lid"], name.strip())
                refresh_soon()
            return
        elif action == "wl_delete":
            if xbmcgui.Dialog().yesno(ku.ADDON_NAME, ku.localize(32161).replace("%s", params.get("name", ""))):
                api.delete_watchlist(params["lid"])
                ku.notify(ku.localize(32162))
                refresh_soon()
            return
        elif action == "play":
            info, url, subs, _markers = api.vod(params["id"])
            start = 0 if params.get("auto") else kodi_resume(info)
            if start is None:
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                return
            if not resolve(url, info.get("title") or "", subs, start, info.get("streamLicence")):
                return
            queue_next(api, params.get("sid"), params["id"])
            sync_progress(api, params["id"], info.get("sessionId"), url)
        elif action == "play_live":
            info, url = api.live(params["id"])
            resolve(url, licence=info.get("streamLicence"))
    except NotEntitled as exc:
        ku.log("%s: %s" % (action, exc))
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        if exc.needs_account and not api.has_account():
            ku.notify(ku.localize(32199))      # why the login menu opens
            need_login(api)
            return
        ku.ok_dialog(ku.localize(32184) % " / ".join(exc.plans) if exc.plans else ku.localize(32114))
    except LoginRequired as exc:
        ku.log_error("%s: %s" % (action, exc))
        if action in ("play", "play_live"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        elif action is not None:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        need_login(api, exc, home=action is None)
    except (ApiError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        ku.notify(ku.localize(32111), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_live"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        elif not (action or "").startswith(("wl_", "fav_")):
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    finally:
        save_state(api)


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
