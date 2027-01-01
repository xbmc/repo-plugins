"""Japanese Animated Film Classics for Kodi: router and ListItem building."""

import sys
import urllib.parse

import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils as ku
from lib import selftest
from lib.api import KINDS, Jafc

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.jafc/"
ADDON_PATH = "special://home/addons/plugin.video.jafc/"
FANART = ADDON_PATH + "fanart.jpg"

# The site's ways to browse: (kind, menu label, plot, Kodi icon)
CATEGORY_MENUS = (
    ("stories", 32104, 32124, "DefaultGenre.png"),
    ("characters", 32105, 32125, "DefaultActor.png"),
    ("motions", 32106, 32126, "DefaultAddonVideo.png"),
    ("techniques", 32107, 32127, "DefaultStudios.png"),
)


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode({k: v for k, v in kw.items() if v not in (None, "")})


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return Jafc(cache_dir=ku.profile_dir(), log=log)


def english():
    return ku.get_setting_bool("english", True)


def end(content="videos", cache=True, category=""):
    if category:
        xbmcplugin.setPluginCategory(HANDLE, category)
    xbmcplugin.setContent(HANDLE, content)
    if content == "movies":
        for method in (xbmcplugin.SORT_METHOD_UNSORTED, xbmcplugin.SORT_METHOD_VIDEO_YEAR,
                       xbmcplugin.SORT_METHOD_LABEL_IGNORE_THE):
            xbmcplugin.addSortMethod(HANDLE, method)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def folder(label, url, icon="DefaultFolder.png", plot="", thumb=""):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": icon, "thumb": thumb or icon, "fanart": FANART})
    if plot:
        li.getVideoInfoTag().setPlot(plot)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


def next_page(**kw):
    folder(ku.localize(32100), url_for(**kw))


def film_info(tag, f, plot_extra=""):
    """A film's details on a ListItem's video tag."""
    tag.setMediaType("movie")
    tag.setTitle(f.get("title") or "")
    if f.get("original") and f["original"] != f.get("title"):
        tag.setOriginalTitle(f["original"])
    if f.get("year"):
        tag.setYear(int(f["year"]))
    if f.get("directors"):
        tag.setDirectors(f["directors"])
    if f.get("studio"):
        tag.setStudios([f["studio"]])
    if f.get("minutes"):
        tag.setDuration(int(f["minutes"]) * 60)
    # The film's story where the archive has one, else its short summary;
    # then the facts the site lists, the archive's notes, and the English
    # intertitles where the archive has them.
    facts = [x for x in (ku.localize(32118 if f.get("sound") else 32119), f.get("color"),
                         ku.localize(32120) if f.get("english") else "") if x]
    parts = [plot_extra, f.get("story") or f.get("summary"), "[I]%s[/I]" % " \u00b7 ".join(facts) if facts else ""]
    if f.get("description") and f["description"] not in (f.get("story"), f.get("summary")):
        parts.append(f["description"])
    if f.get("intertitles"):
        parts.append("[B]%s[/B] %s" % (ku.localize(32131), f["intertitles"]))
    tag.setPlot("\n\n".join(p for p in parts if p))


def film_item(f):
    """A playable ListItem for a film from any list."""
    title = f.get("title") or f.get("original") or str(f["id"])
    li = xbmcgui.ListItem(title, offscreen=True)
    thumb = f.get("thumb") or ""
    li.setArt({"thumb": thumb, "icon": thumb, "poster": thumb, "fanart": FANART})
    film_info(li.getVideoInfoTag(), f, "[B]%s[/B] %s" % (ku.localize(32115), f["reason"]) if f.get("reason") else "")
    li.setProperty("IsPlayable", "true")
    if f.get("english", True):
        # Both versions: the other one from the context menu.
        li.addContextMenuItems([
            (ku.localize(32113), "PlayMedia(%s)" % url_for(action="play", id=f["id"], lang="en")),
            (ku.localize(32114), "PlayMedia(%s)" % url_for(action="play", id=f["id"], lang="jp")),
        ])
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", id=f["id"]), li, False)


def add_films(films):
    for f in films:
        film_item(f)


# -- menus ------------------------------------------------------------------

def root():
    folder(ku.localize(32101), url_for(action="works"), "DefaultMovies.png", ku.localize(32121))
    folder(ku.localize(32102), url_for(action="works", sound="talkie"), "DefaultMovies.png", ku.localize(32122))
    folder(ku.localize(32103), url_for(action="works", sound="silent"), "DefaultMovies.png", ku.localize(32123))
    for kind, label, plot, icon in CATEGORY_MENUS:
        folder(ku.localize(label), url_for(action="categories", kind=kind), icon, ku.localize(plot))
    folder(ku.localize(32108), url_for(action="experts"), "DefaultActor.png", ku.localize(32128))
    folder(ku.localize(32109), url_for(action="search_prompt"), "DefaultAddonsSearch.png", ku.localize(32129))
    end("files")


def works(api, page=1, sound="all", query=""):
    films, more = api.works(page, order="year_asc", sound=sound, keyword=query)
    if query and not films and page == 1:
        ku.notify(ku.localize(32111) % query)
    add_films(films)
    if more:
        next_page(action="search" if query else "works", sound=sound if sound != "all" else None, q=query or None,
                  page=page + 1)
    label = {"talkie": 32102, "silent": 32103}.get(sound, 32101)
    end("movies", cache=not query, category=query or ku.localize(label))


def categories(api, kind):
    label = dict((k, l) for k, l, _p, _i in CATEGORY_MENUS).get(kind, 32104)
    for c in api.categories(kind):
        # Genre and technique counts are films; a character or motion count
        # is of scenes (a film with three dogs counts three), so not shown.
        name = "%s (%d)" % (c["name"], c["count"]) if c["count"] and kind in ("stories", "techniques") else c["name"]
        folder(name, url_for(action="category", kind=kind, id=c["id"], name=c["name"]), "DefaultFolder.png",
               c["description"], c["thumb"])
    end("files", category=ku.localize(label))


def category(api, kind, cid, name=""):
    add_films(api.category(kind, cid))
    end("movies", category=name)


def experts(api):
    for e in api.experts():
        plot = "[B]%s[/B]\n%s" % (e["role"], e["bio"]) if e["role"] else e["bio"]
        folder(e["name"], url_for(action="expert", who=e["page"], name=e["name"]), "DefaultActor.png", plot,
               e["thumb"])
    end("files", category=ku.localize(32108))


def expert(api, page, name=""):
    add_films(api.expert(page))
    end("movies", category=ku.localize(32130) % name if name else "")


def search_prompt():
    query = ku.input_text(ku.localize(32110))
    if query and query.strip():
        xbmc.executebuiltin("Container.Update(%s)" % url_for(action="search", q=query.strip()))


# -- playback ---------------------------------------------------------------

def play(api, fid, lang=None):
    # Nothing here is reported or saved (the archive has no account or watch
    # history, and there is no service), so Test connection's play
    # (lib/selftest.py, PLAY_PROPERTY) needs no gate.
    want_english = english() if lang not in ("en", "jp") else lang == "en"
    url, is_english = api.stream(fid, english=want_english)
    if lang and (lang == "en") != is_english:
        ku.notify(ku.localize(32116 if lang == "en" else 32117))
    f = api.film(fid)
    li = xbmcgui.ListItem(f.get("title") or "", path=url, offscreen=True)
    thumb = f.get("thumb") or ""
    li.setArt({"thumb": thumb, "icon": thumb, "poster": thumb, "fanart": FANART})
    film_info(li.getVideoInfoTag(), f)
    li.setMimeType("application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def test_connection():
    """Settings > Test connection: checks what the add-on needs and shows a
    report without private data."""
    name = ku.localize(32003)
    # Cancelling the question is a No as well (yesno returns False)
    with_playback = xbmcgui.Dialog().yesno(name, ku.localize(32005))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 20), step)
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
    try:
        page = max(1, int(params.get("page") or 1))
        if action is None:
            root()
        elif action == "works":
            works(get_api(), page, params.get("sound", "all"))
        elif action == "categories":
            categories(get_api(), params.get("kind", KINDS[0]))
        elif action == "category":
            category(get_api(), params.get("kind", KINDS[0]), int(params["id"]), params.get("name", ""))
        elif action == "experts":
            experts(get_api())
        elif action == "expert":
            expert(get_api(), params["who"], params.get("name", ""))
        elif action == "search_prompt":
            search_prompt()
        elif action == "search":
            works(get_api(), page, query=params.get("q", ""))
        elif action == "play":
            play(get_api(), int(params["id"]), params.get("lang"))
    except Exception as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        ku.notify(ku.localize(32112), icon=xbmcgui.NOTIFICATION_ERROR)
        if action == "play":
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        elif action != "search_prompt":
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
