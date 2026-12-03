import time
_STARTED = time.perf_counter()  # start of the add-on's own start-up (the [timing] line shows how long the imports take)
import os
import datetime
import json

import sys
from urllib.parse import parse_qs
import itertools

import xbmc
import xbmcvfs
import xbmcgui
import xbmcplugin

import utils
from utils import *
from interface import *
from cache import PageCache

STARTUP = time.perf_counter() - _STARTED
utils.log_hook = lambda message: xbmc.log(message, xbmc.LOGINFO)

DEFAULT_MANIFESTATION = 0
RADIOFRANCE_PAGE = "https://www.radiofrance.fr"

CACHE_TIMEOUT = datetime.timedelta(seconds=300)
CACHE_DIR = os.path.join(xbmcvfs.translatePath('special://temp/'), 'radiofrance_cache_v3')
CACHE = PageCache(CACHE_DIR, CACHE_TIMEOUT.total_seconds())

# the stream lookup of a radio (url + "now playing" rule) is static: kept on disk for 30 minutes (set up in main())
LIVE_STORE_DIR = os.path.join(xbmcvfs.translatePath('special://temp/'), 'radiofrance_live_v1')

# caches of previous versions: one big json file that was read and rewritten on every navigation
for old in ('my_cache.json', 'radiofrance_cache_v2.json'):
    try:
        os.remove(os.path.join(xbmcvfs.translatePath('special://temp/'), old))
    except OSError:
        pass

def needs_network(raw):
    """Only live radios make requests while a menu is built (stream + now playing): they alone are worth threads."""
    if not isinstance(raw, dict):
        return False
    return typename(raw) == Model.BRAND.name or any(typename(sub) == Model.BRAND.name for sub in collect_subs(raw) if isinstance(sub, dict))

def build_lists(data, args, url):
    gui_elements_list = []

    mode = args.get("mode", [None])[0]
    if mode is None:
        Search(args).add(gui_elements_list)
        Podcasts(args).add(gui_elements_list)

    item = create_item_from_page(data)
    context = data.get('context', {})

    if mode == "index":
        element_index = int(args.get("index", [None])[0])
        items_list = create_item(0, item.subs[element_index], context).subs
    else:
        items_list = item.subs

    # the current page is the one asked for: new-model pages only give `lastPage`
    current_page = int(args.get("page", ["1"])[0])
    item.pages = (current_page, max(item.pages[1], current_page))
    Pages(item, args).add(gui_elements_list)

    context = data.get('context', {})
    if any(needs_network(raw) for raw in items_list):
        from concurrent.futures import ThreadPoolExecutor  # imported when needed: ~100 ms on a small device
        with ThreadPoolExecutor() as executor:
            elements_lists = list(executor.map(lambda idx, data: add_with_index(idx, data, args, context), range(len(items_list)), items_list))
    else:
        elements_lists = [add_with_index(idx, raw, args, context) for idx, raw in enumerate(items_list)]

    gui_elements_list.extend(itertools.chain.from_iterable(elements_lists))

    xbmcplugin.setContent(addon_handle, "episodes")
    xbmcplugin.addDirectoryItems(addon_handle, gui_elements_list, len(gui_elements_list))
    xbmcplugin.endOfDirectory(addon_handle)

def add_with_index(index, data, args, context):
    try:
        item = create_item(index, data, context)
    except ItemCreationError as e:
        xbmc.log(f"Error: {e} on {e.data}", xbmc.LOGERROR)
        return []

    xbmc.log(str(item), xbmc.LOGDEBUG)
    elements_list = []
    url = args.get("url", [""])[0]

    if len(item.subs) <= 2:
        for sub_index, sub_data in enumerate(item.subs):
            try:
                sub_item = create_item(sub_index, sub_data, context)
            except ItemCreationError as e:
                xbmc.log(f"Error: {e} on {e.data}", xbmc.LOGERROR)
                continue
            if sub_item.is_folder():
                if sub_item.path is not None:
                    elements_list.append(Folder(sub_item, args).construct())
            elif sub_item.path is not None:
                elements_list.append(Playable(sub_item, args).construct())
    elif len(item.subs) > 1:
        elements_list.append(Indexed(item, url, index, args).construct())

    if item.is_folder() and item.path is not None:
        elements_list.append(Folder(item, args).construct())
    elif not item.is_folder() and item.path is not None:
        elements_list.append(Playable(item, args).construct())

    return elements_list

LIVE_PROPERTY = "radiofrance.live"  # on the Home window: survives from one run of the add-on to the next

def remember_live(stream, offset):
    state = {"stream": stream, "offset": offset, "since": time.time()}
    xbmcgui.Window(10000).setProperty(LIVE_PROPERTY, json.dumps(state))

def recall_live():
    try:
        state = json.loads(xbmcgui.Window(10000).getProperty(LIVE_PROPERTY))
        return state if isinstance(state, dict) and {"stream", "offset", "since"} <= set(state) else None
    except ValueError:
        return None

def resolve_stream(url):
    """The stream of a live radio: `url` is either the stream or the lookup url of a radio listed while it was unreachable."""
    if TRANSISTOR_PATH in url:
        return live_stream_url(fetch_live(url))
    return url

def play_live(stream, offset=0):
    """Play a live stream `offset` seconds behind live (0 = live) and remember where we are for skip()."""
    url = timeshift_url(stream, offset)
    remember_live(stream, offset)
    xbmc.log(f"[timeshift] playing {url}", xbmc.LOGINFO)
    play(url)

def brand(args):
    url = args.get("url", [""])[0]
    xbmc.log(f"[Play Brand]: {url}", xbmc.LOGINFO)
    try:
        stream = resolve_stream(url)
    except Exception as e:
        fail_playback(f"Cannot resolve live stream: {e}")
        return
    play_live(stream, 0)

def timeshift(args):
    """A live radio played `offset` seconds behind live (from the "Rewind" entries of a station's context menu)."""
    url = args.get("url", [""])[0]
    if "start" in args:  # "from the start of this programme"
        offset = -max(0, int(time.time()) - int(args["start"][0]))
    else:
        offset = -abs(int(args.get("offset", ["0"])[0]))
    xbmc.log(f"[Rewind]: {url} by {-offset} s", xbmc.LOGINFO)
    try:
        stream = resolve_stream(url)
    except Exception as e:
        fail_playback(f"Cannot resolve live stream: {e}")
        return
    play_live(stream, offset)

def skip(args):
    """Back / forward in the live radio that is playing, as the web player's buttons do: the stream is
    reopened at the new offset (the site's playlists are all "live"; there is nothing to seek in).
    Anything else that is playing keeps Kodi's own skip."""
    delta = int(args.get("delta", ["0"])[0])
    player = xbmc.Player()
    playing = player.getPlayingFile() if player.isPlaying() else ""
    state = recall_live()
    if state and playing and timeshift_url(playing, 0) == timeshift_url(state["stream"], 0):
        pass
    elif is_live_stream(playing):  # started some other way: the offset is in the url, the pauses are unknown
        state = {"stream": timeshift_url(playing, 0), "offset": stream_offset(playing), "since": time.time()}
    else:
        xbmc.executebuiltin("Action(StepForward)" if delta > 0 else "Action(StepBack)")
        return

    try:
        player_time = player.getTime()
    except RuntimeError:
        player_time = None
    now = time.time()
    current = estimate_offset(state, now, player_time)
    new_offset = min(0, round(current + delta))
    xbmc.log(f"[skip] {delta:+d} s: requested offset {state['offset']}, player time {player_time}, "
             f"since start {now - state['since']:.0f} s => now {current:.0f} s behind live, new offset {new_offset}", xbmc.LOGINFO)
    if new_offset == 0 and stream_offset(playing) == 0 and abs(current) < 10:
        xbmcgui.Dialog().notification("RadioFrance", localize(30110), xbmcgui.NOTIFICATION_INFO)  # already live
        return

    url = timeshift_url(state["stream"], new_offset)
    try:
        item = player.getPlayingItem()  # keeps the title and the art of what is playing
    except (RuntimeError, AttributeError):
        item = xbmcgui.ListItem()
    item.setPath(url)
    remember_live(state["stream"], new_offset)
    player.play(url, item)

def timeshift_lookback():
    """Seconds of live-stream history a programme can be replayed from when its audio is not published
    (setting "Replay depth", in minutes; 55 minutes were verified, tools/probe_timeshift.py measures more)."""
    import xbmcaddon
    try:
        minutes = xbmcaddon.Addon().getSettingInt("iptv_timeshift_minutes")
    except (RuntimeError, KeyError, ValueError):
        minutes = 0
    return minutes * 60 if minutes > 0 else TIMESHIFT_LOOKBACK

def replay(args):
    """A programme of the guide (IPTV Simple's catchup-id): its published audio when there is one, else the live
    stream replayed from the programme's start; if that start is already beyond the stream's history but part of
    the programme is not, from the earliest point the stream allows (and the user is told how much is missing)."""
    player, url = args.get("player", [""])[0], args.get("url", [""])[0]
    start, stop = int(args.get("start", ["0"])[0]), int(args.get("stop", ["0"])[0])
    xbmc.log(f"[Replay]: player id {player}, start {start}, stop {stop}", xbmc.LOGINFO)
    if player:
        try:
            audio = aod_stream_url(fetch_data(aod_url(player), SITE_HEADERS))
            play(podcast_url(audio))
            return
        except Exception as e:
            xbmc.log(f"[Replay] no published audio for {player}: {e}", xbmc.LOGINFO)
    now, limit = int(time.time()), timeshift_lookback()
    age = now - start
    if start and age >= 0 and (age <= limit or (stop and now - stop <= limit)):
        try:
            stream = resolve_stream(url)
        except Exception as e:
            fail_playback(f"Cannot resolve live stream: {e}")
            return
        offset = min(age, limit)
        if age - offset >= 60:
            xbmcgui.Dialog().notification("RadioFrance", localize(30212).format((age - offset) // 60), xbmcgui.NOTIFICATION_INFO)
        xbmc.log(f"[Replay] from the stream, {offset} s back (the programme started {age} s ago, depth {limit} s)", xbmc.LOGINFO)
        play_live(stream, -offset)
        return
    fail_playback(f"Programme {player} is no longer available")

PVR_DIR = os.path.join(xbmcvfs.translatePath('special://profile/addon_data/plugin.audio.radiofrance/'), 'iptv')

def update_pvr_files(notify=False):
    """Write the M3U and XMLTV files that IPTV Simple reads (see iptv.py); used by the service and the settings button."""
    import xbmcaddon
    import iptv  # only the PVR update needs it
    addon = xbmcaddon.Addon()
    temp = xbmcvfs.translatePath('special://temp/')
    past = PageCache(os.path.join(temp, 'radiofrance_grid_past_v1'), 12 * 3600)  # a past day does not change
    current = PageCache(os.path.join(temp, 'radiofrance_grid_v1'), 1800)
    today = iptv.paris_date(time.time())

    def fetch_page(url, day):
        cache = past if day is not None and day < today else current
        page = cache.get(url)
        if page is None:
            page = expand_json(fetch_text(url))
            cache.put(url, page)
        return page

    started = time.perf_counter()
    try:
        report = iptv.update(PVR_DIR, fetch_page, time.time(), addon.getSettingInt("iptv_days_back"), addon.getSettingInt("iptv_days_forward"),
                             lookback=timeshift_lookback())
    except Exception as e:
        xbmc.log(f"[iptv] update failed: {type(e).__name__}: {e}", xbmc.LOGERROR)
        if notify:
            xbmcgui.Dialog().notification("RadioFrance", localize(30207), xbmcgui.NOTIFICATION_ERROR)
        return None
    xbmc.log(f"[iptv] {report['channels']} channels, {report['programmes']} programmes in {(time.perf_counter() - started) * 1000:.0f} ms"
             f"{' (kept the previous guide)' if report['kept_previous_guide'] else ''} -> {report['xmltv']}; replay: "
             f"{report['replayable']['published']} published, {report['replayable']['stream']} from the stream", xbmc.LOGINFO)
    for error in report["errors"]:
        xbmc.log(f"[iptv] {error}", xbmc.LOGINFO)
    if notify:
        xbmcgui.Dialog().notification("RadioFrance", localize(30206).format(report["channels"], report["programmes"]), xbmcgui.NOTIFICATION_INFO)
    return report

def episode(args):
    """Resolve an episode (player endpoint, or episode page) to its audio file and play it."""
    url = args.get("url", [""])[0]
    xbmc.log(f"[Play Episode]: {url}", xbmc.LOGINFO)
    started = time.perf_counter()
    try:
        if AOD_PATH in url:
            audio = aod_stream_url(fetch_data(url, SITE_HEADERS))
        else:
            audio = find_audio_url(expand_json(fetch_text(f"{url}/__data.json")))
        log_timings(url, {"startup": STARTUP, "resolve": time.perf_counter() - started}, http_detail())
    except Exception as e:
        fail_playback(f"Cannot load episode {url}: {e}")
        return
    if audio is None:
        fail_playback(f"No audio stream found in episode {url}")
        return
    play(podcast_url(audio))

def fail_playback(message):
    xbmc.log(message, xbmc.LOGERROR)
    xbmcgui.Dialog().notification("RadioFrance", localize(30105), xbmcgui.NOTIFICATION_ERROR)
    xbmcplugin.setResolvedUrl(addon_handle, False, xbmcgui.ListItem())

def play(url):
    play_item = xbmcgui.ListItem(path=url)
    xbmcplugin.setResolvedUrl(addon_handle, True, listitem=play_item)

def safe_build_lists(data, args, url):
    try:
        build_lists(data, args, url)
    except ItemCreationError as e:
        xbmc.log(f"Cannot build {url}: {e} on {e.data}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification("RadioFrance", localize(30106), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(addon_handle, succeeded=False)

def search(args):
    kb = xbmc.Keyboard("Odyssées", localize(30103))
    kb.doModal()
    if not kb.isConfirmed():
        return
    term = kb.getText()

    new_args = {k: v[0] for k, v in args.items()}
    new_args["mode"] = "page"
    new_args["url"] = f"{RADIOFRANCE_PAGE}/recherche"
    new_args = {k: [v] for k, v in new_args.items()}
    try:
        data = fetch_search(term)
    except Exception as e:
        xbmc.log(f"Cannot search {term!r}: {e}", xbmc.LOGERROR)
        xbmcgui.Dialog().notification("RadioFrance", localize(30106), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(addon_handle, succeeded=False)
        return
    safe_build_lists(data, new_args, new_args["url"][0])

def get_and_build_lists(args, url_args="?"):
    xbmc.log(f"Get and build: {args} (url args: {url_args})", xbmc.LOGINFO)
    url = args.get("url", [RADIOFRANCE_PAGE])[0]
    key = url + url_args
    timings = {"startup": STARTUP}
    notes = ""

    started = time.perf_counter()
    data = CACHE.get(key)
    timings["cache read"] = time.perf_counter() - started

    if data is None:
        try:
            started = time.perf_counter()
            text = fetch_text(f"{url}/__data.json{url_args}")
            timings["fetch"] = time.perf_counter() - started
            notes = http_detail()
            started = time.perf_counter()
            data = expand_json(text)
            timings["decode"] = time.perf_counter() - started
        except Exception as e:
            xbmc.log(f"Cannot load {url}: {e}", xbmc.LOGERROR)
            xbmcgui.Dialog().notification("RadioFrance", localize(30106), xbmcgui.NOTIFICATION_ERROR)
            xbmcplugin.endOfDirectory(addon_handle, succeeded=False)
            return
        started = time.perf_counter()
        CACHE.put(key, data)
        timings["cache write"] = time.perf_counter() - started
    else:
        xbmc.log(f"Using cached data for url: {key}", xbmc.LOGINFO)

    started = time.perf_counter()
    safe_build_lists(data, args, url)
    timings["build"] = time.perf_counter() - started
    log_timings(key, timings, notes)

def http_detail():
    """' (http: headers 430, body 24)': where the time of the last request went (see utils.last_http)."""
    if not utils.last_http:
        return ""
    return " (http: " + ", ".join(f"{name} {seconds * 1000:.0f}" for name, seconds in utils.last_http.items()) + ")"

def log_timings(what, timings, notes=""):
    """One line per page with where the time went (in ms), to find out what is slow on a given device."""
    details = " | ".join(f"{name} {seconds * 1000:.0f}" for name, seconds in timings.items())
    xbmc.log(f"[timing] {what}: {details} | total {sum(timings.values()) * 1000:.0f} ms{notes}", xbmc.LOGINFO)

def main():
    utils.store = PageCache(LIVE_STORE_DIR, 1800)  # global state is set up by the entry point, not at import
    args = parse_qs(sys.argv[2][1:])
    mode = args.get("mode", [None])[0]

    xbmc.log(f"Mode: {mode}, Args: {args}", xbmc.LOGINFO)

    # Initial launch of add-on
    url = ""
    url_args = "?"
    # url_args += "recent=false&"
    if "page" in args and int(args.get("page", ["1"])[0]) > 1:
        url_args += f"&p={args.get('page', ['1'])[0]}"
    if mode == "stream":
        play(args["url"][0])
    elif mode == "search":
        search(args)
    elif mode == "brand":
        brand(args)
    elif mode == "episode":
        episode(args)
    elif mode == "timeshift":
        timeshift(args)
    elif mode == "skip":
        skip(args)
    elif mode == "replay":
        replay(args)
    elif mode == "iptv_update":
        update_pvr_files(notify=True)
    else:
        if mode == "podcasts":
            args["url"][0] += "/podcasts"
        elif not mode:
            url = RADIOFRANCE_PAGE
            args["url"] = [url]
        # New page
        get_and_build_lists(args, url_args)

if __name__ == "__main__":
    addon_handle = int(sys.argv[1])
    main()
