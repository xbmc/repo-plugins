"""iHeartRadio for Kodi: live radio and podcasts, with an iHeart account's
My Stations and My Podcasts."""

import datetime
import json
import re
import sys
import urllib.parse

import xbmc
import xbmcgui
import xbmcplugin

from lib import iptv
from lib import kodiutils as ku
from lib import live
from lib import selftest
from lib.api import ApiError, BadLogin, IHeart, image, logo, stream_url

# Run as a script (RunScript(plugin.audio.iheart)): Lyrics View hands this
# add-on the player's Lyrics button while one of its stations plays.
AS_SCRIPT = len(sys.argv) < 2 or not str(sys.argv[1]).lstrip("-").isdigit()
BASE_URL = "plugin://plugin.audio.iheart/" if AS_SCRIPT else sys.argv[0]
HANDLE = -1 if AS_SCRIPT else int(sys.argv[1])
ADDON_ID = "plugin.audio.iheart"
LYRICS_HANDLER = "lyricsview.handler"
STATE_FILE = "state.json"
FANART = ku.addon().getAddonInfo("fanart")


def url_for(**kw):
    return BASE_URL + "?" + urllib.parse.urlencode({k: v for k, v in kw.items() if v not in (None, "")})


def log(message):
    if ku.get_setting_bool("debug_log"):
        ku.log(message)


def get_api():
    return IHeart(ku.read_json(STATE_FILE, {}) or {}, ku.get_setting("email"), ku.get_setting("password"), log=log)


def save(api):
    ku.write_json(STATE_FILE, api.state)


def end(content="", cache=True, category=None, replace=False):
    if category:
        xbmcplugin.setPluginCategory(HANDLE, category)
    if content:
        xbmcplugin.setContent(HANDLE, content)
    # replace: this listing takes the place of the one shown (Back skips it).
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache, updateListing=replace)


def strip_html(text):
    text = re.sub(r"<br\s*/?>|</p>", "\n", text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'").replace("&quot;", '"').strip()


def folder(label, url, icon="DefaultFolder.png", plot="", menu=None, thumb=None):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": icon, "thumb": thumb or icon, "fanart": FANART})
    if plot:
        li.getMusicInfoTag().setComment(plot)
    if menu:
        li.addContextMenuItems(menu)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


def next_page(**kw):
    folder(ku.localize(32110), url_for(**kw), "DefaultFolder.png")


# -- items --------------------------------------------------------------------

def followed_stations(api):
    """Ids of the stations followed, so every list offers Unfollow for
    them. Asked each time the list opens (a quick call; always up to
    date, follows made in the iHeart app too)."""
    try:
        return set(api.followed_station_ids())
    except Exception as exc:  # noqa: BLE001  the list still shows, with Follow
        log("followed stations: %r" % (exc,))
        return set()


def followed_podcasts(api):
    try:
        return {str(p.get("id")) for p in api.my_podcasts() if p.get("id")}
    except Exception as exc:  # noqa: BLE001
        log("followed podcasts: %r" % (exc,))
        return set()


def station_item(st, mine=False):
    sid = st.get("id")
    name = st.get("name") or ""
    where = ", ".join(m.get("city", "") for m in (st.get("markets") or [])[:1] if m.get("city"))
    genres = [g.get("name") for g in st.get("genres") or [] if g.get("name")]
    li = xbmcgui.ListItem(name, offscreen=True)
    art = image(logo(st))
    li.setArt({"thumb": art, "icon": art, "fanart": FANART})
    tag = li.getMusicInfoTag()
    tag.setMediaType("song")
    tag.setTitle(name)
    tag.setArtist(st.get("description") or name)
    tag.setAlbum(" ".join(x for x in (st.get("freq"), st.get("band")) if x) or name)
    tag.setGenres(genres)
    tag.setComment(" · ".join(x for x in (st.get("description"), where, st.get("callLetters")) if x))
    li.setProperty("IsPlayable", "true")
    menu = []
    if mine:
        menu.append((ku.localize(32112), "RunPlugin(%s)" % url_for(action="unfollow", id=sid, name=name)))
    else:
        menu.append((ku.localize(32111), "RunPlugin(%s)" % url_for(action="follow", id=sid, name=name)))
    li.addContextMenuItems(menu)
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", id=sid), li, False)


def add_stations(stations, mine=False, follows=()):
    for st in stations:
        if st.get("id"):
            station_item(st, mine or str(st["id"]) in follows)


def podcast_item(p, mine=False, suffix=False):
    pid, title = p.get("id"), strip_html(p.get("title") or "")
    label = ku.localize(32130) % title if suffix else title
    art = image(p.get("imageUrl") or p.get("image") or "")
    verb = (32112, "unfollow_podcast") if mine else (32111, "follow_podcast")
    folder(label, url_for(action="podcast", id=pid), "DefaultMusicAlbums.png", strip_html(p.get("description") or ""),
           [(ku.localize(verb[0]), "RunPlugin(%s)" % url_for(action=verb[1], id=pid, name=title))], thumb=art)


def add_podcasts(podcasts, mine=False, suffix=False, follows=()):
    for p in podcasts:
        if p.get("id"):
            podcast_item(p, mine or str(p["id"]) in follows, suffix)


# -- routes -------------------------------------------------------------------

def root(api):
    folder(ku.localize(32100), url_for(action="my_stations"), "DefaultMusicPlaylists.png", ku.localize(32122))
    folder(ku.localize(32101), url_for(action="my_podcasts"), "DefaultMusicPlaylists.png", ku.localize(32123))
    folder(ku.localize(32102), url_for(action="near"), "DefaultMusicRecentlyAdded.png")
    folder(ku.localize(32104), url_for(action="states"), "DefaultCountry.png")
    folder(ku.localize(32105), url_for(action="genres"), "DefaultMusicGenres.png")
    folder(ku.localize(32106), url_for(action="featured"), "DefaultMusicTop100.png")
    folder(ku.localize(32107), url_for(action="podcast_categories"), "DefaultMusicAlbums.png")
    search = xbmcgui.ListItem(ku.localize(32108), offscreen=True)
    search.setArt({"icon": "DefaultAddonsSearch.png", "thumb": "DefaultAddonsSearch.png", "fanart": FANART})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="search_prompt"), search, False)
    if not ku.get_setting("email"):
        li = xbmcgui.ListItem(ku.localize(32109), offscreen=True)
        li.setArt({"icon": "DefaultUser.png", "thumb": "DefaultUser.png", "fanart": FANART})
        li.getMusicInfoTag().setComment(ku.localize(32127))
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="sign_in"), li, False)
    end()


def my_stations(api):
    stations = api.my_stations()
    if not stations:
        ku.notify(ku.localize(32122))
    add_stations(stations, mine=True)
    end("songs", cache=False, category=ku.localize(32100))


def my_podcasts(api):
    podcasts = api.my_podcasts()
    if not podcasts:
        ku.notify(ku.localize(32123))
    add_podcasts(podcasts, mine=True)
    end("albums", cache=False, category=ku.localize(32101))


def city_label(m):
    return ku.localize(32124) % (m.get("city", ""), m.get("stateAbbreviation", ""), m.get("stationCount") or 0)


def city_menu(m):
    return [(ku.localize(32115), "RunPlugin(%s)" % url_for(action="set_city", id=m.get("marketId"), name=city_label(m)))]


def near(api, offset=0):
    """The home city from settings, else the nearest one by address."""
    market = ku.get_setting("home_market")
    name = ku.get_setting("home_city")
    if not market:
        nearby = api.markets(nearby=True)
        if not nearby:
            # iHeart could not place this internet address (outside the US,
            # some VPNs and providers): offer choosing the city instead of
            # an error and an empty list.
            li = xbmcgui.ListItem(ku.localize(32009), offscreen=True)
            li.setArt({"icon": "DefaultCountry.png", "thumb": "DefaultCountry.png", "fanart": FANART})
            li.getMusicInfoTag().setComment(ku.localize(32149))
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="choose_city"), li, False)
            end("files")
            return
        market, name = nearby[0]["marketId"], city_label(nearby[0])
        if not offset:
            # Found by internet address, which can be far off (an ISP's or a
            # VPN's location): offer the right one.
            li = xbmcgui.ListItem(ku.localize(32138) % nearby[0].get("city", ""), offscreen=True)
            li.setArt({"icon": "DefaultCountry.png", "thumb": "DefaultCountry.png", "fanart": FANART})
            li.getMusicInfoTag().setComment(ku.localize(32139))
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="choose_city"), li, False)
    stations(api, market=market, offset=offset, title=name, action="near")


def stations(api, market=None, genre=None, offset=0, title=None, action="stations"):
    found, total = api.stations(market=market, genre=genre, offset=offset)
    add_stations(found, follows=followed_stations(api))
    if offset + len(found) < total:
        next_page(action=action, market=market, genre=genre, offset=offset + len(found), title=title)
    end("songs", category=title)


def states(api):
    by_state = {}
    for m in api.markets():
        by_state.setdefault(m.get("stateName") or m.get("stateAbbreviation") or "?", []).append(m)
    for name in sorted(by_state):
        count = sum(m.get("stationCount") or 0 for m in by_state[name])
        folder("%s (%d)" % (name, count), url_for(action="cities", state=name), "DefaultCountry.png")
    end(category=ku.localize(32104))


def cities(api, state):
    ms = [m for m in api.markets() if (m.get("stateName") or m.get("stateAbbreviation") or "?") == state]
    for m in sorted(ms, key=lambda m: m.get("city") or ""):
        folder(city_label(m), url_for(action="stations", market=m["marketId"], title=city_label(m)), "DefaultCountry.png",
               menu=city_menu(m))
    end(category=state)


def genres(api):
    for g in api.genres():
        folder("%s (%d)" % (g.get("genreName"), g.get("count") or 0),
               url_for(action="stations", genre=g["id"], title=g.get("genreName")), "DefaultMusicGenres.png",
               thumb=image(g.get("image") or ""))
    end(category=ku.localize(32105))


def featured(api):
    add_stations(api.featured(), follows=followed_stations(api))
    end("songs", cache=False, category=ku.localize(32106))


def podcast_categories(api):
    for c in api.podcast_categories():
        folder(c.get("name") or "", url_for(action="podcast_category", id=c["id"], title=c.get("name")),
               "DefaultMusicGenres.png", thumb=image(c.get("image") or ""))
    end(category=ku.localize(32107))


def podcast_category(api, cid, title=None):
    add_podcasts(api.podcast_category(cid), follows=followed_podcasts(api))
    end("albums", category=title)


def oldest_first(api, pid):
    """This podcast's episode order: the one chosen for it, else the
    setting. Oldest first plays a story in order (Kodi plays the list from
    the episode chosen downwards)."""
    chosen = (api.state.get("episode_order") or {}).get(str(pid))
    return chosen == "oldest" if chosen else ku.get_setting_int("episode_order", 0) == 1


def podcast(api, pid, page_key=None, order=None):
    """A podcast's episodes. order ("oldest"/"newest"): the switch at the
    top was chosen: keep it for this podcast, and list the episodes again
    in place of the list shown."""
    if order in ("oldest", "newest"):
        api.state.setdefault("episode_order", {})[str(pid)] = order
    show = api.podcast(pid)
    oldest = oldest_first(api, pid)
    eps, nxt = api.episodes(pid, page_key, oldest=oldest)
    show_art = image(show.get("imageUrl") or "")
    if not page_key:
        # The order, and switching it. A folder, so Kodi never queues it
        # with the episodes it plays.
        folder(ku.localize(32144 if oldest else 32143),
               url_for(action="podcast", id=pid, order="newest" if oldest else "oldest"),
               "DefaultMusicPlaylists.png", ku.localize(32145))
    for e in eps:
        li = xbmcgui.ListItem(e.get("title") or "", offscreen=True)
        art = image(e.get("imageUrl") or "") or show_art
        li.setArt({"thumb": art, "icon": art, "fanart": FANART})
        tag = li.getMusicInfoTag()
        tag.setMediaType("song")
        tag.setTitle(e.get("title") or "")
        tag.setArtist(show.get("title") or "")
        tag.setAlbum(show.get("title") or "")
        tag.setComment(strip_html(e.get("description")))
        try:
            tag.setDuration(int(float(e.get("duration") or 0)))
            if e.get("startDate"):
                day = datetime.datetime.fromtimestamp(int(e["startDate"]) / 1000.0, datetime.timezone.utc)
                tag.setReleaseDate(day.strftime("%Y-%m-%d"))
        except (ValueError, TypeError, OverflowError):
            pass
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="episode", id=e["id"]), li, False)
    if nxt:
        next_page(action="podcast", id=pid, page=nxt)
    end("songs", category=show.get("title"), replace=bool(order))


def search_prompt():
    text = ku.input_text(ku.localize(32121))
    if text and text.strip():
        xbmc.executebuiltin("Container.Update(%s)" % url_for(action="search", q=text.strip()))


def search(api, query):
    found, pods = api.search(query)
    if not found and not pods:
        ku.notify(ku.localize(32118))
    add_stations(found, follows=followed_stations(api))
    add_podcasts(pods, suffix=True, follows=followed_podcasts(api))
    end("songs", cache=False, category=query)


# -- playback -----------------------------------------------------------------

def play(api, sid):
    st = api.station(sid)
    url = stream_url(st, prefer_hls=ku.get_setting_bool("use_hls", False))
    if not url:
        raise ApiError("no stream for station %s" % sid)
    li = xbmcgui.ListItem(st.get("name") or "", path=url, offscreen=True)
    art = image(logo(st))
    li.setArt({"thumb": art, "icon": art, "fanart": FANART})
    tag = li.getMusicInfoTag()
    tag.setTitle(st.get("name") or "")
    tag.setArtist(st.get("description") or "")
    li.setMimeType("application/vnd.apple.mpegurl" if ".m3u8" in url else "audio/aac")
    li.setContentLookup(False)
    if ku.selftest_playing():
        # Settings > Test connection plays this station for a few seconds
        # (lib/selftest.py): no listen registered with iHeart (its history
        # and My Stations' order), and nothing handed to the now-playing
        # service (iheart.station: it rewrites the player's song and looks
        # songs up) or to Lyrics View (lyricsview.handler).
        log("play %s: the test's play, nothing registered" % sid)
        xbmcplugin.setResolvedUrl(HANDLE, True, li)
        return
    # The now-playing service reads these (song titles for this station).
    home = xbmcgui.Window(10000)
    home.setProperty("iheart.station", str(sid))
    home.setProperty("iheart.name", st.get("name") or "")
    home.setProperty("iheart.desc", st.get("description") or "")
    home.setProperty("iheart.logo", art)
    home.setProperty("iheart.hls", "1" if ".m3u8" in url else "")
    home.clearProperty(live.SONG)
    # Lyrics View (the player's Lyrics button) hands the lyrics to this add-on.
    home.setProperty(LYRICS_HANDLER, ADDON_ID)
    log("play %s: %s" % (sid, url))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)
    if api.signed_in:
        api.register_listen(sid)


def play_episode(api, eid):
    e = api.episode(eid)
    if not e.get("mediaUrl"):
        raise ApiError("no audio for episode %s" % eid)
    home = xbmcgui.Window(10000)
    home.clearProperty("iheart.station")
    if home.getProperty(LYRICS_HANDLER) == ADDON_ID:
        home.clearProperty(LYRICS_HANDLER)
    # The playing item gets what the list showed: the podcast as artist and
    # album, the artwork, and this add-on's fanart.
    try:
        show = api.podcast(e["podcastId"]) if e.get("podcastId") else {}
    except (ApiError, ValueError) as exc:
        log("podcast of episode %s: %r" % (eid, exc))
        show = {}
    li = xbmcgui.ListItem(e.get("title") or "", path=e["mediaUrl"], offscreen=True)
    art = image(e.get("imageUrl") or "") or image(show.get("imageUrl") or "")
    li.setArt({"thumb": art, "icon": art, "fanart": FANART})
    tag = li.getMusicInfoTag()
    tag.setMediaType("song")
    tag.setTitle(e.get("title") or "")
    tag.setArtist(show.get("title") or "")
    tag.setAlbum(show.get("title") or "")
    tag.setComment(strip_html(e.get("description")))
    try:
        tag.setDuration(int(float(e.get("duration") or 0)))
    except (ValueError, TypeError):
        pass
    li.setContentLookup(False)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


# -- account ------------------------------------------------------------------

def sign_in(api):
    email = ku.input_text(ku.localize(32125))
    if not email:
        return
    password = ku.input_text(ku.localize(32126), hidden=True)
    if not password:
        return
    api.email, api.password = email.strip(), password
    try:
        api.ensure_session()
    except BadLogin as exc:
        ku.ok_dialog(ku.localize(32120) % exc)
        return
    ku.set_setting("email", email.strip())
    ku.set_setting("password", password)
    save(api)
    ku.notify(ku.localize(32116) % email.strip())
    xbmc.executebuiltin("Container.Refresh")


def sign_out(api):
    api.logout()
    ku.set_setting("email", "")
    ku.set_setting("password", "")
    save(api)
    ku.notify(ku.localize(32117))


def choose_city(api):
    """My city: by ZIP code, or a state and then one of its cities (Back
    from the cities returns to the states)."""
    by_state = {}
    for m in api.markets():
        by_state.setdefault(m.get("stateName") or m.get("stateAbbreviation") or "?", []).append(m)
    names = sorted(by_state)
    labels = ["%s (%d)" % (n, sum(m.get("stationCount") or 0 for m in by_state[n])) for n in names]
    dialog = xbmcgui.Dialog()
    while True:
        pick = dialog.select(ku.localize(32009), [ku.localize(32140)] + labels)
        if pick < 0:
            return
        if pick == 0:
            zip_code = ku.input_numeric(ku.localize(32141))
            if not zip_code:
                continue
            found = api.markets(zip_code=zip_code) if re.match(r"^\d{5}$", zip_code) else []
            if not found:
                ku.notify(ku.localize(32142) % zip_code)
                continue
            return set_city(found[0]["marketId"], city_label(found[0]))
        ms = sorted(by_state[names[pick - 1]], key=lambda m: m.get("city") or "")
        city = dialog.select(names[pick - 1], [city_label(m) for m in ms])
        if city >= 0:
            return set_city(ms[city]["marketId"], city_label(ms[city]))


def set_city(market, name):
    ku.set_setting("home_market", str(market))
    ku.set_setting("home_city", name)
    ku.notify(name, ku.localize(32115))
    xbmc.executebuiltin("Container.Refresh")   # "Live radio near you" shows the new city


# -- test of the connection -------------------------------------------------

def test_connection():
    """Settings > Test connection: checks what the add-on needs and shows a
    report without private data."""
    name = ku.localize(32027)
    # Playing a station is asked first (Cancel is No).
    with_playback = bool(xbmcgui.Dialog().yesno(name, ku.localize(32150)))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 8), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, with_playback=with_playback)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    ku.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


# -- router -------------------------------------------------------------------

def router(paramstring):
    params = dict(urllib.parse.parse_qsl(paramstring.lstrip("?")))
    action = params.get("action")
    if action == "test_connection":
        # A dialog, not a folder; it reads the saved session but never saves it.
        try:
            test_connection()
        except Exception as exc:  # noqa: BLE001
            ku.log_error("test_connection failed: %r" % (exc,))
        return
    api = get_api()
    # IPTV Manager calls /iptv/channels and /iptv/epg with ?port=N and wants
    # the answer on that socket, not a directory listing.
    try:
        source = ("both", "mine", "city")[ku.get_setting_int("iptv_source", 0) % 3]
        if iptv.handle(BASE_URL, params.get("port"), api, source, ku.get_setting("home_market") or None,
                       logo=lambda st: image(logo(st)), log=ku.log, image=lambda u: image(u, 300)):
            save(api)
            return
    except Exception as exc:  # noqa: BLE001  a bad sign-in, or iHeart down
        ku.log_error("IPTV Manager: %r" % (exc,))
        return
    try:
        offset = int(params.get("offset") or 0)
        if action is None:
            root(api)
        elif action == "my_stations":
            my_stations(api)
        elif action == "my_podcasts":
            my_podcasts(api)
        elif action == "near":
            near(api, offset)
        elif action == "stations":
            stations(api, params.get("market"), params.get("genre"), offset, params.get("title"))
        elif action == "states":
            states(api)
        elif action == "cities":
            cities(api, params["state"])
        elif action == "genres":
            genres(api)
        elif action == "featured":
            featured(api)
        elif action == "podcast_categories":
            podcast_categories(api)
        elif action == "podcast_category":
            podcast_category(api, params["id"], params.get("title"))
        elif action == "podcast":
            podcast(api, params["id"], params.get("page"), params.get("order"))
        elif action == "search_prompt":
            search_prompt()
        elif action == "search":
            search(api, params["q"])
        elif action == "play":
            play(api, params["id"])
        elif action == "episode":
            play_episode(api, params["id"])
        elif action in ("follow", "unfollow", "follow_podcast", "unfollow_podcast"):
            getattr(api, {"follow": "follow_station", "unfollow": "unfollow_station"}.get(action, action))(params["id"])
            ku.notify(ku.localize(32113 if action.startswith("follow") else 32114) % params.get("name", ""))
            # The list again: its menu now offers the other one (and an
            # unfollowed station leaves My Stations).
            xbmc.executebuiltin("Container.Refresh")
        elif action == "sign_in":
            sign_in(api)
        elif action == "logout":
            sign_out(api)
        elif action == "choose_city":
            choose_city(api)
        elif action == "set_city":
            set_city(params["id"], params.get("name", ""))
    except BadLogin as exc:
        ku.log_error("%s: sign-in failed: %s" % (action, exc))
        ku.ok_dialog(ku.localize(32120) % exc)
        fail(action)
    except Exception as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        ku.notify(ku.localize(32119), icon=xbmcgui.NOTIFICATION_ERROR)
        fail(action)
    if not (action == "play" and ku.selftest_playing()):   # the test saves nothing
        save(api)


NOT_FOLDERS = ("play", "episode", "search_prompt", "follow", "unfollow", "follow_podcast", "unfollow_podcast",
               "sign_in", "logout", "choose_city", "set_city", "test_connection")


def fail(action):
    if action in ("play", "episode"):
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
    elif action not in NOT_FOLDERS:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


# -- lyrics --------------------------------------------------------------------

def song_lyrics(api, song, cache):
    """Lyrics View's lines for the song on air: timed from the player's
    clock when the song started while the station played, an unsynced sheet
    for the song already playing when it was tuned in, none for breaks."""
    if not live.is_song(song):
        return []
    tpid = song["tpid"]
    if tpid not in cache:
        cache[tpid] = live.parse_lyrics(api.lyrics(tpid))
        log("lyrics for %s - %s (%s): %d lines" % (song.get("artist"), song.get("title"), tpid, len(cache[tpid])))
    start = song.get("t0")
    if start is not None:
        try:
            start += float(ku.get_setting("lyrics_delay") or 0)
        except ValueError:
            pass
    return live.lyric_lines(cache[tpid], start)


def show_lyrics(args):
    """The station's song on air in Lyrics View, switching with each song."""
    auto = "auto" in args
    home = xbmcgui.Window(10000)
    if ku.selftest_playing():   # Test connection's short play: no lyrics
        return None
    try:
        import lyricsview
    except ImportError:
        return ku.notify(ku.localize(32132))
    if not home.getProperty("iheart.station"):
        if not auto:
            ku.notify(ku.localize(32133))
        return None
    if home.getProperty("iheart.hls"):
        if not auto:
            ku.notify(ku.localize(32134))
        return None
    api, cache = get_api(), {}

    def on_air():
        try:
            return json.loads(home.getProperty(live.SONG) or "{}")
        except ValueError:
            return {}

    def load():
        song = on_air()
        lines = []
        try:
            lines = song_lyrics(api, song, cache)
        except Exception as exc:  # noqa: BLE001  the view still shows the song
            ku.log_error("lyrics: %r" % (exc,))
        name = home.getProperty("iheart.name")
        if live.is_song(song):
            return lines, song.get("title") or name, " · ".join(x for x in (song.get("artist"), name) if x), \
                song.get("art") or home.getProperty("iheart.logo")
        return lines, name, home.getProperty("iheart.desc"), home.getProperty("iheart.logo")

    lines, title, subtitle, art = load()
    if not lines and auto:
        return None     # opened automatically for a break or a song without lyrics
    lyricsview.show(lines, loader=load, title=title, subtitle=subtitle, art=art,
                    watch=lambda: on_air().get("key"))
    return None


def lyrics_script(args):
    if "lyricsbutton" in args:
        # Estuary's player Lyrics button runs this skin string's script.
        xbmc.executebuiltin("Skin.SetString(LyricScript_Path,script.module.lyricsview)")
        return ku.notify(ku.localize(32131))
    try:
        show_lyrics(args)
    except Exception as exc:  # noqa: BLE001
        ku.log_error("lyrics failed: %r" % (exc,))
    return None


if __name__ == "__main__":
    if AS_SCRIPT:
        lyrics_script(sys.argv[1:])
    else:
        router(sys.argv[2] if len(sys.argv) > 2 else "")
