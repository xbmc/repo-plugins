"""Spectrum TV for Kodi: live channels with their guide, On Demand and
search, signed in with a Spectrum username and password, automatically on
the account holder's Spectrum home internet, or from their own browser
sign-in."""

import json
import sys
import time
from urllib.parse import parse_qsl, quote, urlencode

import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils as ku
from lib.api import (ApiError, AuthError, NeedsHomeNetwork, NotEntitled, NotHere,
                     ORIGINALS, RECORDING, SpectrumTV, TIMEOUT, TooManyStreams)

BASE = sys.argv[0]
HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].lstrip("-").isdigit() else -1
SIGNIN = "signin.json"               # the tokens; readable by this user only
RECENTS = "recents.json"             # the last channels played, newest first (local)
RECENTS_MAX = 20
DVR = "dvr.json"                     # whether the plan has Cloud DVR, asked once a day
REGION = "region.json"               # the account's area, asked once a day
QUICK = 5                            # seconds for sign-in and Test connection: Kodi's exit waits for them
PLAYING = "spectrum.playing"         # home window property the service reads
L = ku.localize


def url_for(**params):
    return BASE + "?" + urlencode({k: v for k, v in params.items() if v not in (None, "")})


def recents_read():
    r = ku.read_json(RECENTS, [])
    return r if isinstance(r, list) else []


def recents_add(channel_id):
    """Remember a channel as just-played (newest first, no duplicates)."""
    ids = [i for i in recents_read() if i != channel_id]
    ids.insert(0, channel_id)
    ku.write_json(RECENTS, ids[:RECENTS_MAX])


def get_api(timeout=TIMEOUT):
    return SpectrumTV(ku.read_json(SIGNIN, {}) or {}, save=lambda s: ku.write_json(SIGNIN, s),
                      load=lambda: ku.read_json(SIGNIN, {}) or {}, log=ku.log,
                      stop=xbmc.Monitor().abortRequested, timeout=timeout,
                      load_region=lambda: ku.read_json(REGION, {}), save_region=lambda r: ku.write_json(REGION, r))


def end(content="videos", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def folder(label, target, icon="DefaultFolder.png", image="", is_folder=True):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": image or icon, "thumb": image or icon})
    xbmcplugin.addDirectoryItem(HANDLE, target, li, is_folder)


def clock(at):
    return time.strftime(xbmc.getRegion("time").replace(":%S", "") or "%H:%M", time.localtime(at))


# -- menus ----------------------------------------------------------------------

def root(api):
    if not api.signed_in:
        folder(L(30001), url_for(action="sign_in"), "DefaultUser.png", is_folder=False)
        end("files", cache=False)
        return
    folder(L(30060), url_for(action="live", only="favourites"), "DefaultFavourites.png")
    folder(L(30002), url_for(action="live"), "DefaultAddonPVRClient.png")
    folder(L(30094), url_for(action="live", only="recent"), "DefaultInProgressShows.png")
    folder(L(30061), url_for(action="live", only="trending"), "DefaultRecentlyAddedEpisodes.png")
    folder(L(30062), url_for(action="sports"), "DefaultAddonGame.png")
    folder(L(30003), url_for(action="on_demand"), "DefaultMovies.png")
    folder(L(30093), url_for(action="on_demand", uri="/nns/V1/networksgrid/frontdoor"), "DefaultAddonVideo.png")
    if ku.get_setting_bool("show_library"):
        folder(L(30095), url_for(action="on_demand", uri="/nns/V1/mylibrary/frontdoor"), "DefaultPlaylist.png")
    if dvr_ready(api):
        folder(L(30099), url_for(action="recordings"), "DefaultTVShows.png")
    folder(L(30063), url_for(action="continue_watching"), "DefaultInProgressShows.png")
    folder(L(30064), url_for(action="watchlist"), "DefaultPlaylist.png")
    folder(L(30004), url_for(action="search_prompt"), "DefaultAddonsSearch.png", is_folder=False)
    end("files", cache=False)


def dvr_ready(api):
    """Whether the plan has Cloud DVR. Most have not, so it is asked once a
    day, or after an hour when Spectrum did not say."""
    account, now = api.signin.get("device") or "", time.time()
    kept = ku.read_json(DVR, {}) or {}
    if kept.get("account") == account and now < kept.get("until", 0) <= now + 86400:
        return bool(kept.get("has"))
    has, good = False, 86400
    try:
        has = api.has_dvr()
    except AuthError:                        # the menu opens anyway; the pages say it
        return False
    except ApiError as exc:
        ku.log("Cloud DVR: %s" % exc)
        good = 3600
    ku.write_json(DVR, {"account": account, "has": has, "until": now + good})
    return has


def add_channel(c, now=None, later=None, favourite=False, locked=False):
    label = "%s  %s" % (c["number"], c["name"]) if c["number"] else c["name"]
    if now:
        label += "  [COLOR gray]%s[/COLOR]" % now["title"]
    if locked:
        label += "  (%s)" % L(30065)
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": c["logo"] or "DefaultAddonPVRClient.png", "thumb": c["logo"] or "DefaultAddonPVRClient.png",
               "landscape": (now or {}).get("image") or ""})
    tag = li.getVideoInfoTag()
    tag.setMediaType("video")
    tag.setTitle(label)
    lines = []
    if now:
        lines.append("[B]%s-%s  %s[/B]" % (clock(now["start"]), clock(now["start"] + now["duration"]), now["title"]))
        if now["episode_title"] and now["episode_title"] != now["title"]:
            lines.append(now["episode_title"])
        lines.append(now["desc"])
        tag.setGenres(now["genres"])
    if later:
        lines.append(L(30005) % (clock(later["start"]), later["title"]))
    tag.setPlot("\n".join(x for x in lines if x))
    li.setProperty("IsPlayable", "true")
    if c["tmsId"]:
        li.addContextMenuItems([
            (L(30006), "Container.Update(%s)" % url_for(action="schedule", tms=c["tmsId"], id=c["id"], name=c["name"])),
            (L(30067) if favourite else L(30066), "RunPlugin(%s)" % url_for(
                action="favourite", tms=c["tmsId"], number=c["number"], on=0 if favourite else 1, name=c["name"]))])
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_live", id=c["id"], name=c["name"], image=c["logo"]),
                                li, False)


def add_channels(api, chans, favourites=None):
    try:
        guide = api.now_next([c["tmsId"] for c in chans])
    except ApiError as exc:                    # channels still play without it
        ku.log_error("guide: %s" % exc)
        guide = {}
    if favourites is None:
        try:
            favourites = api.favourite_channels()
        except ApiError as exc:
            ku.log_error("favourites: %s" % exc)
            favourites = []
    for c in chans:
        now, later = guide.get(c["tmsId"], (None, None))
        add_channel(c, now, later, c["tmsId"] in favourites, needs_pin(api, c["blocked"], now))


def needs_pin(api, blocked, now):
    """Whether a channel needs the PIN: blocked itself, or by the rating of
    what is on (with nothing known on, only the channel counts)."""
    return api.locked(blocked) if blocked or not now else api.locked(False, now["rating"])


def live(api, only=""):
    chans = sorted(api.playable_channels(), key=lambda c: c["number"] or 99999)
    favourites = None
    if only == "favourites":
        favourites = api.favourite_channels()
        chans = [c for c in chans if c["tmsId"] in favourites]
    elif only == "trending":
        order = api.trending()
        chans = sorted((c for c in chans if c["tmsId"] in order), key=lambda c: order.index(c["tmsId"]))
    elif only == "recent":
        order = recents_read()
        byid = {c["id"]: c for c in chans}
        chans = [byid[i] for i in order if i in byid]
    if not chans:
        ku.notify(L(30046) if only == "recent" else L(30068) if only == "favourites"
                  else L(30020) if not only else L(30022))
    add_channels(api, chans, favourites)
    end(cache=False)


def favourite(api, tms, number, on, name):
    api.set_favourite(tms, int(number or 0), on)
    ku.notify((L(30069) if on else L(30070)) % name)
    xbmc.executebuiltin("Container.Refresh")


def sports(api):
    """Games on now and in the next day, on the account's channels."""
    mine = {c["tmsId"]: c for c in api.playable_channels()}
    games = [(g, next((mine[t] for t in g["channels"] if t in mine), None)) for g in api.sports()]
    games = [(g, c) for g, c in games if c]
    if not games:
        ku.notify(L(30092))
    for g, c in sorted(games, key=lambda x: x[0]["start"]):
        li = xbmcgui.ListItem("%s  %s  [COLOR gray]%s[/COLOR]" % (clock(g["start"]), g["title"], c["name"]), offscreen=True)
        li.setArt({"thumb": g["image"], "icon": g["image"] or "DefaultAddonGame.png"})
        tag = li.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(g["title"])
        tag.setPlot("\n".join(x for x in (g["teams"], g["league"], c["name"]) if x))
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_live", id=c["id"], name=c["name"], image=c["logo"]),
                                    li, False)
    end(cache=False)


def schedule(api, tms, channel, name):
    now = time.time()
    for p in api.guide([tms], hours=12, start=int(now - 3 * 3600)).get(tms) or []:
        ended = p["start"] + p["duration"] <= now
        restartable = bool(p["vodseries"]) and p["start"] <= now      # airing or recently aired
        if ended and not restartable:
            continue                                                  # past, no catch-up: skip
        label = "%s  %s" % (clock(p["start"]), p["title"])
        if ended:
            label = "%s  %s" % (L(30096), label)                      # look-back item
        li = xbmcgui.ListItem(label, offscreen=True)
        li.setArt({"thumb": p["image"], "icon": p["image"] or "DefaultTVShows.png"})
        tag = li.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(p["title"])
        tag.setPlot("\n".join(x for x in (p["episode_title"] if p["episode_title"] != p["title"] else "", p["desc"]) if x))
        tag.setDuration(p["duration"])
        tag.setGenres(p["genres"])
        li.setProperty("IsPlayable", "true")
        over = url_for(action="play_restart", vod=p["vodseries"], at=p["start"], name=p["title"], image=p["image"])
        if ended:                                                     # can only be watched from the start
            target = over
        else:
            target = url_for(action="play_live", id=channel, name=name)
            if restartable:
                li.addContextMenuItems([(L(30096), "PlayMedia(%s)" % over)])
        xbmcplugin.addDirectoryItem(HANDLE, target, li, False)
    end(cache=False)


def play_restart(api, vod, at, name="", image=""):
    """Play a programme from the start (Start Over) or one that recently aired
    (look-back), via its catch-up VOD asset. Falls back with a notice when
    Spectrum offers no restart for it."""
    try:
        asset = api.restart_asset(vod, at)
    except ApiError as exc:
        ku.log_error("restart: %s" % exc)
        asset = ""
    if not asset:
        ku.notify(L(30097))
        refuse()
        return
    play_vod(api, "", asset, name, image)


def positions(api):
    """Where titles were left; none when Spectrum does not say or the
    setting is off."""
    if not ku.get_setting_bool("resume", True):
        return {}
    try:
        return api.positions()
    except ApiError as exc:
        ku.log_error("resume points: %s" % exc)
        return {}


def title_menu(api, t, on_list, left):
    menu = []
    if t["uri"]:
        menu.append((L(30072) if on_list else L(30071), "RunPlugin(%s)" % url_for(
            action="watch", uri=t["uri"], on=0 if on_list else 1)))
    if left:
        menu.append((L(30073), "RunPlugin(%s)" % url_for(action="forget", asset=t["asset"])))
    if t.get("trailer"):
        menu.append((L(30074), "PlayMedia(%s)" % url_for(action="play_trailer", asset=t["trailer"], name=t["title"],
                                                         image=t["image"])))
    if api.similar_uri(t):
        menu.append((L(30075), "Container.Update(%s)" % url_for(action="on_demand", uri=api.similar_uri(t))))
    if t["kind"] != "series" and t.get("tms") and t["uri"]:
        menu.append((L(30076), "Container.Update(%s)" % url_for(action="people", uri=t["uri"])))
    return menu


def add_title(api, t, left=None, on_list=False):
    """A movie or episode to play, or a series to open. left: positions()."""
    is_series = t["kind"] == "series"
    label = t["title"]
    if t["kind"] == "episode" and t.get("episode"):
        label = "%dx%02d. %s" % (t["season"], t["episode"], t["title"])
        if t.get("show") and not t.get("in_series"):          # on its own in a mixed list
            label = "%s - %s" % (t["show"], label)
    if t["entitled"] is False:
        label = "[COLOR gray]%s (%s)[/COLOR]" % (label, L(30021))
    elif not is_series and api.locked(t.get("blocked"), t.get("rating")):
        label += "  (%s)" % L(30065)
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"thumb": t["image"], "icon": t["image"] or "DefaultVideo.png", "poster": t["image"]})
    tag = li.getVideoInfoTag()
    tag.setMediaType({"series": "tvshow", "episode": "episode"}.get(t["kind"], "movie"))
    tag.setTitle(t["title"])
    tag.setPlot(t.get("plot") or "")
    tag.setGenres(t.get("genres") or [])
    tag.setMpaa(t.get("rating") or "")
    if t.get("year"):
        tag.setYear(int(t["year"]))
    if t.get("duration"):
        tag.setDuration(t["duration"])
    if t["kind"] == "episode":
        tag.setTvShowTitle(t.get("show") or "")
        tag.setSeason(t.get("season") or 0)
        tag.setEpisode(t.get("episode") or 0)
    at, length = (left or {}).get(t.get("asset"), (0, 0))
    if at:
        tag.setResumePoint(at, length or t.get("duration") or 0)
    li.addContextMenuItems(title_menu(api, t, on_list, bool(at)))
    if is_series:
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="series", uri=t["uri"]), li, True)
        return
    li.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_vod", uri=t["uri"], asset=t.get("asset"),
                                                name=t["title"], image=t["image"]), li, False)


def on_demand(api, uri="", shelf=None):
    folders, titles = api.on_demand(uri, int(shelf) if shelf not in (None, "") else None)
    if not folders and not titles:
        ku.notify(L(30022))
    for f in folders:
        folder(f["name"], url_for(action="on_demand", uri=f["uri"], shelf=f["shelf"]), image=f["image"])
    if not uri:
        folder(L(30077), url_for(action="on_demand", uri=ORIGINALS))
    add_titles(api, titles)
    end("files" if folders and not titles else "videos", cache=not titles)


def add_titles(api, titles, on_list=False):
    if ku.get_setting_bool("hide_others"):
        titles = [t for t in titles if t["entitled"] is not False]
    left = positions(api) if any(t.get("asset") for t in titles) else {}
    for t in titles:
        add_title(api, t, left, on_list)


def add_recording(api, t):
    """A recording to play; one still to come is only to read."""
    label, coming = t["title"], t["state"] in ("scheduled", "")
    if t["kind"] == "episode" and t["episode"]:
        label = "%dx%02d. %s" % (t["season"], t["episode"], label)
    if t["show"] and not t.get("in_series"):
        label = "%s - %s" % (t["show"], label)
    if t["start"]:
        label += "  [COLOR gray]%s %s[/COLOR]" % (time.strftime("%a %d %b", time.localtime(t["start"])), clock(t["start"]))
    if t["state"] in ("inProgress", "failed"):
        label += "  (%s)" % L(30101 if t["state"] == "inProgress" else 30102)
    elif not coming and api.locked(t["blocked"], t["rating"]):
        label += "  (%s)" % L(30065)
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"thumb": t["image"], "icon": t["image"] or "DefaultVideo.png", "poster": t["image"]})
    tag = li.getVideoInfoTag()
    tag.setMediaType("episode" if t["kind"] == "episode" else "video")
    tag.setTitle(t["title"])
    tag.setPlot(t["plot"])
    tag.setGenres(t["genres"])
    tag.setMpaa(t["rating"])
    if t["duration"]:
        tag.setDuration(t["duration"])
    if t["kind"] == "episode":
        tag.setTvShowTitle(t["show"])
        tag.setSeason(t["season"])
        tag.setEpisode(t["episode"])
    if coming or t["state"] == "failed":
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="noop"), li, False)
        return
    if t["left"] and ku.get_setting_bool("resume", True):
        tag.setResumePoint(t["left"], t["duration"])
    li.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_recording", id=t["recording"], name=t["title"], image=t["image"],
                                                rating=t["rating"], blocked=1 if t["blocked"] else ""), li, False)


def recordings(api, scheduled=False, uri=""):
    """Cloud DVR: what is recorded, what is still to come, or one series."""
    found = api.recorded_episodes(uri) if uri else api.recordings(scheduled)
    if not uri and not scheduled:
        folder(L(30100), url_for(action="recordings", scheduled=1), "DefaultYear.png")
    if not found:
        ku.notify(L(30022))
    for t in found:
        if t["kind"] == "series":
            folder("%s (%d)" % (t["title"], t["count"]) if t["count"] else t["title"],
                   url_for(action="recordings", uri=t["uri"]), image=t["image"])
        else:
            add_recording(api, t)
    end(cache=False)


def own_list(api, titles, on_list=False):
    if not titles:
        ku.notify(L(30022))
    add_titles(api, titles, on_list)
    end(cache=False)


def watch(api, uri, on):
    ku.notify((L(30078) if on else L(30079)) % api.set_watchlist(uri, on))
    xbmc.executebuiltin("Container.Refresh")


def people(api, uri):
    """The cast and crew of a title; each opens what else they are in."""
    t = api.movie(uri) or {}
    for c in t.get("people") or []:
        folder("%s  [COLOR gray]%s[/COLOR]" % (c["name"], c["as"]) if c["as"] else c["name"], url_for(
            action="on_demand", uri="/nns/V1/recommendations/tmsid/%s/%s/%s" % (t["tms"], c["kind"], c["id"])), "DefaultActor.png")
    if not t.get("people"):
        ku.notify(L(30022))
    end("files")


def series(api, uri, season=None):
    show, seasons = api.series(uri)
    if not seasons:
        ku.notify(L(30022))
    if season is None and len(seasons) > 1:
        for i, (name, eps) in enumerate(seasons):
            folder("%s (%d)" % (name, len(eps)), url_for(action="series", uri=uri, season=i),
                   image=eps[0]["image"] or (show or {}).get("image", ""))
        end("seasons")
        return
    add_titles(api, seasons[int(season or 0)][1] if int(season or 0) < len(seasons) else [])
    end("episodes", cache=False)


def search_prompt():
    query = ku.input_text(L(30004))
    if query and query.strip():
        xbmc.executebuiltin("Container.Update(%s)" % url_for(action="search", q=query.strip()))


def search(api, query):
    tms, titles, folders = api.search(query)
    if tms:
        chans = [c for c in api.playable_channels() if c["tmsId"] in tms]
        add_channels(api, chans)
    add_titles(api, titles)
    for f in folders:
        folder(f["name"], url_for(action="on_demand", uri=f["uri"]), image=f["image"])
    if not (tms or titles or folders):
        ku.notify(L(30022))
    end(cache=False)


# -- playing --------------------------------------------------------------------

def widevine_ready():
    """The Widevine module, installed by InputStream Helper when it is there."""
    try:
        import inputstreamhelper
    except ImportError:
        return True
    return inputstreamhelper.Helper("mpd", drm="com.widevine.alpha").check_inputstream()


def ask_pin(api):
    """The parental PIN, as Spectrum takes it; None when cancelled or wrong."""
    pin = ku.input_text(L(30080), hidden=True)
    if not pin:
        return None
    coded = api.check_pin(pin)
    if not coded:
        ku.notify(L(30081), icon=xbmcgui.NOTIFICATION_ERROR)
        return None
    return coded


def refuse():
    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))


def play(api, opened, name, image, asset=""):
    """Hand an opened stream to InputStream Adaptive, and its session to the
    service, which refreshes it and gives it back when it stops."""
    li = xbmcgui.ListItem(name, path=opened["manifest_url"], offscreen=True)
    li.setArt({"thumb": image, "icon": image})
    li.setMimeType("application/dash+xml")
    li.setContentLookup(False)
    li.setProperty("inputstream", "inputstream.adaptive")
    li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
    li.setProperty("inputstream.adaptive.license_key", "%s|%s|R{SSM}|" % (opened["license_url"], "&".join(
        "%s=%s" % (k, quote(v, safe="")) for k, v in opened["license_headers"].items())))
    xbmcgui.Window(10000).setProperty(PLAYING, json.dumps({
        "aegis": opened["aegis"], "refresh": opened["refresh"], "at": time.time(), "asset": asset}))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def play_live(api, channel, name="", image=""):
    pin = ""
    if api.parental()["on"]:
        c = next((c for c in api.channels() if c["id"] == channel), None)
        now = api.now_next([c["tmsId"]]).get(c["tmsId"], (None,))[0] if c and c["tmsId"] else None
        if not c or needs_pin(api, c["blocked"], now):
            pin = ask_pin(api)
    if pin is None or not widevine_ready():
        refuse()
        return
    recents_add(channel)
    play(api, api.live_stream(channel, pin), name, image)


def play_vod(api, uri, asset="", name="", image=""):
    pin = ""
    parental = api.parental()["on"]
    if not asset or parental:                  # a search result has only its page
        t = api.movie(uri) if uri else None
        if not t and not asset:
            raise NotEntitled("only to rent, or live only")
        if parental and (not t or api.locked(t["blocked"], t["rating"])):
            pin = ask_pin(api)
        asset = t["asset"] if t else asset
    if pin is None or not widevine_ready():
        refuse()
        return
    play(api, api.vod_stream(asset, pin), name, image, asset)


def play_recording(api, recording, name="", image="", rating="", blocked=False):
    pin = ask_pin(api) if api.parental()["on"] and api.locked(blocked, rating) else ""
    if pin is None or not widevine_ready():
        refuse()
        return
    play(api, api.recording_stream(recording, pin), name, image, RECORDING + recording)


def play_trailer(api, asset, name="", image=""):
    if widevine_ready():
        play(api, api.trailer_stream(asset), name, image)
    else:
        refuse()


# -- account --------------------------------------------------------------------

def sign_in():
    """Sign in with the TV password path, or automatically on the home line."""
    choice = xbmcgui.Dialog().select(L(30001), [L(30037), L(30042)])
    if choice == 0:
        done = sign_in_password()
    elif choice == 1:
        done = sign_in_auto()
    else:
        return
    if done:
        ku.set_setting("account", L(30034))
        ku.notify(L(30034))
        xbmc.executebuiltin("Container.Refresh")


def sign_in_password():
    user = ku.input_text(L(30103))
    if not user or not user.strip():
        return False
    password = ku.input_text(L(30047), hidden=True)
    if not password:
        return False
    try:
        get_api(QUICK).password_sign_in(user.strip(), password)
    except AuthError as exc:
        ku.log_error("password sign-in refused: %s" % exc)
        ku.ok_dialog(L(30048))
        return False
    except ApiError as exc:
        ku.log_error("password sign-in: %s" % exc)
        if not xbmc.Monitor().abortRequested():     # an open window would hold up the exit
            ku.ok_dialog(L(30026))
        return False
    return True


def sign_in_auto():
    """Ask Spectrum for the no-password in-home sign-in. It works on the
    account's own Spectrum line."""
    try:
        get_api(QUICK).auto_sign_in()
    except NeedsHomeNetwork as exc:
        ku.log_error("auto sign-in needs the home network: %s" % exc)
        ku.ok_dialog(L(30044))
        return False
    except AuthError as exc:
        ku.log_error("auto sign-in refused: %s" % exc)
        ku.ok_dialog(L(30045))
        return False
    except ApiError as exc:
        ku.log_error("auto sign-in: %s" % exc)
        if not xbmc.Monitor().abortRequested():
            ku.ok_dialog(L(30026))
        return False
    return True


def sign_out(api):
    if api.signed_in:
        api.sign_out()
    ku.delete_file(SIGNIN)
    ku.delete_file(REGION)
    ku.set_setting("account", "")
    ku.notify(L(30035))
    xbmc.executebuiltin("Container.Refresh")


def iptv(api, what, port):
    """IPTV Manager or IPTV Merge asks for the channels or the guide. It runs
    on their schedule: no dialogs, and no answer when there is a problem."""
    from lib import iptv as answers
    only = ku.get_setting_int("iptv_source", 0) == 1
    try:
        answers.answer(port, lambda: answers.channels(api, only) if what == "iptv_channels" else answers.epg(api, only), ku.log)
    except (ApiError, OSError, ValueError, TypeError) as exc:
        ku.log_error("IPTV Manager: %r" % exc)


def test_connection(api):
    """Settings > Test connection: a report without private data."""
    from lib import selftest
    progress = xbmcgui.DialogProgress()
    progress.create(L(30040))
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(name):
        steps.append(name)
        progress.update(min(95, len(steps) * 14), name)
        return not stopped()
    try:
        failed, report = selftest.run(on_step, api)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    ku.log("test connection, %d problem(s):\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(L(30040), report, usemono=True)


def router(paramstring):
    p = dict(parse_qsl(paramstring))
    action = p.get("action")
    api = get_api()
    try:
        if action is None:
            root(api)
        elif action == "live":
            live(api, p.get("only", ""))
        elif action == "sports":
            sports(api)
        elif action == "favourite":
            favourite(api, p["tms"], p.get("number"), p.get("on") == "1", p.get("name", ""))
        elif action == "continue_watching":
            own_list(api, api.continue_watching())
        elif action == "watchlist":
            own_list(api, api.watchlist(), on_list=True)
        elif action == "watch":
            watch(api, p["uri"], p.get("on") == "1")
        elif action == "forget":
            api.forget_positions([p["asset"]])
            xbmc.executebuiltin("Container.Refresh")
        elif action == "people":
            people(api, p["uri"])
        elif action == "play_trailer":
            play_trailer(api, p["asset"], p.get("name", ""), p.get("image", ""))
        elif action in ("iptv_channels", "iptv_epg"):
            iptv(api, action, p.get("port"))
        elif action == "schedule":
            schedule(api, p["tms"], p["id"], p.get("name", ""))
        elif action == "on_demand":
            on_demand(api, p.get("uri", ""), p.get("shelf"))
        elif action == "series":
            series(api, p["uri"], p.get("season"))
        elif action == "search_prompt":
            search_prompt()
        elif action == "search":
            search(api, p.get("q", ""))
        elif action == "play_live":
            play_live(api, p["id"], p.get("name", ""), p.get("image", ""))
        elif action == "play_vod":
            play_vod(api, p.get("uri", ""), p.get("asset", ""), p.get("name", ""), p.get("image", ""))
        elif action == "recordings":
            recordings(api, p.get("scheduled") == "1", p.get("uri", ""))
        elif action == "play_recording":
            play_recording(api, p["id"], p.get("name", ""), p.get("image", ""), p.get("rating", ""), p.get("blocked") == "1")
        elif action == "noop":
            return
        elif action == "play_restart":
            play_restart(api, p.get("vod", ""), p.get("at", ""), p.get("name", ""), p.get("image", ""))
        elif action == "sign_in":
            sign_in()
        elif action == "sign_out":
            sign_out(api)
        elif action == "test_connection":
            test_connection(get_api(QUICK))
    except Exception as exc:  # noqa: BLE001  say it, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        if isinstance(exc, AuthError):
            ku.ok_dialog(L(30023))
        else:
            ku.notify(L(30090) if isinstance(exc, NotHere) else L(30024) if isinstance(exc, NotEntitled) else L(30025) if isinstance(exc, TooManyStreams)
                      else L(30026), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play_live", "play_vod", "play_trailer", "play_restart", "play_recording"):
            refuse()
        elif action in (None, "live", "schedule", "on_demand", "series", "search", "sports", "continue_watching", "watchlist", "people", "recordings"):
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
