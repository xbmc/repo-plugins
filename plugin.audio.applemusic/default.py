"""Apple Music for Kodi: menus and playback (test build)."""

import json
import os
import re
import sys
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

from lib import kodiutils, lyrics, proxy, selftest
from lib.api import Api, AppleMusicError, media_user_token

# As a plugin Kodi passes (plugin://..., handle, ?query). Run as a script
# (RunScript, by Lyrics View for this addon's songs: the xbmc.python.library
# extension) there is no handle.
AS_SCRIPT = len(sys.argv) < 2 or not str(sys.argv[1]).lstrip("-").isdigit()
BASE = "plugin://plugin.audio.applemusic/" if AS_SCRIPT else sys.argv[0]
HANDLE = -1 if AS_SCRIPT else int(sys.argv[1])
FLAVOR = "28:ctrp256"   # AAC 256 CENC, gamdl's "aac-web"
# Test builds all carry the same addon.xml version, so the log says which
# build is installed.
BUILD = "111"

# Played by Kodi's music player in place of an Apple stream it would fail on;
# the service then jumps to the song so Kodi opens it in the video player.
SILENCE = os.path.join(xbmcaddon.Addon().getAddonInfo("path"), "resources", "media", "silence.wav")


def url(**params):
    return BASE + "?" + urlencode(params)


def art(attrs, size=600):
    artwork = (attrs or {}).get("artwork") or {}
    tmpl = artwork.get("url") or ""
    # {c} is the crop, in pictures asked for with art[...:url]=c (the
    # concerts hub's artists): left in, the address is a 404.
    return (tmpl.replace("{w}", str(size)).replace("{h}", str(size)).replace("{f}", "jpg")
            .replace("{c}", artwork.get("defaultCropCode") or "bb"))


def folder(label, thumb="", menu=None, **params):
    li = xbmcgui.ListItem(label)
    if thumb:
        li.setArt({"thumb": thumb, "icon": thumb})
    if menu:
        li.addContextMenuItems(menu)
    xbmcplugin.addDirectoryItem(HANDLE, url(**params), li, True)


def end(content=""):
    if content:
        xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE)


def is_library(res):
    return str(res.get("type", "")).startswith("library-")


PLAYLIST_CTX = {}   # set while listing a library playlist's tracks
FAV_CTX = {}        # {"ratings": {item id: personalRating}} for the list being built
PIN_CTX = {}        # set while listing the library's pins: {"ids": [...]}
SUGGEST_CTX = {}    # set while listing a playlist's suggested songs


def catalog_ref(res):
    """(catalogue type, catalogue id) of a catalogue or library item, for
    calls that take catalogue ids (favourites)."""
    kind = res.get("type", "")
    if kind.startswith("library-"):
        pp = (res.get("attributes") or {}).get("playParams") or {}
        cid = pp.get("catalogId") or (pp.get("id") if not str(pp.get("id", "")).startswith(("i.", "l.", "p.", "r.")) else "")
        return kind[len("library-"):], cid
    return kind, res.get("id", "")


def edit_menu(res):
    """Context menu entries for adding to / removing from the library and
    adding to a playlist. Remove needs a library id, so it is offered on
    library items only."""
    if not media_user_token():
        return []
    kind = res.get("type", "")
    lib = kind.startswith("library-")
    base_kind = kind[len("library-"):] if lib else kind
    name = (res.get("attributes") or {}).get("name") or ""
    items = []
    in_lib = ((res.get("relationships") or {}).get("library") or {}).get("data") or []
    if PLAYLIST_CTX.get("id") and lib and base_kind in ("songs", "music-videos"):
        items.append(("Remove from this playlist", "RunPlugin(%s)" % url(
            action="plremove", pl=PLAYLIST_CTX["id"], kind=kind, id=res.get("id", ""), name=name,
            pos=res.get("_pos", ""))))
    if lib:
        items.append(("Remove from library", "RunPlugin(%s)" % url(
            action="libremove", kind=base_kind, id=res.get("id", ""), name=name)))
    elif in_lib and in_lib[0].get("id"):
        # A catalogue item already in the library: remove by its library id.
        items.append(("Remove from library", "RunPlugin(%s)" % url(
            action="libremove", kind=base_kind, id=in_lib[0]["id"], name=name)))
    elif base_kind in ("songs", "albums", "playlists", "music-videos"):
        items.append(("Add to library", "RunPlugin(%s)" % url(
            action="libadd", kind=base_kind, id=res.get("id", ""), name=name)))
    if SUGGEST_CTX.get("id") and base_kind == "songs":
        items.insert(0, ("Add to this playlist", "RunPlugin(%s)" % url(
            action="pladdto", pl=SUGGEST_CTX["id"], type=kind, id=res.get("id", ""), name=name)))
    if base_kind in ("songs", "music-videos"):
        # Inside one of your playlists the song is already there: this copies
        # it to another one, and the list leaves this playlist out.
        here = PLAYLIST_CTX.get("id") if lib else None
        items.append(("Add to another playlist" if here else "Add to playlist", "RunPlugin(%s)" % url(
            action="pladd", type=kind, id=res.get("id", ""), name=name, skip=here or "")))
    # Favourites (the star in Apple's current apps; also adds to the library)
    ckind, cid = catalog_ref(res)
    if cid and ckind in ("songs", "albums", "playlists", "music-videos", "artists"):
        rating = (FAV_CTX.get("ratings") or {}).get(res.get("id"), "unknown")
        if rating != 1:
            items.append(("Favourite", "RunPlugin(%s)" % url(action="fav", kind=ckind, id=cid, on=1, name=name)))
        if rating in (1, "unknown"):
            items.append(("Remove from favourites", "RunPlugin(%s)" % url(action="fav", kind=ckind, id=cid, on=0, name=name)))
    # Pins sit at the top of the library and take library ids.
    lib_id = res.get("id", "") if lib else (in_lib[0].get("id") if in_lib else "")
    if lib_id and base_kind in ("songs", "albums", "playlists", "music-videos", "artists"):
        if PIN_CTX.get("ids") is not None and lib_id in PIN_CTX["ids"]:
            items.append(("Unpin", "RunPlugin(%s)" % url(action="pin", id=lib_id, on=0, name=name)))
            at = PIN_CTX["ids"].index(lib_id)
            if at > 0:
                items.append(("Move pin up", "RunPlugin(%s)" % url(action="pinmove", id=lib_id, delta=-1)))
            if at < len(PIN_CTX["ids"]) - 1:
                items.append(("Move pin down", "RunPlugin(%s)" % url(action="pinmove", id=lib_id, delta=1)))
        else:
            items.append(("Pin in library", "RunPlugin(%s)" % url(action="pin", id=lib_id, on=1, name=name)))
    if PLAYLIST_CTX.get("id") and lib and base_kind in ("songs", "music-videos"):
        pl, pos, tid = PLAYLIST_CTX["id"], res.get("_pos", ""), res.get("id", "")
        held = picked_up()
        if held and held.get("pl") == pl:
            if held.get("pos") == pos and held.get("id") == tid:
                items.insert(0, ("Cancel move", "RunPlugin(%s)" % url(action="pickup", pl=pl, cancel=1)))
            else:
                items.insert(0, ("Drop \"%s\" above this" % held.get("name", ""), "RunPlugin(%s)" % url(
                    action="plmove", pl=pl, id=held.get("id"), pos=held.get("pos"), at=pos, side="above")))
                items.insert(1, ("Drop \"%s\" below this" % held.get("name", ""), "RunPlugin(%s)" % url(
                    action="plmove", pl=pl, id=held.get("id"), pos=held.get("pos"), at=pos, side="below")))
        else:
            items.append(("Pick up to move", "RunPlugin(%s)" % url(
                action="pickup", pl=pl, id=tid, pos=pos, name=name)))
        count = PLAYLIST_CTX.get("count", 0)
        if pos != 0:
            items.append(("Move up in playlist", "RunPlugin(%s)" % url(
                action="plmove", pl=pl, id=tid, delta=-1, pos=pos)))
        if pos == "" or not count or pos < count - 1:
            items.append(("Move down in playlist", "RunPlugin(%s)" % url(
                action="plmove", pl=pl, id=tid, delta=1, pos=pos)))
    if kind == "library-playlists":
        items.append(("Show on your profile", "RunPlugin(%s)" % url(action="share", id=res.get("id", ""), name=name)))
    if kind == "library-playlists" and (res.get("attributes") or {}).get("canEdit"):
        items.append(("Rename playlist", "RunPlugin(%s)" % url(
            action="pledit", id=res.get("id", ""), field="name", name=name)))
        items.append(("Edit description", "RunPlugin(%s)" % url(
            action="pledit", id=res.get("id", ""), field="description", name=name)))
    if base_kind in ("songs", "albums", "playlists", "music-videos"):
        for label, value in (("Love", 1), ("Dislike", -1), ("Clear love / dislike", 0)):
            items.append((label, "RunPlugin(%s)" % url(
                action="rate", kind=kind, id=res.get("id", ""), value=value, name=name)))
    return items


def song_entry(res):
    """(plugin url, ListItem) for a song resource."""
    a = res.get("attributes") or {}
    pp = a.get("playParams") or {}
    lib = is_library(res)
    catalog_id = pp.get("catalogId") or ("" if lib else pp.get("id") or res.get("id"))
    li = xbmcgui.ListItem(a.get("name") or "?")
    tag = li.getMusicInfoTag()
    tag.setMediaType("song")
    tag.setTitle(a.get("name") or "")
    tag.setArtist(a.get("artistName") or "")
    tag.setAlbum(a.get("albumName") or "")
    if a.get("durationInMillis"):
        tag.setDuration(int(a["durationInMillis"] / 1000))
    if a.get("trackNumber"):
        tag.setTrack(int(a["trackNumber"]))
    thumb = art(a)
    li.setArt({"thumb": thumb, "icon": thumb, "fanart": thumb})
    li.setProperty("IsPlayable", "true")
    menu = edit_menu(res)
    if catalog_id and media_user_token():
        # A song's station is ra.<catalog song id> (calyx, PR #121).
        menu.insert(0, ("Start station from this song", "PlayMedia(%s)" % url(
            action="station", id="ra." + catalog_id, name=a.get("name") or "")))
        if a.get("hasLyrics", True):
            menu.insert(1, ("Lyrics", "RunPlugin(%s)" % url(
                action="lyrics", cid=catalog_id, name=a.get("name") or "")))
        menu.insert(2, ("Credits", "RunPlugin(%s)" % url(action="credits", cid=catalog_id, name=a.get("name") or "")))
        menu.insert(3, ("Go to artist", "RunPlugin(%s)" % url(action="songartist", cid=catalog_id)))
    if menu:
        li.addContextMenuItems(menu)
    preview = ((a.get("previews") or [{}])[0] or {}).get("url", "")
    return url(action="play", id=res.get("id", ""), cid=catalog_id or "", lib=1 if lib else 0,
               preview=preview), li


def add_song(res):
    u, li = song_entry(res)
    xbmcplugin.addDirectoryItem(HANDLE, u, li, False)


def add_video(res):
    a = res.get("attributes") or {}
    pp = a.get("playParams") or {}
    lib = is_library(res)
    catalog_id = pp.get("catalogId") or ("" if lib else pp.get("id") or res.get("id"))
    li = xbmcgui.ListItem(a.get("name") or "?")
    tag = li.getVideoInfoTag()
    tag.setMediaType("musicvideo")
    tag.setTitle(a.get("name") or "")
    tag.setArtists([a.get("artistName") or ""])
    if a.get("durationInMillis"):
        tag.setDuration(int(a["durationInMillis"] / 1000))
    thumb = art(a, 720)
    li.setArt({"thumb": thumb, "icon": thumb, "fanart": thumb})
    li.setProperty("IsPlayable", "true")
    if edit_menu(res):
        li.addContextMenuItems(edit_menu(res))
    preview = ((a.get("previews") or [{}])[0] or {})
    xbmcplugin.addDirectoryItem(HANDLE, url(
        action="video", id=res.get("id", ""), cid=catalog_id or "", lib=1 if lib else 0,
        preview=preview.get("hlsUrl") or preview.get("url") or ""), li, False)


def add_station(res):
    a = res.get("attributes") or {}
    pp = a.get("playParams") or {}
    name = a.get("name") or "?"
    li = xbmcgui.ListItem(name)
    thumb = art(a)
    li.setArt({"thumb": thumb, "icon": thumb, "fanart": thumb})
    li.getMusicInfoTag().setTitle(name)
    li.setProperty("IsPlayable", "true")
    if pp.get("format") == "stream" or a.get("isLive"):
        u = url(action="live", pp=json.dumps(pp), name=name)
        li.addContextMenuItems([("Schedule", "RunPlugin(%s)" % url(
            action="schedule", id=pp.get("id") or res.get("id", ""), name=name))])
    else:
        u = url(action="station", id=pp.get("id") or res.get("id", ""), name=name)
    xbmcplugin.addDirectoryItem(HANDLE, u, li, False)


def add_container(res):
    a = res.get("attributes") or {}
    kind = res.get("type", "")
    lib = 1 if is_library(res) else 0
    label = a.get("name") or "?"
    if a.get("artistName") and "album" in kind:
        label = "%s - %s" % (a["artistName"], label)
    if kind == "library-playlist-folders":
        folder(label, art(a), action="plfolder", id=res["id"])
    elif "album" in kind:
        folder(label, art(a), menu=edit_menu(res), action="album", id=res["id"], lib=lib)
    elif "playlist" in kind:
        folder(label, art(a), menu=edit_menu(res), action="playlist", id=res["id"], lib=lib)
    elif kind == "library-artists":
        folder(label, art(a), action="libartist", id=res["id"])
    elif kind == "social-profiles":
        label = a.get("name") or a.get("handle") or label
        if a.get("handle"):
            label = "%s (@%s)" % (label, a["handle"])
        folder(label, art(a), menu=[
            ("Follow", "RunPlugin(%s)" % url(action="follow", id=res["id"], on=1)),
            ("Unfollow", "RunPlugin(%s)" % url(action="follow", id=res["id"], on=0)),
            ("Accept follow request", "RunPlugin(%s)" % url(action="answer", id=res["id"], accept=1)),
            ("Decline follow request", "RunPlugin(%s)" % url(action="answer", id=res["id"], accept=0)),
            ("Cancel my follow request", "RunPlugin(%s)" % url(action="cancelreq", id=res["id"])),
            ("Not interested (hide suggestion)", "RunPlugin(%s)" % url(action="dismissfriend", id=res["id"])),
            ("Block", "RunPlugin(%s)" % url(action="block", id=res["id"], on=1)),
            ("Unblock", "RunPlugin(%s)" % url(action="block", id=res["id"], on=0))],
            action="profile", id=res["id"])
    elif kind in ("apple-curators", "curators"):
        folder(label, art(a), action="curator", kind=kind, id=res["id"])
    elif "artist" in kind:
        folder(label, art(a), action="artist", id=res["id"])


def add_recommendation(res):
    a = res.get("attributes") or {}
    title = (a.get("title") or {}).get("stringForDisplay") or res.get("id")
    folder(title, action="listennow", id=res.get("id", ""))


PINS_PROP = "applemusic.pins"


def load_pins(fresh=None):
    """The library's pinned ids, so menus offer Unpin on pinned items
    everywhere, not only in the Pinned folder. One request, kept for 5
    minutes in a home window property (cleared when pins change); fresh
    replaces it with ids just read."""
    import time
    home = xbmcgui.Window(10000)
    if fresh is not None:
        home.setProperty(PINS_PROP, json.dumps({"t": time.time(), "ids": fresh}))
        PIN_CTX["ids"] = fresh
        return
    try:
        held = json.loads(home.getProperty(PINS_PROP) or "{}")
    except ValueError:
        held = {}
    if held and time.time() - held.get("t", 0) < 300:
        PIN_CTX["ids"] = held.get("ids") or []
        return
    try:
        load_pins([r.get("id") for r in Api().pins()])
    except Exception as exc:
        kodiutils.log_error("Could not read pins: %s" % exc)


def forget_pins():
    xbmcgui.Window(10000).clearProperty(PINS_PROP)


def add_any(items):
    if media_user_token() and PIN_CTX.get("ids") is None and any(
            str(r.get("type", "")).startswith("library-")
            or ((r.get("relationships") or {}).get("library") or {}).get("data") for r in items):
        load_pins()
    # Favourite or not, so the menu offers one of Favourite / Remove from
    # favourites (a request per 100 items of each type, 8 at a time).
    if media_user_token() and items and "ratings" not in FAV_CTX:
        try:
            # Asked by catalogue id, also for library items (their catalogue
            # id from playParams): /v1/me/library with library ids answered
            # with no items, and the web player only asks the catalogue.
            owners = {}
            for r in items:
                ckind, cid = catalog_ref(r)
                if cid and ckind in ("songs", "albums", "playlists", "music-videos", "artists"):
                    owners.setdefault((ckind, cid), []).append(r.get("id"))
            states = Api().ratings([{"type": k, "id": i} for k, i in owners])
            FAV_CTX["ratings"] = {rid: states[i] for (k, i), rids in owners.items() if i in states
                                  for rid in rids}
        except Exception as exc:
            kodiutils.log_error("Favourite states failed: %s" % exc)
    if media_user_token():
        catalog = [r for r in items if not str(r.get("type", "")).startswith("library-")]
        if catalog:
            owned = sum(1 for r in catalog if ((r.get("relationships") or {}).get("library") or {}).get("data"))
            kodiutils.log("%d of %d catalogue item(s) are in your library" % (owned, len(catalog)))
    gone = removed_ids()
    for n, res in enumerate(items):
        if res.get("id") in gone:
            continue
        if PLAYLIST_CTX.get("id"):
            PLAYLIST_CTX["count"] = len(items)
            # Its place in the playlist: a song added twice has one library
            # id for both copies, so removing or moving one needs the place.
            res["_pos"] = n
        if res.get("type") == "personal-recommendation":
            add_recommendation(res)
        elif "song" in res.get("type", ""):
            add_song(res)
        elif "music-video" in res.get("type", ""):
            add_video(res)
        elif "station" in res.get("type", ""):
            add_station(res)
        elif res.get("type") == "concerts":
            add_concert(res)
        else:
            add_container(res)


# -- menus ------------------------------------------------------------------

def root():
    if not media_user_token():
        folder("Sign in with Apple ID", action="signin")
    folder("Search", action="search")
    if media_user_token():
        folder("Listen Now", action="listennow")
    folder("Browse", action="browse")
    folder("Charts", action="charts")
    folder("Radio", action="radio")
    folder("Concerts", action="concerts")
    if media_user_token():
        folder("Recently Played", action="recent")
        folder("Replay", action="replay")
        folder("Friends", action="social")
        folder("Library", action="library")
    end()


def listen_now(api, rec_id=None):
    recs = api.recommendations()
    if not rec_id:
        add_any(recs)
        return end()
    rec = next((r for r in recs if r.get("id") == rec_id), None)
    add_any(((rec or {}).get("relationships") or {}).get("contents", {}).get("data", []))
    end("albums")


def browse(api, shelf=None):
    shelves = api.browse()
    if not shelf:
        for sid, name, _ in shelves:
            folder(name, action="browse", id=sid)
        return end()
    for sid, name, items in shelves:
        if sid == shelf:
            add_any(items)
    end("albums")


def replay(api, view=None):
    if not view:
        folder("Top Songs", action="replay", view="top-songs")
        folder("Top Albums", action="replay", view="top-albums")
        folder("Top Artists", action="replay", view="top-artists")
        return end()
    add_any(api.replay(view))
    end({"top-songs": "songs", "top-artists": "artists"}.get(view, "albums"))


def search_term(prompt, key):
    """The words to search for. When Kodi reloads a search's results
    (Container.Refresh after a context-menu action, while that list is
    open), the last words are reused instead of asking again."""
    home = xbmcgui.Window(10000)
    prop = "applemusic.search." + key
    here = BASE + (sys.argv[2] if len(sys.argv) > 2 else "")
    if xbmc.getInfoLabel("Container.FolderPath") == here and home.getProperty(prop):
        return home.getProperty(prop)
    term = kodiutils.input_text(prompt)
    if term:
        home.setProperty(prop, term)
    return term


def library_search(api):
    term = search_term("Search your library", "library")
    if not term:
        return xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    res = api.library_search(term)
    for kind in ("library-artists", "library-albums", "library-playlists", "library-songs", "library-music-videos"):
        add_any((res.get(kind) or {}).get("data", []))
    end("songs")


def search(api, term=None):
    term = term or search_term("Search Apple Music", "catalogue")
    if not term:
        return xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    try:
        others = [t for t in api.suggestions(term) if t.lower() != term.lower()]
    except Exception as exc:
        kodiutils.log_error("Search suggestions failed: %s" % exc)
        others = []
    if others:
        folder("Suggestions: %s" % ", ".join(others[:4]), action="suggest", term=term)
    res = api.search(term)
    for kind, label in (("artists", "Artists"), ("albums", "Albums"), ("playlists", "Playlists"),
                        ("songs", "Songs"), ("music-videos", "Music Videos")):
        block = res.get(kind) or {}
        add_any(block.get("data", []))
        if block.get("next"):
            folder("More %s..." % label, action="searchmore", term=term, kind=kind, offset=25)
    end("songs")


def search_more(api, term, kind, offset):
    items, more = api.search_type(term, kind, offset)
    add_any(items)
    if more:
        folder("More...", action="searchmore", term=term, kind=kind, offset=offset + 25)
    end("songs")


def suggest(api, term):
    for t in api.suggestions(term):
        folder(t, action="search", term=t)
    end()


def charts(api, kind=None):
    if not kind:
        folder("Top Songs", action="charts", kind="songs")
        folder("Top Albums", action="charts", kind="albums")
        folder("Top Playlists", action="charts", kind="playlists")
        return end()
    for chart in api.charts().get(kind, []):
        add_any(chart.get("data", []))
    end("songs" if kind == "songs" else "albums")


def recent(api, kind=None):
    if not kind:
        folder("Songs", action="recent", kind="tracks")
        folder("Albums, Playlists & Stations", action="recent", kind="played")
        folder("Heavy Rotation", action="recent", kind="heavy")
        return end()
    add_any({"tracks": api.recent_tracks, "heavy": api.heavy_rotation}.get(kind, api.recent_played)())
    end("songs")


def radio(api, kind=None, genre=None):
    if not kind:
        folder("Live Radio", action="radio", kind="live")
        folder("Broadcast Radio", action="radio", kind="broadcast")
        if media_user_token():
            folder("Your Station", action="radio", kind="personal")
            folder("Recent Stations", action="radio", kind="recent")
        folder("Stations by Genre", action="radio", kind="genres")
        return end()
    if kind == "genres":
        for g in api.station_genres():
            folder((g.get("attributes") or {}).get("name") or g["id"], action="radio", kind="genre", id=g["id"])
        return end()
    if kind == "broadcast":
        # The other broadcasters' live stations on Apple's Radio page (the
        # Broadcast Radio group in Kodi's Radio section). Played here, the
        # player shows each song's title, artist and cover.
        add_any([r for r in api.radio_page_live()
                 if ((r.get("attributes") or {}).get("stationProviderName") or "Apple Music") != "Apple Music"])
        return end("songs")
    items = {"live": api.live_stations, "personal": api.personal_station,
             "recent": api.recent_stations}.get(kind)
    add_any(items() if items else api.genre_stations(genre))
    end("songs")


def library(api, kind=None):
    if not kind:
        folder("Pinned", action="pins")
        folder("Playlists", action="library", kind="playlists")
        folder("Albums", action="library", kind="albums")
        folder("Artists", action="library", kind="artists")
        folder("Songs", action="library", kind="songs")
        folder("Music Videos", action="library", kind="music-videos")
        folder("Recently Added", action="library", kind="recently-added")
        folder("Search Your Library", action="libsearch")
        return end()
    if kind == "recently-added":
        add_any(api.recently_added())
        return end("albums")
    if kind == "playlists":
        # Folders first (documented playlist-folders); flat list if refused.
        try:
            add_any(api.folder_children())
            return end("albums")
        except Exception as exc:
            kodiutils.log_error("Playlist folders unavailable, listing flat: %s" % exc)
    add_any(api.library(kind))
    end({"songs": "songs", "artists": "artists", "music-videos": "musicvideos"}.get(kind, "albums"))


def artist(api, artist_id, section=None):
    if not section:
        li = xbmcgui.ListItem("Artist Station")
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url(action="station", id="ra." + artist_id, name="Artist Station"), li, False)
        for label, view in (("Latest Release", "latest-release"), ("Top Songs", "top-songs"),
                            ("Albums", "full-albums"), ("Singles & EPs", "singles"),
                            ("Live Albums", "live-albums"), ("Compilations", "compilation-albums"),
                            ("Appears On", "appears-on-albums"), ("Music Videos", "top-music-videos"),
                            ("Playlists", "featured-playlists"), ("Similar Artists", "similar-artists"),
                            ("Upcoming Concerts", "concerts")):
            folder(label, action="artist", id=artist_id, section=view)
        return end()
    if section == "concerts":
        shows = api.artist_concerts(artist_id)
        for res in shows:
            add_concert(res)
        if not shows:
            info_item("No upcoming concerts listed")
        return end()
    if section == "latest-release":
        add_any(api.artist_latest(artist_id))
        return end("albums")
    add_any(api.artist_view(artist_id, section))
    end({"top-songs": "songs", "top-music-videos": "musicvideos"}.get(section, "albums"))


# -- concerts ---------------------------------------------------------------
# The web player's Concerts page: the hub for a city (a geohash from its
# city list, lib/api.py CONCERT_CITIES), then a concert's artists, venue and
# ticket sellers. Kodi can't sell tickets, so the sellers are only named.

CONCERTS_FILE = "concerts.json"


def info_item(label, plot="", icon="", fanart=""):
    li = xbmcgui.ListItem(label)
    if icon or fanart:
        li.setArt({k: v for k, v in (("thumb", icon), ("icon", icon), ("fanart", fanart)) if v})
    if plot:
        li.getMusicInfoTag().setComment(plot)
    li.setProperty("IsPlayable", "false")
    xbmcplugin.addDirectoryItem(HANDLE, url(action="noop"), li, False)


def concert_place(api):
    """(geohash, place name) chosen for Concerts; the storefront's first city
    in the web player's list until one is chosen."""
    saved = kodiutils.read_json(CONCERTS_FILE, {}) or {}
    if saved.get("geohash"):
        return saved["geohash"], saved.get("name") or saved.get("city") or saved["geohash"]
    return api.concert_cities()[0]


def concert_city(api):
    """Pick a city: its country (the storefront's first), then its state or
    region, then the city, largest first. Back goes up a level."""
    places = api.concert_places()
    saved = kodiutils.read_json(CONCERTS_FILE, {}) or {}
    mine = api.storefront().upper()
    codes = sorted(places, key=lambda c: (c != mine, places[c]["name"]))
    dialog = xbmcgui.Dialog()
    country = state = None
    while True:
        if country is None:
            pick = dialog.select("Concerts near: country", [places[c]["name"] for c in codes],
                                 preselect=codes.index(saved["country"]) if saved.get("country") in codes else 0)
            if pick < 0:
                return
            country = codes[pick]
            states = sorted(places[country]["states"])
            state = states[0] if len(states) == 1 else None
        states = sorted(places[country]["states"])
        if state is None:
            pick = dialog.select("Concerts near: %s" % places[country]["name"], states,
                                 preselect=states.index(saved["state"]) if saved.get("state") in states else 0)
            if pick < 0:
                country = None
                continue
            state = states[pick]
        cities = places[country]["states"][state]
        names = [name for name, _ in cities]
        pick = dialog.select("Concerts near: %s" % (state or places[country]["name"]), names,
                             preselect=names.index(saved["city"]) if saved.get("city") in names else 0)
        if pick < 0:
            state = None
            if len(states) == 1:
                country = None
            continue
        city, geohash = cities[pick]
        name = ", ".join(x for x in (city, state or places[country]["name"]) if x)
        kodiutils.write_json(CONCERTS_FILE, {"geohash": geohash, "name": name, "city": city,
                                             "state": state, "country": country})
        xbmc.executebuiltin("Container.Refresh")
        return


def concert_when(a):
    """The concert's local start, e.g. "Sat 2 Jan 2027, 19:00", from its UTC
    start and time zone; the date alone if the zone can't be applied."""
    start = a.get("startISODateTime") or ""
    try:
        from datetime import datetime
        when = datetime.strptime(start[:19], "%Y-%m-%dT%H:%M:%S")
        try:
            from datetime import timezone
            from zoneinfo import ZoneInfo
            when = when.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(a["timezone"]))
            return when.strftime("%a %d %b %Y, %H:%M")
        except Exception:
            return when.strftime("%a %d %b %Y")
    except ValueError:
        return start[:10]


def concert_venue(res):
    venue = ((((res.get("relationships") or {}).get("venues") or {}).get("data") or [{}])[0].get("attributes") or {})
    place = venue.get("structuredAddress") or {}
    where = ", ".join(x for x in (place.get("city"), place.get("region") or place.get("country")) if x)
    return venue.get("name") or "", where, ", ".join(
        x for x in (place.get("address"), place.get("city"), place.get("region"), place.get("postCode"),
                    place.get("country")) if x)


def concert_artists(res):
    return ((res.get("relationships") or {}).get("artists") or {}).get("data") or []


def add_concert(res):
    a = res.get("attributes") or {}
    venue, where, _ = concert_venue(res)
    artists = concert_artists(res)
    label = "%s  -  %s" % (concert_when(a), a.get("name") or "?")
    li = xbmcgui.ListItem(label, label2=" / ".join(x for x in (venue, where) if x))
    thumb = art((artists[0].get("attributes") or {}) if artists else {})
    if thumb:
        li.setArt({"thumb": thumb, "icon": thumb, "fanart": thumb})
    tag = li.getMusicInfoTag()
    tag.setTitle(a.get("name") or "")
    tag.setArtist(", ".join((x.get("attributes") or {}).get("name", "") for x in artists))
    tag.setComment("\n".join(x for x in (concert_when(a), venue, where) if x))
    xbmcplugin.addDirectoryItem(HANDLE, url(action="concert", id=res["id"]), li, True)


def concerts(api, section=None):
    geohash, city = concert_place(api)
    hub = api.concerts_hub(geohash)
    if not section:
        li = xbmcgui.ListItem("Location: %s (change)" % city)
        xbmcplugin.addDirectoryItem(HANDLE, url(action="concertcity"), li, False)
        for key, title, items in hub:
            folder("%s (%d)" % (title, len(items)), action="concerts", section=key)
        if not hub:
            info_item("No concerts listed near %s" % city)
        return end()
    for key, _, items in hub:
        if key == section:
            for res in items:
                add_concert(res)
    end()


def concert_page(api, concert_id):
    res = api.concert(concert_id)
    if not res:
        info_item("This concert is no longer listed")
        return end()
    a = res.get("attributes") or {}
    venue, _, address = concert_venue(res)
    artists = concert_artists(res)
    thumb = art((artists[0].get("attributes") or {}) if artists else {})
    # Kodi's own icons for the date, venue and tickets (Estuary has them; a
    # skin without them shows its default); the artist's picture behind.
    info_item(concert_when(a), a.get("name") or "", "DefaultYear.png", thumb)
    if venue:
        info_item("Venue: %s" % venue, address, "DefaultCountry.png", thumb)
    add_any(artists)
    sellers = [t.get("vendor") for t in (a.get("tickets") or []) if t.get("vendor")]
    if sellers:
        info_item("Tickets: %s" % ", ".join(sellers), a.get("url") or "", "DefaultTags.png", thumb)
    end()


# -- playback ---------------------------------------------------------------

def isa_version():
    """inputstream.adaptive's version as (major, minor, patch).

    Some builds put a number in front of the real version: CoreELEC 21.3
    community builds call 21.5.26 "666.21.5.26-p3i.2" (#206). Real versions
    follow Kodi's (19-23), so a leading number of 100 or more is dropped.
    (0, 0, 0) when it cannot be read."""
    try:
        raw = xbmcaddon.Addon("inputstream.adaptive").getAddonInfo("version")
        # Each part's leading digits ("26-p3i" is 26)
        parts = [int(re.match(r"\d*", t).group() or 0) for t in str(raw).split(".")]
    except Exception:
        return (0, 0, 0)
    while len(parts) > 1 and parts[0] >= 100:
        parts = parts[1:]
    return tuple((parts + [0, 0, 0])[:3])


def isa_json_drm():
    # The JSON inputstream.adaptive.drm property from 22.1.5; before it the
    # legacy license properties (21.x ignores the JSON one: no decrypter).
    return isa_version() >= (22, 1, 5)


def ensure_widevine():
    """inputstreamhelper's check, once per Kodi session: it took 5 s on a
    play in testing, long enough for Kodi to kill the plugin."""
    home = xbmcgui.Window(10000)
    if home.getProperty("applemusic.widevine_ok") == "1":
        return
    # Marked before the check, not after: when the check took over 5 s Kodi
    # killed the plugin mid-check, so it never got marked and every song
    # in the queue repeated it and was skipped (seen in a test log).
    home.setProperty("applemusic.widevine_ok", "1")
    try:
        import inputstreamhelper
        if not inputstreamhelper.Helper("hls", drm="com.widevine.alpha").check_inputstream():
            kodiutils.log_error("inputstreamhelper reports Widevine is not ready")
    except ImportError:
        pass
    except Exception as exc:
        kodiutils.log_error("inputstreamhelper: %s" % exc)


def isa_item(manifest, lic):
    ensure_widevine()
    li = xbmcgui.ListItem(path=manifest)
    li.setProperty("inputstream", "inputstream.adaptive")
    # Kodi 21's music player (PAPlayer) never calls OpenStream/EnableStream
    # on an inputstream addon (VideoPlayerCodec::Init), and ISA only hands out
    # samples from opened, enabled streams (CSession::GetNextSample), so a
    # song fails there with "Unable to Init Codec". This documented property
    # (STREAM_PROPERTY_INPUTSTREAM_PLAYER, read by CPlayerCoreFactory) sends
    # the item to the video player, which opens the stream.
    li.setProperty("inputstream-player", "videodefaultplayer")
    # A video MIME type, so a song queued after a local or Plex song isn't
    # handed to PAPlayer: for gapless playback Kodi resolves the next item
    # and gives it to the playing PAPlayer unless the item IsVideo()
    # (CApplication's GUI_MSG_QUEUE_NEXT_ITEM; IsVideo() is true for a
    # "video/" MIME type). PAPlayer ignores inputstream-player and failed;
    # skipped, Kodi starts the item normally and the property applies. The
    # stream type reaches ISA separately (manifest_type, or .m3u8 in the URL).
    li.setMimeType("video/vnd.apple.mpegurl")
    kodiutils.log("Build %s: stream marked video/vnd.apple.mpegurl (keeps it from PAPlayer)" % BUILD)
    li.setContentLookup(False)
    if isa_json_drm():
        li.setProperty("inputstream.adaptive.drm", json.dumps({"com.widevine.alpha": {
            "license": {"server_url": lic, "req_headers": "Content-Type=application%2Foctet-stream"}}}))
        kodiutils.log("DRM: json drm property")
    else:
        li.setProperty("inputstream.adaptive.manifest_type", "hls")
        li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
        li.setProperty("inputstream.adaptive.license_key",
                       "%s|Content-Type=application%%2Foctet-stream|R{SSM}|" % lic)
        kodiutils.log("DRM: legacy properties")
    return li


def sign_in(api):
    """Apple ID sign-in with two-factor authentication (lib/auth.py, ported
    from plugin.video.appletv), then a media-user-token minted the same way
    the Apple TV addon does -- the token Apple Music accepts."""
    from lib.auth import AppleAuth, STATUS_NEEDS_2FA, STATUS_OK
    account = kodiutils.input_text("Apple ID (email)")
    if not account:
        return
    password = kodiutils.input_text("Password", hidden=True)
    if not password:
        return
    auth = AppleAuth()
    status = auth.login(account, password)
    if status == STATUS_NEEDS_2FA:
        code = kodiutils.input_numeric("Two-factor code (check your Apple devices)")
        if not code:
            return
        status = auth.submit_2fa_code(code)
    if status != STATUS_OK:
        kodiutils.ok_dialog("Sign-in failed. Check your Apple ID, password and code, then try again.")
        return
    token = auth.authorize_media(api.tv_token())
    if not token:
        kodiutils.ok_dialog("Signed in, but Apple did not issue a music token. See the log.")
        return
    kodiutils.notify("Signed in")
    xbmc.executebuiltin("Container.Refresh")


def sign_out():
    from lib.auth import AppleAuth
    if not xbmcgui.Dialog().yesno("Apple Music", "Sign out of your Apple ID?"):
        return
    AppleAuth().clear()
    kodiutils.notify("Signed out")
    xbmc.executebuiltin("Container.Refresh")


# setting audio_quality: 0 AAC 256, 1 Dolby Atmos, 2 Lossless (ALAC).
QUALITY = {1: "ec-3", 2: "alac"}

# Lossless is built but switched off: InputStream Adaptive has no ALAC codec
# (absent from its audio codec lists in Omega, Piers and master), so it
# rejects the variant ("Cannot add EXT-X-STREAM-INF variant due to unhandled
# data"). If a future ISA adds ALAC: set this True (or make it check the ISA
# version), add "Lossless" (string 30016) to audio_quality's lvalues in
# resources/settings.xml, and test. enhanced_variant() already picks the
# best alac variant and checks it carries a Widevine key.
LOSSLESS_SUPPORTED = False


def kodi_setting(name):
    """A Kodi system setting via JSON-RPC (Settings.GetSettingValue); None
    if it can't be read."""
    try:
        res = json.loads(xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "Settings.GetSettingValue",
            "params": {"setting": name}})))
        return res["result"]["value"]
    except Exception:
        return None


def eac3_passthrough():
    """Kodi passes E-AC-3 to the receiver untouched: both "Allow
    passthrough" and its E-AC-3 option are on. Without that, Kodi decodes
    Dolby Atmos itself with its FFmpeg, which can't read Atmos's extra
    substreams ("Additional substreams is not implemented" in a test log);
    the stream's first frames failed and the sound came ~15 s late."""
    return bool(kodi_setting("audiooutput.passthrough")) and bool(kodi_setting("audiooutput.eac3passthrough"))


def plain_audio_item(asset):
    """Your own uploaded or iTunes Match file: Apple serves it as plain audio (no DRM) from a signed
    https URL that expires after 24 hours, so Kodi can play it directly."""
    url = asset["URL"]
    li = xbmcgui.ListItem(path=url)
    li.setMimeType(parse_qs(urlparse(url).query).get("response-content-type", ["audio/mpeg"])[0])
    li.setContentLookup(False)
    return li
    

def full_track(api, item_id, catalog_id, lib):
    use_lib = lib and not catalog_id
    adam = item_id if use_lib else catalog_id
    want = QUALITY.get(kodiutils.get_setting_int("audio_quality", 0))
    if want == "alac" and not LOSSLESS_SUPPORTED:
        kodiutils.log("Lossless is not supported by InputStream Adaptive yet; playing AAC")
        want = None
    if want == "ec-3" and not eac3_passthrough():
        kodiutils.log("Dolby Atmos needs E-AC-3 passthrough to an Atmos receiver "
                      "(Kodi's audio settings); it is off, so playing AAC")
        want = None
    if want and catalog_id:
        try:
            found = api.enhanced_variant(catalog_id, want)
        except Exception as exc:
            kodiutils.log_error("Enhanced variant lookup failed: %s" % exc)
            found = None
        if found:
            kodiutils.log("Experimental %s: %s" % (found[1], found[0].rsplit("/", 1)[-1]))
            return isa_item(proxy.master_url(found[0], catalog_id, False, found[1]),
                            proxy.license_url(catalog_id, False))
        kodiutils.log("No %s version of this song; playing AAC" % want)
    data = api.web_playback(adam, use_lib)
    song = data["songList"][0]
    flavors = [a.get("flavor") for a in song.get("assets", [])]
    kodiutils.log("webPlayback OK: song keys %s, flavors %s" % (sorted(song), flavors))
    assets = song.get("assets", [])
    if use_lib and assets and not any(flavors) and assets[0].get("URL"):
        return plain_audio_item(assets[0])
    asset = next((a for a in song.get("assets", []) if a.get("flavor") == FLAVOR), None)
    if not asset or not asset.get("URL"):
        raise AppleMusicError("no %s asset (have %s)" % (FLAVOR, flavors))
    return isa_item(proxy.master_url(asset["URL"], adam, use_lib), proxy.license_url(adam, use_lib))


def social(api, section=None, profile_id=None):
    """Friends (routes and include lists from music.apple.com's bundle):
    your profile's following / followers / requests / shared playlists /
    listening to, a friend's profile, and finding someone by handle."""
    prof = api.social_profile(profile_id) if profile_id else api.my_profile()
    if prof is None:
        kodiutils.notify("No Apple Music profile found")
        return end()
    rels = prof.get("relationships") or {}
    if not section:
        a = prof.get("attributes") or {}
        kodiutils.log("Social profile %s: attributes %s, relationships %s" % (
            prof.get("id"), sorted(a), {k: len(v.get("data", [])) for k, v in rels.items()}))
        sections = (("Listening To", "listening-to"), ("Shared Playlists", "shared-playlists"),
                    ("Following", "followees"), ("Followers", "followers"))
        if not profile_id:
            sections += (("Follow Requests", "pending-followers"),)
        if getattr(api, "social_limited", False) and not profile_id:
            # Only what Apple gave without a request signature.
            sections = (("Shared Playlists", "shared-playlists"),)
            kodiutils.notify("Apple only shows following, followers and requests to some sign-ins")
        for label, key in sections:
            n = len((rels.get(key) or {}).get("data", []))
            folder("%s (%d)" % (label, n), action="profile" if profile_id else "social",
                   id=profile_id or "", section=key)
        if not profile_id:
            folder("People you might know", action="suggestedfriends")
            folder("Blocked and sent requests", action="socialextra")
            folder("Find someone by handle", action="findprofile")
        return end()
    add_any((rels.get(section) or {}).get("data", []))
    end("albums")


def find_profile(api):
    handle = kodiutils.input_text("Apple Music handle")
    if not handle:
        return xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    add_any(api.find_profile(handle))
    end()


def share_playlist(api, p):
    """Add a library playlist to the ones shown on your profile. The web
    player replaces the whole list (PUT), so the current list is read first
    and the call is refused unless every current entry is a library playlist
    id -- otherwise it would drop them."""
    prof = api.my_profile() or {}
    current = ((prof.get("relationships") or {}).get("shared-playlists") or {}).get("data", [])
    ids = [x.get("id") for x in current]
    if any(not str(i).startswith("p.") for i in ids):
        kodiutils.log_error("Shared playlists are not library ids (%s); not replacing them" % ids[:5])
        return kodiutils.notify("Could not update your profile's playlists safely")
    if p["id"] in ids:
        return kodiutils.notify("Already on your profile")
    api.share_playlists(ids + [p["id"]])
    kodiutils.notify("Shown on your profile: %s" % p.get("name", ""))


def show_credits(api, p):
    lines = []
    for title, people in api.credits(p["cid"]):
        lines.append("[B]%s[/B]" % title)
        lines += ["%s - %s" % (n, r) if r else n for n, r in people]
        lines.append("")
    if not lines:
        return kodiutils.notify("No credits for this song")
    xbmcgui.Dialog().textviewer("Credits: %s" % p.get("name", ""), "\n".join(lines))


def show_schedule(api, p):
    import datetime
    lines = []
    for e in api.station_schedule(p["id"]):
        try:
            start = datetime.datetime.strptime(e.get("startTime", ""), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).astimezone().strftime("%a %H:%M")
        except ValueError:
            start = e.get("startTime", "")
        lines.append("%s  %s" % (start, e.get("title") or (e.get("description") or {}).get("standard", "")))
    if not lines:
        return kodiutils.notify("No schedule for this station")
    xbmcgui.Dialog().textviewer("Schedule: %s" % p.get("name", ""), "\n".join(lines))


def go_to_artist(api, p):
    artist_id = api.song_artist_id(p["cid"])
    if not artist_id:
        return kodiutils.notify("No artist found")
    xbmc.executebuiltin("Container.Update(%s)" % url(action="artist", id=artist_id))


def queue_autoplay(api, catalog_id):
    """When the song being resolved is the last in the queue, continue the
    way the web player does: an autoplay station seeded from this song
    (POST /v1/me/stations/continuous), its tracks queued, then a "(more)"
    entry that fetches the station's next tracks."""
    if not (catalog_id and media_user_token() and kodiutils.get_setting_bool("autoplay", True)):
        return
    try:
        playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
        if playlist.size() == 0 or playlist.getposition() < playlist.size() - 1:
            return
        station, tracks = api.autoplay([catalog_id])
        kodiutils.log("Autoplay station %s with %d track(s)" % (station, len(tracks)))
        for t in tracks:
            u, item = song_entry(t)
            playlist.add(u, item)
        if station:
            more = xbmcgui.ListItem("Autoplay (more)")
            more.setProperty("IsPlayable", "true")
            more.getMusicInfoTag().setTitle("Autoplay (more)")
            playlist.add(url(action="station", id=station, name="Autoplay"), more)
    except Exception as exc:
        kodiutils.log_error("Autoplay failed: %s" % exc)


# Any folder Kodi's music scanner reads (if the add-on was ever added as a
# music source) is answered with nothing to import or open, so nothing is
# crawled; playback is still allowed.
SCAN_SAFE = ("play", "station", "live", "video", "iptv_channels", "iptv_epg", "noop",
             "test_connection")


def favourite(api, p):
    on = p.get("on") == "1"
    api.favorite(p["kind"], p["id"], on)
    kodiutils.notify(("Favourited: %s" if on else "Removed from favourites: %s") % p.get("name", ""))
    # Redraw the list so its menu shows the other entry now.
    xbmc.executebuiltin("Container.Refresh")


def pins(api):
    items = api.pins()
    load_pins([r.get("id") for r in items])
    if not items:
        kodiutils.notify("Nothing pinned. Use \"Pin in library\" on a library item.")
    add_any(items)
    end("albums")


def pin(api, p):
    on = p.get("on") == "1"
    if on:
        # The menu can't tell what is pinned without asking Apple for every
        # list, so check here: pinning a pinned item answered HTTP 400
        # "Pins limit exceeded."
        forget_pins()
        load_pins()
        if p["id"] in (PIN_CTX.get("ids") or []):
            return kodiutils.notify("Already pinned: %s" % p.get("name", ""))
    api.pin(p["id"], on)
    forget_pins()
    kodiutils.notify(("Pinned: %s" if on else "Unpinned: %s") % p.get("name", ""))
    xbmc.executebuiltin("Container.Refresh")


def pin_move(api, p):
    """The web player moves a pin by placing it after another pin (or at the
    top), so up is "after the one two above" and down "after the next"."""
    # "after" is the other pin's position id (meta.libraryPin.positionUUID,
    # as the web player sends it), not its library id: a library id answered
    # HTTP 500 "append pin failed: Missing location reference".
    pins = api.pins()
    ids = [r.get("id") for r in pins]
    if p["id"] not in ids:
        return kodiutils.notify("Pin not found")
    i = ids.index(p["id"])
    j = i + int(p.get("delta", "0"))
    if j < 0 or j >= len(ids) or j == i:
        return
    rest = [r for r in pins if r.get("id") != p["id"]]
    after = (((rest[j - 1].get("meta") or {}).get("libraryPin") or {}).get("positionUUID")
             if j > 0 else None)
    if j > 0 and not after:
        return kodiutils.notify("Apple gave no position for that pin")
    api.pin_move(p["id"], after)
    forget_pins()
    xbmc.executebuiltin("Container.Refresh")


def playlist_suggestions(api, playlist_id):
    SUGGEST_CTX["id"] = playlist_id
    songs = api.playlist_suggestions(playlist_id)
    if not songs:
        kodiutils.notify("No suggestions for this playlist")
    add_any(songs)
    end("songs")


def playlist_add_to(api, p):
    api.playlist_add(p["pl"], [{"id": p["id"], "type": p["type"]}])
    kodiutils.notify("Added to the playlist: %s" % p.get("name", ""))


def suggested_friends(api):
    people = api.suggested_friends()
    if not people:
        kodiutils.notify("Apple has no suggestions right now")
    add_any(people)
    end()


def social_extra(api, section=None):
    """Blocked profiles and follow requests you sent. The web player never
    lists these, so they are asked for as profile relationships; if Apple
    refuses, that is said rather than showing an empty list as fact."""
    keys = (("Blocked", "blocked-profiles"), ("Follow requests you sent", "pending-followees"))
    if not section:
        found = api.my_profile_lists([k for _, k in keys])
        for label, key in keys:
            n = found.get(key)
            folder("%s (%s)" % (label, "unavailable" if n is None else len(n)), action="socialextra", section=key)
        return end()
    items = api.my_profile_lists([section]).get(section)
    if items is None:
        kodiutils.notify("Apple doesn't list these for the web player")
        items = []
    add_any(items)
    end()


def rate(api, p):
    value = int(p.get("value", "0")) or None
    api.rate(p["kind"], p["id"], value)
    kodiutils.notify({1: "Loved", -1: "Disliked"}.get(value, "Rating cleared") + ": %s" % p.get("name", ""))


def playlist_edit(api, p):
    field = p.get("field", "name")
    heading = "New name for %s" % p.get("name", "") if field == "name" else "Description for %s" % p.get("name", "")
    value = kodiutils.input_text(heading)
    if value is None:
        return
    api.playlist_edit(p["id"], {field: value})
    kodiutils.notify("Playlist updated")
    xbmc.executebuiltin("Container.Refresh")


def playlist_move(api, p):
    """Move a track by replacing the playlist's track list (web player
    only), then read the playlist back to check Apple applied exactly that
    order; if the track count changed, the original list is put back."""
    pl, track, delta = p["pl"], p["id"], int(p.get("delta", "0"))
    tracks = api.get_all("/v1/me/library/playlists/%s/tracks" % pl, {"limit": 100}, user=True, pages=50)
    ids = [t.get("id") for t in tracks]
    if track not in ids:
        return kodiutils.notify("Track not found in the playlist")
    pos = int(p["pos"]) if p.get("pos", "").isdigit() else -1
    i = pos if 0 <= pos < len(ids) and ids[pos] == track else ids.index(track)
    order = list(tracks)
    if p.get("at", "").isdigit():
        # Dropped above or below another track (pick up and drop).
        xbmcgui.Window(10000).clearProperty(PICKUP)
        at = int(p["at"])
        if not 0 <= at < len(ids) or at == i:
            return xbmc.executebuiltin("Container.Refresh")
        moved = order.pop(i)
        if at > i:
            at -= 1               # the target moved up one when this left
        order.insert(at + (1 if p.get("side") == "below" else 0), moved)
        if [t.get("id") for t in order] == ids:
            return xbmc.executebuiltin("Container.Refresh")
    else:
        j = i + delta
        if j < 0 or j >= len(ids):
            return
        order[i], order[j] = order[j], order[i]
    body = [{"id": t["id"], "type": t["type"]} for t in order]
    api.playlist_replace(pl, body)
    after = [t.get("id") for t in api.get_all("/v1/me/library/playlists/%s/tracks" % pl,
                                              {"limit": 100}, user=True, pages=50)]
    want = [t["id"] for t in order]
    if after == want:
        kodiutils.log("Playlist reorder applied (%d tracks)" % len(after))
        xbmc.executebuiltin("Container.Refresh")
        return
    kodiutils.log_error("Playlist reorder: expected %d tracks in the new order, got %d (%s)"
                        % (len(want), len(after), "same set" if sorted(after) == sorted(want) else "different set"))
    if len(after) != len(ids):
        api.playlist_replace(pl, [{"id": t["id"], "type": t["type"]} for t in tracks])
        kodiutils.notify("Reorder did not work as expected; the original order was restored")
    else:
        kodiutils.notify("Apple did not apply the new order")
    xbmc.executebuiltin("Container.Refresh")


def lib_add(api, p):
    api.library_add(p["kind"], p["id"])
    kodiutils.notify("Added to your library: %s" % p.get("name", ""))


def playlist_remove(api, p):
    if not xbmcgui.Dialog().yesno("Apple Music", "Remove \"%s\" from this playlist?" % p.get("name", "")):
        return
    pl = p["pl"]
    tracks = api.get_all("/v1/me/library/playlists/%s/tracks" % pl, {"limit": 100}, user=True, pages=50)
    ids = [t.get("id") for t in tracks]
    pos = int(p["pos"]) if p.get("pos", "").isdigit() else -1
    if ids.count(p["id"]) > 1 and 0 <= pos < len(ids) and ids[pos] == p["id"]:
        # Added more than once: the web player's DELETE (mode=all) takes every
        # copy, so put back the list without just this one, and check it.
        keep = [{"id": t["id"], "type": t["type"]} for k, t in enumerate(tracks) if k != pos]
        api.playlist_replace(pl, keep)
        after = [t.get("id") for t in api.get_all("/v1/me/library/playlists/%s/tracks" % pl,
                                                  {"limit": 100}, user=True, pages=50)]
        if after != [t["id"] for t in keep]:
            kodiutils.log_error("Remove one copy: expected %d tracks, got %d" % (len(keep), len(after)))
            if len(after) != len(keep):
                api.playlist_replace(pl, [{"id": t["id"], "type": t["type"]} for t in tracks])
                return kodiutils.notify("Could not remove just one copy; the playlist was put back")
    else:
        api.playlist_remove(pl, p["id"], p.get("kind") or "library-songs")
    kodiutils.notify("Removed from the playlist: %s" % p.get("name", ""))
    xbmc.executebuiltin("Container.Refresh")


PICKUP = "applemusic.pickup"


def picked_up():
    """The playlist track picked up to move: {pl, id, pos, name}, or None."""
    try:
        return json.loads(xbmcgui.Window(10000).getProperty(PICKUP) or "null")
    except ValueError:
        return None


def pick_up(p):
    home = xbmcgui.Window(10000)
    if p.get("cancel"):
        home.clearProperty(PICKUP)
        kodiutils.notify("Move cancelled")
    else:
        home.setProperty(PICKUP, json.dumps({"pl": p["pl"], "id": p["id"], "name": p.get("name", ""),
                                             "pos": int(p["pos"]) if str(p.get("pos", "")).isdigit() else ""}))
        kodiutils.notify("Picked up: %s. Open the menu on another song to drop it." % p.get("name", ""))
    xbmc.executebuiltin("Container.Refresh")


REMOVED = "applemusic.removed"


def removed_ids():
    """Library items removed in the last 10 minutes: Apple's library lists
    can still return them for a while (a deleted playlist was listed, and
    opened to an HTTP 404, 6 s after its DELETE)."""
    import time
    try:
        held = json.loads(xbmcgui.Window(10000).getProperty(REMOVED) or "{}")
    except ValueError:
        held = {}
    return {k for k, t in held.items() if time.time() - t < 600}


def remember_removed(item_id):
    import time
    try:
        held = json.loads(xbmcgui.Window(10000).getProperty(REMOVED) or "{}")
    except ValueError:
        held = {}
    held = {k: t for k, t in held.items() if time.time() - t < 600}
    held[item_id] = time.time()
    xbmcgui.Window(10000).setProperty(REMOVED, json.dumps(held))


def lib_remove(api, p):
    what = "playlist" if p["kind"] == "playlists" else "item"
    if not xbmcgui.Dialog().yesno("Apple Music", "Remove %s \"%s\" from your library?" % (what, p.get("name", ""))):
        return
    api.library_remove(p["kind"], p["id"])
    remember_removed(p["id"])
    kodiutils.notify("Removed from your library: %s" % p.get("name", ""))
    xbmc.executebuiltin("Container.Refresh")


def playlist_add(api, p):
    playlists = [x for x in api.editable_playlists() if x.get("id") != p.get("skip")]
    labels = ["New playlist..."] + [(x.get("attributes") or {}).get("name") or x["id"] for x in playlists]
    choice = xbmcgui.Dialog().select("Add \"%s\" to playlist" % p.get("name", ""), labels)
    if choice < 0:
        return
    track = [{"id": p["id"], "type": p["type"]}]
    if choice == 0:
        name = kodiutils.input_text("New playlist name")
        if not name:
            return
        api.playlist_create(name, track)
        kodiutils.notify("Created playlist %s" % name)
    else:
        api.playlist_add(playlists[choice - 1]["id"], track)
        kodiutils.notify("Added to %s" % labels[choice])


def play_video(api, p):
    """A music video: gamdl's flow -- webPlayback with the catalogue id
    (library videos are played by their catalogue id), songList[0]
    ["hls-playlist-url"], licensed like a song. Falls back to the free
    preview (previews[0].hlsUrl)."""
    catalog_id = p.get("cid", "")
    li = None
    if media_user_token() and catalog_id:
        try:
            data = api.web_playback(catalog_id, False)
            item = data["songList"][0]
            master = item.get("hls-playlist-url")
            kodiutils.log("webPlayback OK (music video): keys %s" % sorted(item))
            if not master:
                raise AppleMusicError("no hls-playlist-url")
            li = isa_item(proxy.mv_master_url(master, catalog_id), proxy.license_url(catalog_id, False))
        except Exception as exc:
            kodiutils.log_error("Full music video failed: %s" % exc)
            kodiutils.notify("Full video failed (%s) - playing the preview" % exc)
    if li is None:
        if not p.get("preview"):
            kodiutils.notify("No preview for this video")
            return xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        li = xbmcgui.ListItem(path=p["preview"])
        li.setMimeType("application/vnd.apple.mpegurl")
        li.setContentLookup(False)
        kodiutils.log("Playing the music video preview")
    li.getVideoInfoTag().setMediaType("musicvideo")
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def preview_item(api, catalog_id, preview):
    if not preview and catalog_id:
        a = api.song(catalog_id).get("attributes") or {}
        preview = ((a.get("previews") or [{}])[0] or {}).get("url", "")
    if not preview:
        return None
    return xbmcgui.ListItem(path=preview)


def resolve_song(api, item_id, catalog_id, lib, preview, fallback=True):
    """The ListItem to play a song: the full track, else the preview
    (fallback=False: the full track only)."""
    if media_user_token() and kodiutils.get_setting_bool("full_tracks", True):
        try:
            return full_track(api, item_id, catalog_id, lib)
        except Exception as exc:
            kodiutils.log_error("Full track failed: %s" % exc)
            if not fallback:
                return None
            if not kodiutils.get_setting_bool("preview_fallback", True):
                kodiutils.notify("Full track failed: %s" % exc)
                return None
            kodiutils.notify("Full track failed (%s) - playing the preview" % exc)
    li = preview_item(api, catalog_id, preview)
    if li is not None:
        kodiutils.log("Playing the 30-second preview")
    return li


def attach_song_info(api, li, item_id, catalog_id):
    """The song's title, artist, album and cover on the item handed to Kodi.
    Kodi replaces the playing item's details with this item's music tag, so
    without them the player (and the Lyrics button, and anything reading
    MusicPlayer.Artist) had only the lyrics and the label."""
    try:
        if catalog_id:
            res = api.song(catalog_id)
        elif item_id:
            res = api.get("/v1/me/library/songs/%s" % item_id, user=True)["data"][0]
        else:
            return
    except Exception as exc:
        kodiutils.log("Song details for the player failed: %s" % exc)
        return
    a = res.get("attributes") or {}
    tag = li.getMusicInfoTag()
    tag.setMediaType("song")
    tag.setTitle(a.get("name") or "")
    tag.setArtist(a.get("artistName") or "")
    tag.setAlbum(a.get("albumName") or "")
    if a.get("albumArtistName"):
        tag.setAlbumArtist(a["albumArtistName"])
    if a.get("trackNumber"):
        tag.setTrack(int(a["trackNumber"]))
    if a.get("discNumber"):
        tag.setDisc(int(a["discNumber"]))
    if a.get("durationInMillis"):
        tag.setDuration(int(a["durationInMillis"] / 1000))
    if a.get("genreNames"):
        tag.setGenres([g for g in a["genreNames"] if g != "Music"] or a["genreNames"])
    if (a.get("releaseDate") or "")[:4].isdigit():
        tag.setYear(int(a["releaseDate"][:4]))
    li.setLabel(a.get("name") or li.getLabel())
    thumb = art(a)
    arts = {"thumb": thumb, "icon": thumb} if thumb else {}
    # The player's background: the artist's picture, not the album cover
    # again (song lists set the cover as fanart).
    fanart = artist_background(api, res)
    if fanart:
        arts["fanart"] = fanart
    if arts:
        li.setArt(arts)


def _sized(entry, width=1920):
    """An Apple artwork entry ({url, width, height}) as an image address at
    the given width, keeping its shape."""
    tmpl = (entry or {}).get("url") or ""
    if not tmpl:
        return ""
    w, h = entry.get("width") or width, entry.get("height") or width
    height = int(round(width * float(h) / float(w))) if w else width
    return tmpl.replace("{w}", str(width)).replace("{h}", str(height)).replace("{c}", "bb").replace("{f}", "jpg")


def artist_background(api, song):
    """The song's artist's wide picture, as Apple's web player shows behind
    an artist (its wideArtwork: editorialArtwork.centeredFullscreenBackground,
    asked for with extend=editorialArtwork), else the artist's banner
    (bannerUber), else the artist's photo. "" if Apple has none."""
    try:
        if song.get("type") == "library-songs":
            return ""
        artist_id = None
        rel = (((song.get("relationships") or {}).get("artists") or {}).get("data") or [])
        if rel:
            artist_id = rel[0].get("id")
        else:
            d = api.get(api.cat("/songs/%s/artists" % song.get("id")))
            artist_id = ((d.get("data") or [{}])[0]).get("id")
        if not artist_id:
            return ""
        a = (api.get(api.cat("/artists/%s" % artist_id), {"extend": "editorialArtwork"})["data"][0]
             .get("attributes") or {})
        ed = a.get("editorialArtwork") or {}
        for key in ("centeredFullscreenBackground", "bannerUber"):
            if ed.get(key, {}).get("url"):
                return _sized(ed[key])
        return art(a, 1080)
    except Exception as exc:
        kodiutils.log("Artist background failed: %s" % exc)
        return ""


def attach_lyrics(api, li, catalog_id):
    """Put the song's lyrics on its info tag (MusicPlayer.Lyrics): LRC when
    Apple's TTML is line-synced, else plain text."""
    if not (catalog_id and media_user_token() and kodiutils.get_setting_bool("lyrics", True)):
        return
    try:
        ttml = api.lyrics_ttml(catalog_id)
        if not ttml:
            kodiutils.log("No lyrics for %s" % catalog_id)
            return
        text, _, synced = lyrics.convert(ttml)
        if text:
            li.getMusicInfoTag().setLyrics(text)
            kodiutils.log("Lyrics attached (%s, %d lines)" % ("synced" if synced else "plain", text.count("\n") + 1))
    except Exception as exc:
        kodiutils.log_error("Lyrics failed: %s" % exc)


def _playing_song():
    """(catalog id, title, artist, art) of the Apple Music song playing."""
    from urllib.parse import parse_qs, urlparse
    player = xbmc.Player()
    try:
        q = parse_qs(urlparse(player.getPlayingFile()).query)
        tag = player.getMusicInfoTag()
        return ((q.get("adam") or [""])[0], tag.getTitle(), tag.getArtist(),
                xbmc.getInfoLabel("Player.Art(thumb)"))
    except Exception:
        return "", "", "", ""


def _lyric_lines(api, catalog_id):
    ttml = api.lyrics_ttml(catalog_id, syllable=True)
    kodiutils.log("Word-timed lyrics: %s" % bool(ttml))
    ttml = ttml or api.lyrics_ttml(catalog_id)
    return lyrics.parse(ttml) if ttml else []


def _live_song():
    """The song on air when live radio plays through the proxy (its ID3
    tags: title, artist, album, artwork), else None."""
    try:
        playing = xbmc.Player().getPlayingFile()
        noted = xbmcgui.Window(10000).getProperty("applemusic.broadcast")
        if playing and noted and playing.split("?")[0].split("|")[0] == noted.split("?")[0]:
            # A broadcast station played by Kodi's own player: the song on air
            # is what the stream sends, shown as the player's title / artist
            # (no Apple song id, so lyrics are found by search).
            title, artist = xbmc.getInfoLabel("MusicPlayer.Title"), xbmc.getInfoLabel("MusicPlayer.Artist")
            if 'text="' not in title:
                # The service has shown the song in the player in place of the
                # raw fields, and noted it (with any Apple id) here.
                meta = json.loads(xbmcgui.Window(10000).getProperty("applemusic.live") or "{}")
                if meta.get("title") == title:
                    return meta
            ids, art = {}, ""
            if 'text="' in title:
                # iHeart's stream title is a set of fields: text="<title>"
                # song_spot="M" (music; "T" is a station ID) ...
                # itunesTrackId="<Apple song id, or 0>" ...
                fields = dict(re.findall(r'(\w+)="([^"]*)"', title))
                title = fields.get("text", "")
                if fields.get("itunesTrackId", "0") not in ("", "0"):
                    ids = {"stream": fields["itunesTrackId"]}
                if fields.get("song_spot", "M") != "M" and not ids:
                    artist = ""      # not a song: no search
                art = fields.get("amgArtworkURL", "").replace("fit(200,200)", "fit(600,600)")
            if not title:
                return None
            return {"title": title, "artist": artist, "album": xbmc.getInfoLabel("MusicPlayer.Album"),
                    "art": art, "adamids": ids}
        if not playing.startswith(proxy.base() + "/live/"):
            return None
        meta = json.loads(xbmcgui.Window(10000).getProperty("applemusic.live") or "{}")
        return meta if meta.get("title") else None
    except Exception:
        return None


def _match_song(api, title, artist):
    """The catalogue song for a title and artist (live radio sends no song
    id): the first search result whose name and artist match, else None."""
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    base = lambda t: norm(re.sub(r"\s*[\(\[].*?[\)\]]", "", t or ""))
    songs, _ = api.search_type("%s %s" % (artist, title), "songs")
    for strict in (True, False):
        for res in songs:
            a = res.get("attributes") or {}
            same_title = norm(a.get("name")) == norm(title) if strict else base(a.get("name")) == base(title)
            first = norm(artist).split(" ")[0]
            if same_title and first and first in norm(a.get("artistName")):
                return res.get("id")
    return None


def _live_adam_id(api, ids):
    """The song on air's catalogue id from the station's own tag (ID3 PRIV
    com.apple.radio.adamid: one id per storefront, as the web player reads
    it): this storefront's, whether keyed by code ("us") or number, else
    the first."""
    if not ids:
        return None
    try:
        sf = api.storefront()
    except Exception:
        sf = ""
    return (ids.get(sf) or ids.get(sf.upper()) or ids.get(STOREFRONT_NUMBERS.get(sf, ""))
            or next(iter(ids.values())))


# Apple's numeric storefront ids for common storefronts, in case the
# station's tag keys its ids by number rather than by country code.
STOREFRONT_NUMBERS = {"us": "143441", "gb": "143444", "ca": "143455", "au": "143460", "de": "143443",
                      "fr": "143442", "jp": "143462", "nl": "143452", "ie": "143449", "nz": "143461",
                      "es": "143454", "it": "143450", "mx": "143468", "br": "143503", "se": "143456"}


def _live_lyrics(api):
    """(lines, title, subtitle, art) for the song on air: found by title
    and artist, shown unsynced (live radio gives no position in the song)."""
    meta = _live_song() or {}
    title, artist = meta.get("title", ""), meta.get("artist", "")
    art = (meta.get("art") or "").replace("{w}", "600").replace("{h}", "600").replace("{f}", "jpg")
    subtitle = " · ".join(x for x in (artist, meta.get("album")) if x)
    lines = []
    if title:
        try:
            cid = _live_adam_id(api, meta.get("adamids") or {})
            how = "station's song id"
            if not cid:
                # No song id: a station clip or DJ segment, or a station that
                # doesn't send ids. Search only with an artist to match.
                cid, how = (_match_song(api, title, artist) if artist else None), "search"
            kodiutils.log("Live lyrics: %s - %s -> %s (%s)" % (artist, title, cid or "no catalogue match", how))
            ttml = api.lyrics_ttml(cid) if cid else None
            if not ttml and how != "search" and artist:
                cid = _match_song(api, title, artist)
                kodiutils.log("Live lyrics: no lyrics for the station's id; search found %s" % cid)
                ttml = api.lyrics_ttml(cid) if cid else None
            lines = [dict(l, start=None, end=None, words=[]) for l in lyrics.parse(ttml)] if ttml else []
        except Exception as exc:
            kodiutils.log_error("Live lyrics failed: %s" % exc)
    return lines, title or "Live radio", subtitle, art


def show_live_lyrics(api):
    """Lyrics for live radio: the song on air's lyrics as a sheet that
    switches when the next song starts (Lyrics View's watch=)."""
    def on_air():
        meta = _live_song() or {}
        return (meta.get("title"), meta.get("artist"))
    lines, title, subtitle, art = _live_lyrics(api)
    lyrics.show(lines, loader=lambda: _live_lyrics(api), title=title, subtitle=subtitle, art=art, watch=on_air)


def show_lyrics(api, catalog_id, name=""):
    """The lyrics window over Kodi's player for the song that is playing
    (Apple's word-timed file when it has one); the text view for a song
    that is not playing."""
    playing_id, title, artist, thumb = _playing_song()
    if not catalog_id and _live_song():
        return show_live_lyrics(api)
    catalog_id = catalog_id or playing_id
    if not catalog_id or catalog_id.startswith("i."):
        return kodiutils.notify("No Apple Music song is playing")
    if catalog_id != playing_id:
        # A song that isn't playing: Lyrics View's static sheet (it can't
        # follow a song that isn't playing), with the song in its header.
        ttml = api.lyrics_ttml(catalog_id)
        if not ttml:
            return kodiutils.notify("No lyrics for this song")
        artist, thumb = "", ""
        try:
            a = api.song(catalog_id).get("attributes") or {}
            name = name or a.get("name") or ""
            artist = " · ".join(x for x in (a.get("artistName"), a.get("albumName")) if x)
            thumb = art(a)
        except Exception as exc:
            kodiutils.log("Song details for the lyrics header failed: %s" % exc)
        return lyrics.show(lyrics.parse(ttml), title=name or "Lyrics", subtitle=artist, art=thumb, follow=False)

    def loader():
        # The view wants just the lines (returning a tuple here made it show
        # "No lyrics" after every song change).
        cid = _playing_song()[0]
        return _lyric_lines(api, cid) if cid and not cid.startswith("i.") else []

    lyrics.show(_lyric_lines(api, catalog_id), loader)


def forced_music_player():
    """True when Kodi is about to give this item to its music player.

    Pressing Next makes Kodi's playlist player name the player that is
    running (CPlayListPlayer::PlayNext passes appPlayer->GetName() to
    PlayFile), so after a local or Plex song the music player (PAPlayer) is
    forced, overriding inputstream-player. PAPlayer never opens an
    inputstream's stream (VideoPlayerCodec::Init), so it can't play Apple's
    streams. Seen here as: something is playing audio that isn't one of
    this addon's streams or its silent clip."""
    player = xbmc.Player()
    try:
        if not player.isPlayingAudio():
            return False
        playing = player.getPlayingFile()
    except Exception:
        return False
    # The silent clip counts: if Kodi moves on from it in the music player
    # (it ended before the jump), the next Apple song is forced there too.
    return not playing.startswith(proxy.base())


def own_playlist_position():
    """This item's position in the music playlist: the current entry when
    Kodi has already moved to it (Next), else the first match after it (the
    next song being prepared). None if it isn't in the playlist."""
    me = BASE + (sys.argv[2] if len(sys.argv) > 2 else "")
    playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
    cur = playlist.getposition()
    found = [i for i in range(playlist.size()) if playlist[i].getPath() == me]
    if cur in found:
        return cur
    later = [i for i in found if i > cur]
    return later[0] if later else None


def defer_from_music_player(p):
    """If Kodi is forcing its music player onto this item, hand it a short
    silent clip instead and leave the service a note to jump to this
    playlist position (JSON-RPC Player.GoTo, which plays the entry without
    naming a player, so Kodi picks the video player). True if deferred."""
    home = xbmcgui.Window(10000)
    note = home.getProperty("applemusic.goto")
    if note.startswith("jumped:"):
        # The service's jump (Player.GoTo) is resolving this item: play the
        # song normally, whatever the music player is doing right now.
        home.clearProperty("applemusic.goto")
        if note.split(":")[1] == str(own_playlist_position()):
            return False
    if not forced_music_player():
        return False
    pos = own_playlist_position()
    if pos is None:
        kodiutils.log("Music player is playing, but this item isn't in the music playlist; resolving normally")
        return False
    # The jump waits for the clip to start (the service does it): jumping
    # straight away raced with Kodi finishing the Next press -- in a test
    # Kodi started the clip after the jump and the jump was lost.
    # With the time: a note older than a minute is left over from a stop and
    # ignored by the service (see handover()).
    home.setProperty("applemusic.goto", "%d:%d" % (pos, int(time.time())))
    li = xbmcgui.ListItem(p.get("name") or "Apple Music", path=SILENCE)
    li.getMusicInfoTag().setTitle(p.get("name") or "")
    kodiutils.log("Build %s: Kodi's music player was forced onto playlist item %d; "
                  "playing a silent clip and handing over to the video player" % (BUILD, pos))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    return True


def play(api, p):
    uploaded = p.get("lib") == "1" and not p.get("cid")   # your own file: plain audio, no hand-over needed
    if not uploaded and defer_from_music_player(p):
        return
    # selftest: Test connection's few-second play of the full track. No
    # preview in its place (that would hide a failed licence), no lyrics and
    # no Autoplay queued; the service counts no play while it runs.
    selftest = p.get("selftest") == "1"
    li = resolve_song(api, p.get("id", ""), p.get("cid", ""), p.get("lib") == "1", p.get("preview"),
                      fallback=not selftest)
    if li is None:
        kodiutils.notify("Could not play this song")
        return xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
    attach_song_info(api, li, p.get("id", ""), p.get("cid", ""))
    if selftest:
        return xbmcplugin.setResolvedUrl(HANDLE, True, li)
    attach_lyrics(api, li, p.get("cid", ""))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    queue_autoplay(api, p.get("cid", ""))


def play_station(api, p):
    """A song station: play its first next-track now and queue the rest,
    then a "more" entry that fetches the next batch when the queue reaches it."""
    if defer_from_music_player(p):
        return
    station, name = p.get("id", ""), p.get("name", "")
    songs = api.next_tracks(station, 10)
    kodiutils.log("Station %s: %d next track(s)" % (station, len(songs)))
    if not songs:
        kodiutils.notify("This station returned no songs")
        return xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
    first_url, first_li = song_entry(songs[0])
    fp = dict(parse_qsl(first_url.split("?", 1)[1]))
    li = resolve_song(api, fp.get("id", ""), fp.get("cid", ""), fp.get("lib") == "1", fp.get("preview"))
    if li is None:
        return xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
    playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
    pos = playlist.getposition()
    queue = [song_entry(s) for s in songs[1:]]
    more = xbmcgui.ListItem("%s (more)" % (name or "Station"))
    more.setProperty("IsPlayable", "true")
    more.getMusicInfoTag().setTitle("%s (more)" % (name or "Station"))
    queue.append((url(action="station", id=station, name=name), more))
    for i, (u, item) in enumerate(queue):
        if pos >= 0:
            playlist.add(u, item, pos + 1 + i)
        else:
            playlist.add(u, item)
    # Show the song, not the station, while it plays.
    tag = li.getMusicInfoTag()
    a = songs[0].get("attributes") or {}
    tag.setTitle(a.get("name") or "")
    tag.setArtist(a.get("artistName") or "")
    tag.setAlbum(a.get("albumName") or "")
    li.setArt({"thumb": art(a), "icon": art(a)})
    attach_lyrics(api, li, fp.get("cid", ""))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def play_live(api, p):
    if defer_from_music_player(p):
        return
    pp = json.loads(p.get("pp") or "{}")
    master, key_server = api.live_asset(pp)
    kodiutils.log("Live station %s: drm=%s" % (pp.get("id"), pp.get("hasDrm")))
    # The last station's song must not show (or find lyrics) for this one.
    xbmcgui.Window(10000).clearProperty("applemusic.live")
    if pp.get("hasDrm"):
        xbmcgui.Window(10000).clearProperty("applemusic.broadcast")
        li = isa_item(proxy.live_master_url(master), proxy.live_license_url(key_server))
    else:
        # Broadcast stations (e.g. iHeart's, streamingKind 2) come without DRM
        # as a plain internet-radio stream: the web player plays them
        # progressively (resolveBroadcastRadioAsset: delivery "progressive",
        # hls false). InputStream Adaptive couldn't open one ("Download
        # failed"), so Kodi's own player gets the address.
        kodiutils.log("Live station %s: plain stream for Kodi's player" % pp.get("id"))
        # Its song on air comes in the stream (Kodi shows it as the player's
        # title and artist); noted so live lyrics and the Lyrics button know
        # this stream is one of this addon's stations.
        xbmcgui.Window(10000).setProperty("applemusic.broadcast", master)
        xbmcgui.Window(10000).clearProperty("applemusic.live")
        li = xbmcgui.ListItem(path=master)
    li.getMusicInfoTag().setTitle(p.get("name") or "")
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    # Kodi queues the whole folder when one entry is played, so picking one
    # live station queued every one, and a failing station fell through to
    # the next. A live station plays on its own: drop the other stations.
    try:
        playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
        others = [playlist[i].getPath() for i in range(playlist.size())]
        mine = sys.argv[0] + sys.argv[2]
        dropped = 0
        for path in others:
            if "action=live" in path and path != mine:
                playlist.remove(path)
                dropped += 1
        if dropped:
            kodiutils.log("Removed %d other live station(s) from the queue" % dropped)
    except Exception as exc:
        kodiutils.log_error("Could not tidy the queue: %s" % exc)


# -- IPTV Manager --------------------------------------------------------------
# IPTV Manager (service.iptv.manager) runs the iptv.channels_uri and
# iptv.epg_uri settings' URIs with &port=N added, waits up to 10 s for a
# connection to that port on localhost, then reads JSON until it closes;
# PVR IPTV Simple Client then shows the channels with radio=true in Kodi's
# Radio section, with their schedules in the guide.

def _iptv_send(port, build):
    """Connect to IPTV Manager first (it gives up after 10 s without a
    connection), then build the data and send it."""
    import socket
    sock = socket.create_connection(("127.0.0.1", int(port)), timeout=10)
    try:
        data = build()
        sock.sendall(json.dumps(data).encode("utf-8"))
    finally:
        sock.close()


def apple_stations(api):
    """Apple's own live stations on the Radio page (stationProviderName
    "Apple Music"): the channels for Kodi's Radio section. The broadcasters'
    stations stay in the addon's Radio > Broadcast Radio folder."""
    return [r for r in api.radio_page_live()
            if ((r.get("attributes") or {}).get("stationProviderName") or "Apple Music") == "Apple Music"]


def iptv_channels(api, port):
    def build():
        streams = []
        for res in apple_stations(api):
            a = res.get("attributes") or {}
            pp = a.get("playParams") or {}
            name = a.get("name") or "?"
            sid = pp.get("id") or res.get("id", "")
            own = (a.get("stationProviderName") or "Apple Music") == "Apple Music"
            streams.append({"id": "applemusic." + sid, "name": name, "logo": art(a, 512), "radio": True,
                            "group": "Apple Music Radio" if own else "Broadcast Radio",
                            "stream": url(action="live", pp=json.dumps(pp), name=name)})
        kodiutils.log("IPTV Manager: %d live station(s), %d broadcast" % (
            len(streams), sum(1 for x in streams if x["group"] == "Broadcast Radio")))
        return {"version": 1, "streams": streams}
    _iptv_send(port, build)


def _iso(t):
    """Apple's times ("2026-12-04T12:00:00Z", maybe with milliseconds) as
    ISO 8601 with an offset, which IPTV Manager's date parser reads."""
    return (t or "").replace("Z", "+00:00")


def iptv_epg(api, port):
    def build():
        epg = {}
        for res in apple_stations(api):
            a = res.get("attributes") or {}
            sid = (a.get("playParams") or {}).get("id") or res.get("id", "")
            try:
                # The Radio page carries each station's schedule; ask for it
                # only when it doesn't.
                inline = [e.get("attributes") for e in
                          ((res.get("relationships") or {}).get("events") or {}).get("data", [])
                          if e.get("attributes")]
                events = sorted((e for e in (inline or api.station_schedule(sid)) if e.get("startTime")),
                                key=lambda e: e["startTime"])
            except Exception as exc:
                kodiutils.log_error("IPTV Manager: no schedule for %s: %s" % (sid, exc))
                continue
            if events and not epg:
                kodiutils.log("IPTV Manager: schedule fields: %s" % sorted(events[0]))
            shows = []
            for i, e in enumerate(events):
                stop = e.get("endTime") or (events[i + 1]["startTime"] if i + 1 < len(events) else None)
                if not stop:
                    continue
                desc = e.get("description") or {}
                shows.append({"start": _iso(e["startTime"]), "stop": _iso(stop),
                              "title": e.get("title") or desc.get("short") or a.get("name") or "",
                              "description": desc.get("standard") or desc.get("short") or "",
                              "image": art(e, 512) or None})
            if shows:
                epg["applemusic." + sid] = shows
        kodiutils.log("IPTV Manager: guide for %d station(s), %d show(s)" % (
            len(epg), sum(len(v) for v in epg.values())))
        return {"version": 1, "epg": epg}
    _iptv_send(port, build)


def test_connection():
    """Settings > Test connection: checks that Apple Music answers here and
    shows a report without private data (lib/selftest.py)."""
    name = kodiutils.localize(30028)
    # The play at the end takes the account's stream: asked first
    with_playback = bool(xbmcgui.Dialog().yesno(name, kodiutils.localize(30030)))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 9), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, with_playback)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    kodiutils.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def router(paramstring):
    p = dict(parse_qsl(paramstring))
    action = p.get("action")
    api = Api()
    try:
        if (HANDLE >= 0 and action not in SCAN_SAFE
                and xbmc.getCondVisibility("Library.IsScanningMusic")):
            kodiutils.log("%s read during a music scan: nothing to import or open"
                          % (action or sys.argv[0]))
            li = xbmcgui.ListItem("Kodi is updating its music library - come back in a moment")
            li.setProperty("IsPlayable", "false")
            xbmcplugin.addDirectoryItem(HANDLE, url(action="noop"), li, False)
            end()
        elif not action:
            root()
        elif action == "search":
            search(api, p.get("term"))
        elif action == "searchmore":
            search_more(api, p["term"], p["kind"], int(p.get("offset", "25")))
        elif action == "social":
            social(api, p.get("section"))
        elif action == "profile":
            social(api, p.get("section"), p["id"])
        elif action == "findprofile":
            find_profile(api)
        elif action == "follow":
            api.follow(p["id"], p.get("on") == "1")
            kodiutils.notify("Followed" if p.get("on") == "1" else "Unfollowed")
        elif action == "answer":
            api.answer_request(p["id"], p.get("accept") == "1")
            kodiutils.notify("Request accepted" if p.get("accept") == "1" else "Request declined")
            xbmc.executebuiltin("Container.Refresh")
        elif action == "share":
            share_playlist(api, p)
        elif action == "credits":
            show_credits(api, p)
        elif action == "schedule":
            show_schedule(api, p)
        elif action == "iptv_channels":
            iptv_channels(api, p["port"])
        elif action == "iptv_epg":
            iptv_epg(api, p["port"])
        elif action == "songartist":
            go_to_artist(api, p)
        elif action == "lyrics":
            show_lyrics(api, p.get("cid", ""), p.get("name", ""))
        elif action == "test_connection":
            test_connection()
        elif action == "signin":
            sign_in(api)
        elif action == "signout":
            sign_out()
        elif action == "charts":
            charts(api, p.get("kind"))
        elif action == "library":
            library(api, p.get("kind"))
        elif action == "libartist":
            add_any(api.library_artist_albums(p["id"]))
            end("albums")
        elif action == "album":
            add_any(api.album_tracks(p["id"], p.get("lib") == "1"))
            if p.get("lib") != "1":
                folder("Music Videos from this album", action="albumview", id=p["id"], view="related-videos")
                folder("Appears On", action="albumview", id=p["id"], view="appears-on")
                folder("Other Versions", action="albumview", id=p["id"], view="other-versions")
            end("songs")
        elif action == "albumview":
            add_any(api.album_view(p["id"], p["view"]))
            end("albums")
        elif action == "curator":
            add_any(api.curator_playlists(p["kind"], p["id"]))
            end("albums")
        elif action == "plfolder":
            add_any(api.folder_children(p["id"]))
            end("albums")
        elif action == "listennow":
            listen_now(api, p.get("id"))
        elif action == "browse":
            browse(api, p.get("id"))
        elif action == "replay":
            replay(api, p.get("view"))
        elif action == "libsearch":
            library_search(api)
        elif action == "suggest":
            suggest(api, p["term"])
        elif action == "rate":
            rate(api, p)
        elif action == "fav":
            favourite(api, p)
        elif action == "pins":
            pins(api)
        elif action == "pin":
            pin(api, p)
        elif action == "pinmove":
            pin_move(api, p)
        elif action == "plsuggest":
            playlist_suggestions(api, p["id"])
        elif action == "pladdto":
            playlist_add_to(api, p)
        elif action == "suggestedfriends":
            suggested_friends(api)
        elif action == "socialextra":
            social_extra(api, p.get("section"))
        elif action == "block":
            api.block(p["id"], p.get("on") == "1")
            kodiutils.notify("Blocked" if p.get("on") == "1" else "Unblocked")
            xbmc.executebuiltin("Container.Refresh")
        elif action == "cancelreq":
            api.cancel_request(p["id"])
            kodiutils.notify("Follow request cancelled")
            xbmc.executebuiltin("Container.Refresh")
        elif action == "dismissfriend":
            api.dismiss_suggested_friend(p["id"])
            kodiutils.notify("Suggestion hidden")
            xbmc.executebuiltin("Container.Refresh")
        elif action == "pledit":
            playlist_edit(api, p)
        elif action == "noop":
            pass
        elif action == "plmove":
            playlist_move(api, p)
        elif action == "pickup":
            pick_up(p)
        elif action == "playlist":
            if p.get("lib") == "1":
                PLAYLIST_CTX["id"] = p["id"]
                folder("Suggested songs", action="plsuggest", id=p["id"])
            else:
                try:
                    cur = api.playlist_curator(p["id"])
                    if cur:
                        folder("More from %s" % ((cur.get("attributes") or {}).get("name") or "the curator"),
                               action="curator", kind=cur.get("type"), id=cur.get("id"))
                except Exception as exc:
                    kodiutils.log_error("Curator lookup failed: %s" % exc)
            if p.get("lib") == "1" and p["id"] in removed_ids():
                kodiutils.notify("This playlist was deleted")
                return xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
            try:
                tracks = api.playlist_tracks(p["id"], p.get("lib") == "1")
            except AppleMusicError as exc:
                # An empty library playlist has no tracks relationship: Apple
                # answers HTTP 404 "No related resources found for tracks".
                if p.get("lib") != "1" or "No related resources" not in str(exc):
                    raise
                kodiutils.notify("This playlist is empty")
                tracks = []
            add_any(tracks)
            end("songs")
        elif action == "artist":
            artist(api, p["id"], p.get("section"))
        elif action == "concerts":
            concerts(api, p.get("section"))
        elif action == "concert":
            concert_page(api, p["id"])
        elif action == "concertcity":
            concert_city(api)
        elif action == "video":
            play_video(api, p)
        elif action == "libadd":
            lib_add(api, p)
        elif action == "libremove":
            lib_remove(api, p)
        elif action == "plremove":
            playlist_remove(api, p)
        elif action == "pladd":
            playlist_add(api, p)
        elif action == "play":
            play(api, p)
        elif action == "station":
            play_station(api, p)
        elif action == "live":
            play_live(api, p)
        elif action == "recent":
            recent(api, p.get("kind"))
        elif action == "radio":
            radio(api, p.get("kind"), p.get("id"))
    except Exception as exc:
        kodiutils.log_error("%s failed: %r" % (action, exc))
        kodiutils.notify("Error: %s" % exc, icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("libadd", "libremove", "pladd", "plremove", "rate", "pledit", "plmove", "pickup", "signin", "signout", "lyrics",
                      "test_connection",
                      "follow", "answer", "share", "credits", "schedule", "songartist",
                      "fav", "pin", "pinmove", "pladdto", "block", "cancelreq", "dismissfriend"):
            pass
        elif action not in ("play", "station", "live", "video"):
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        else:
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())


def use_for_player_button():
    """Point the skin's Lyrics button (Estuary's MusicOSD runs
    RunScript($INFO[Skin.String(LyricScript_Path)])) at Lyrics View: it
    hands Apple Music songs back to this addon (the service sets the
    lyricsview.handler property while one plays) and shows other items'
    own lyrics, so the button works for everything."""
    xbmc.executebuiltin("Skin.SetString(LyricScript_Path,script.module.lyricsview)")
    kodiutils.notify("The player's Lyrics button now opens Lyrics View")


if __name__ == "__main__":
    if AS_SCRIPT:
        if len(sys.argv) > 1 and sys.argv[1] == "lyricsbutton":
            use_for_player_button()
        else:
            try:
                show_lyrics(Api(), "")
            except Exception as exc:
                kodiutils.log_error("Lyrics failed: %r" % exc)
    else:
        router(sys.argv[2][1:])
