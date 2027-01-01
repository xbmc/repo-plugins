"""NASA+ for Kodi: live and on demand. Router and ListItem building."""

import sys
import time
import urllib.parse

import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils as ku
from lib import selftest
from lib.api import ApiError, NasaPlus, image, text

MAX_HEIGHT = (0, 1080, 720, 480)          # the Maximum quality setting's choices
HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.nasa/"
FANART = "special://home/addons/plugin.video.nasa/fanart.jpg"
# The YouTube channels the old add-on listed, still there (NASA's main,
# Goddard, JPL, Kennedy); played by the YouTube add-on if installed.
YOUTUBE = (("NASA", "UCLA_DiR1FfKNvjuUpBHmylQ"), ("NASA Goddard", "UCAY-SMFNfynqz1bdoaV8BeQ"),
           ("NASA Jet Propulsion Laboratory", "UCryGec9PdUCLjpJW2mgCuLw"),
           ("NASA's Kennedy Space Center", "UCjJtr2fFcUp6yljzJOzpHUg"))


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode(kw)


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return NasaPlus(log=log)


def end(content="videos", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def folder(label, url, icon="DefaultFolder.png", plot=""):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": icon, "fanart": FANART})
    if plot:
        li.getVideoInfoTag().setPlot(plot)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


def playable(label, url, art=None, plot="", duration=0, mpaa="", date="", live=False):
    li = xbmcgui.ListItem(label, offscreen=True)
    art = dict(art or {})
    art.setdefault("fanart", FANART)
    li.setArt(art)
    tag = li.getVideoInfoTag()
    tag.setMediaType("video")
    tag.setTitle(label)
    tag.setPlot(plot)
    if duration:
        tag.setDuration(int(duration))
    if mpaa:
        tag.setMpaa(mpaa)
    if date:
        tag.setPremiered(date[:10])
    if live:
        li.setProperty("IsLive", "true")
    li.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(HANDLE, url, li, False)


def _clock(ts):
    return time.strftime("%a %d %b %H:%M", time.localtime(ts)) if ts else ""


# -- routes -------------------------------------------------------------------

def root():
    folder(ku.localize(32100), url_for(action="live"), "DefaultTVShows.png")
    folder(ku.localize(32101), url_for(action="videos"), "DefaultRecentlyAddedEpisodes.png")
    folder(ku.localize(32102), url_for(action="terms", tax="series"), "DefaultTVShows.png")
    folder(ku.localize(32103), url_for(action="terms", tax="topic"), "DefaultGenre.png")
    folder(ku.localize(32104), url_for(action="search"), "DefaultAddonsSearch.png")
    folder(ku.localize(32105), url_for(action="youtube"), "DefaultFolder.png")
    end("files")


def live(api):
    now = time.time()
    streams = api.live()
    on_now = {i["url"] for i in streams}
    for i in streams:
        playable(i["title"], url_for(action="play_live", url=i["url"], title=i["title"]),
                 {"icon": "DefaultTVShows.png"}, ku.localize(32110) if i["title"] == "NASA+" else "", live=True)
    for e in api.events(now):
        if e["url"] in on_now:
            continue                           # already listed as on now
        when = ku.localize(32111) if e["start"] <= now else _clock(e["start"])
        label = "%s  [COLOR gray]%s[/COLOR]" % (e["title"], when)
        plot = e["plot"] or ""
        if e["start"] > now:
            plot = (ku.localize(32112) % _clock(e["start"])) + ("\n\n" + plot if plot else "")
        playable(label, url_for(action="play_live", url=e["url"], title=e["title"]),
                 {"thumb": e["image"], "icon": e["image"] or "DefaultTVShows.png"}, plot, live=True)
    end("videos", cache=False)


def add_videos(items):
    for v in items:
        meta = v.get("meta") or {}
        poster = image(v)
        title = text(v.get("title"))
        try:
            runtime = int(float(meta.get("runtime") or 0))
        except ValueError:
            runtime = 0
        playable(title, url_for(action="play", id=v["id"]), {"thumb": poster, "icon": poster, "poster": poster},
                 text(v.get("content")) or text(v.get("excerpt")), runtime, meta.get("rating") or "", v.get("date") or "")


def videos(api, page=1, **filters):
    items, more = api.videos(page, **filters)
    if not items and page == 1:
        ku.notify(ku.localize(32113))
    add_videos(items)
    if more:
        kw = dict(filters, action="videos", page=page + 1)
        folder(ku.localize(32114) % (page + 1), url_for(**{k: v for k, v in kw.items() if v}), "DefaultFolder.png")
    end("videos", cache=not filters.get("search"))


def terms(api, tax):
    for tid, name, count in api.taxonomy(tax):
        if tax == "series":
            url = url_for(action="series", id=tid)
        else:
            url = url_for(action="videos", **{tax: tid})
        folder("%s  [COLOR gray](%d)[/COLOR]" % (name, count), url, "DefaultFolder.png")
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    end("files")


def series(api, tid):
    add_videos(api.series_videos(tid))
    end("episodes")


def search(api, query=None, page=1):
    if not query:
        query = ku.input_text(ku.localize(32104))
        if not query:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
            return
    videos(api, page, search=query)


def youtube():
    for name, cid in YOUTUBE:
        folder(name, "plugin://plugin.video.youtube/channel/%s/" % cid, "DefaultFolder.png", ku.localize(32115))
    end("files")


def resolve(url, title="", live=False, api=None):
    # Nothing here is reported or saved (no account, no watch history, no
    # service), so Test connection's play (lib/selftest.py, PLAY_PROPERTY)
    # needs no gate.
    # Kodi's own player by default: NASA+'s master playlists mislabel their
    # audio (docs/recon.md), which makes InputStream Adaptive offer a silent
    # first track; Kodi's player reads the real stream and gets it right.
    use_isa = ku.get_setting_bool("use_isa", False)
    if not use_isa and api is not None:
        # Kodi's player opens every variant of a master before it starts;
        # hand it one (Maximum quality setting) so it starts at once.
        url = api.stream_url(url, MAX_HEIGHT[ku.get_setting_int("max_quality", 0)])
    li = xbmcgui.ListItem(title, path=url, offscreen=True)
    li.setMimeType("application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    if use_isa:
        li.setProperty("inputstream", "inputstream.adaptive")
    if live:
        li.setProperty("IsLive", "true")
    ku.log("play %s" % url.split("?")[0])
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def test_connection():
    """Settings > Test connection: checks what the add-on needs and shows a
    report without private data."""
    name = ku.localize(32008)
    # Cancelling the question is a No as well (yesno returns False)
    with_playback = xbmcgui.Dialog().yesno(name, ku.localize(32010))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 16), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, with_playback, stopped)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    ku.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def router(paramstring):
    params = dict(urllib.parse.parse_qsl(paramstring))
    action = params.get("action")
    if action == "test_connection":
        # A dialog, not a folder or a play: none of the directory or
        # resolve calls below.
        try:
            test_connection()
        except Exception as exc:  # noqa: BLE001
            ku.log_error("test_connection failed: %r" % (exc,))
        return
    api = get_api()
    try:
        if action is None:
            root()
        elif action == "live":
            live(api)
        elif action == "videos":
            videos(api, int(params.get("page", 1)), series=params.get("series"), topic=params.get("topic"),
                   genre=params.get("genre"), search=params.get("search"))
        elif action == "terms":
            terms(api, params["tax"])
        elif action == "series":
            series(api, params["id"])
        elif action == "search":
            search(api, params.get("q"), int(params.get("page", 1)))
        elif action == "youtube":
            youtube()
        elif action == "play":
            v = api.video(params["id"])
            resolve(v["meta"]["video-url"], text(v.get("title")), api=api)
        elif action == "play_live":
            url, title = params.get("url"), params.get("title", "")
            resolve(url or api.channel_url(), title or "NASA+", live=True, api=api)
    except (ApiError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        # The text of a failed search request holds what was typed
        ku.log_error("%s failed: %s" % (action, type(exc).__name__))
        if ku.get_setting_bool("debug_log"):
            ku.log("%s: %r" % (action, exc))
        ku.notify(ku.localize(32116), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_live"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        else:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
