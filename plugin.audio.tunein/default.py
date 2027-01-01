"""TuneIn radio for Kodi: browse, search, local radio, podcasts, favourites,
and TuneIn sign-in (link code, or username and password)."""

import json
import sys
import time
import urllib.parse
import uuid

import xbmc
import xbmcgui
import xbmcplugin

from lib import iptv
from lib import kodiutils as ku
from lib import lyrics
from lib.api import OPML, ApiError, AuthError, TuneIn, flatten, guide_id_of

# Run as a script (RunScript(plugin.audio.tunein)): Lyrics View hands this
# add-on the player's Lyrics button while one of its stations plays.
AS_SCRIPT = len(sys.argv) < 2 or not sys.argv[1].lstrip("-").isdigit()
BASE = "plugin://plugin.audio.tunein/" if AS_SCRIPT else sys.argv[0]
HANDLE = -1 if AS_SCRIPT else int(sys.argv[1])
FAVOURITES = "favourites.json"     # kept on this Kodi while signed out
AUTH = "auth.json"                 # {access, refresh, expires, username, method}
PRESET_IDS = "preset_ids.json"     # the account's favourites, for the menus
PLAYING = "tunein.playing"           # home window property the service reads


def url_for(**params):
    return BASE + "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})


def serial():
    """This Kodi's device id for TuneIn (made once)."""
    value = ku.get_setting("serial")
    if not value:
        value = str(uuid.uuid4())
        ku.set_setting("serial", value)
    return value


def auth():
    return ku.read_json(AUTH, {}) or {}


def signed_in():
    return bool(auth().get("access"))


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return TuneIn(log=log, serial=serial(), token=auth().get("access", ""))


def save_sign_in(api, tokens, method):
    tokens["method"] = method
    ku.write_json(AUTH, tokens)
    api.token = tokens["access"]
    show_account(api, tokens.get("username"))


def show_account(api, name=""):
    """Settings > Signed in as: the account's name, asked of TuneIn when the
    sign-in did not give it."""
    if not name:
        try:
            name = api.account_name()
            ku.log("account name: %s" % ("found" if name else "TuneIn gave none"))
        except ApiError as exc:
            ku.log_error("account name: %s" % exc)
    ku.set_setting("account", name or ku.localize(30034))


def end(content="songs", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def folder(label, url, icon="DefaultFolder.png", thumb=None, plot="", menu=None):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt({"icon": icon, "thumb": thumb or icon})
    if plot:
        li.getMusicInfoTag().setComment(plot)
    if menu:
        li.addContextMenuItems(menu)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


# -- favourites -----------------------------------------------------------------
# Signed in, favourites are the account's TuneIn favourites ("presets"), the
# same as in the TuneIn app; signed out, they are kept on this Kodi.

def favourites():
    return ku.read_json(FAVOURITES, []) or []


def is_favourite(gid):
    if signed_in():
        return gid in (ku.read_json(PRESET_IDS, []) or [])
    return any(f.get("guide_id") == gid for f in favourites())


def fav_menu(outline, gid):
    if not gid or gid[0] not in "sp":                # stations and shows
        return []
    if is_favourite(gid):
        return [(ku.localize(30012), "RunPlugin(%s)" % url_for(action="fav_remove", id=gid,
                                                                   name=outline.get("text")))]
    keep = {k: outline.get(k) for k in ("text", "subtext", "image", "URL", "type", "item", "guide_id")
            if outline.get(k)}
    keep["guide_id"] = gid
    return [(ku.localize(30011), "RunPlugin(%s)" % url_for(action="fav_add", data=json.dumps(keep)))]


# -- listing --------------------------------------------------------------------

def add_outline(outline):
    gid = guide_id_of(outline)
    text = outline.get("text") or ""
    sub = outline.get("subtext") or outline.get("playing") or outline.get("current_track") or ""
    image = outline.get("image") or ""
    menu = fav_menu(outline, gid)
    if outline.get("type") == "audio" and gid:
        li = xbmcgui.ListItem(text, sub, offscreen=True)
        li.setArt({"thumb": image, "icon": image or "DefaultAudio.png"})
        tag = li.getMusicInfoTag()
        tag.setTitle(text)
        tag.setComment(sub)
        tag.setMediaType("song")
        if outline.get("topic_duration"):
            tag.setDuration(int(outline["topic_duration"]))
        li.setProperty("IsPlayable", "true")
        if menu:
            li.addContextMenuItems(menu)
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", id=gid, name=text, image=image), li, False)
    elif outline.get("item") == "url" or not _is_directory(outline.get("URL") or ""):
        # A favourite that is the listener's own stream address (TuneIn's
        # "URLs" presets): played as it is. Anything that is neither a
        # stream nor a TuneIn page is left out rather than listed as a
        # folder that cannot open.
        url = outline.get("URL") or ""
        if url.startswith(("http://", "https://")):
            li = xbmcgui.ListItem(text, sub, offscreen=True)
            li.setArt({"thumb": image or "DefaultAudio.png", "icon": image or "DefaultAudio.png"})
            li.getMusicInfoTag().setTitle(text)
            li.getMusicInfoTag().setMediaType("song")
            li.setProperty("IsPlayable", "true")
            xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_url", key=ku.url_key(url), name=text,
                                                        image=image),
                                        li, False)
    elif outline.get("URL"):
        folder(text, url_for(action="browse", url=outline["URL"], title=text), thumb=image or None,
               plot=sub, menu=menu)


def _is_directory(url):
    """Whether a link opens one of TuneIn's own pages."""
    return url.replace("http://", "https://", 1).startswith(OPML)


def list_body(body, url=None, title=""):
    """A directory page. A page made of several sections (Local Stations,
    Stations, Shows, Explore ...) gets a folder per section; one section,
    or plain outlines, are listed directly."""
    sections = [b for b in body if b.get("children")]
    if len(sections) > 1 and url:
        for i, b in enumerate(body):
            if b.get("children"):
                folder(b.get("text") or "", url_for(action="browse", url=url, section=i,
                                                    title=b.get("text") or title))
            elif b.get("type") in ("link", "audio"):
                add_outline(b)
        return
    for _section, outline in flatten(body):
        add_outline(outline)


def root(api):
    folder(ku.localize(30001), url_for(action="favourites"), "DefaultMusicPlaylists.png")
    # An action, not a folder: it asks for the words, then opens the results
    # at an address with the words in it (as iHeart's does), so going back to
    # the results never asks again.
    li = xbmcgui.ListItem(ku.localize(30002), offscreen=True)
    li.setArt({"icon": "DefaultMusicSearch.png", "thumb": "DefaultMusicSearch.png"})
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="search_prompt"), li, False)
    if not signed_in():
        li = xbmcgui.ListItem(ku.localize(30030), offscreen=True)
        li.setArt({"icon": "DefaultUser.png", "thumb": "DefaultUser.png"})
        li.getMusicInfoTag().setComment(ku.localize(30031))
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="sign_in"), li, False)
    elif ku.get_setting("account") in ("", ku.localize(30034)) and not auth().get("name_asked"):
        # Signed in before the add-on asked TuneIn for the name: ask once
        show_account(api, auth().get("username"))
        ku.write_json(AUTH, dict(auth(), name_asked=True))
    _title, body = api.browse()
    icons = {"local": "DefaultAddonMusic.png", "music": "DefaultMusicGenres.png",
             "talk": "DefaultAddonPVRClient.png", "sports": "DefaultAddonGame.png",
             "location": "DefaultCountry.png", "language": "DefaultLanguage.png",
             "podcast": "DefaultMusicPlaylists.png"}
    for b in body:
        if b.get("URL"):
            folder(b.get("text") or "", url_for(action="browse", url=b["URL"], title=b.get("text")),
                   icons.get(b.get("key") or "", "DefaultFolder.png"))
    end("files")


def browse(api, url, section=None):
    _title, body = api.browse(url)
    if section is not None:
        try:
            body = body[int(section)].get("children") or []
        except (IndexError, ValueError):
            body = []
    if not body:
        ku.notify(ku.localize(30020))
    list_body(body, url if section is None else None)
    end()


def search_prompt():
    query = ku.input_text(ku.localize(30002))
    if query and query.strip():
        xbmc.executebuiltin("Container.Update(%s)" % url_for(action="search", q=query.strip()))


def search(api, query=None):
    query = query or ku.input_text(ku.localize(30002))   # an older shortcut without the words
    if not query:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    _title, body = api.search(query)
    # Stations first, then shows (podcasts), then the rest (artists, songs).
    order = {"station": 0, "show": 1}
    plain = sorted([b for b in body if b.get("type") in ("link", "audio")],
                   key=lambda b: (order.get(b.get("item"), 2),
                                  query.lower() not in (b.get("text") or "").lower()))
    if not plain and not body:
        ku.notify(ku.localize(30020))
    for b in plain:
        add_outline(b)
    end(cache=False)


def with_account(api, call, ask=True):
    """Run call() on the account; when TuneIn says the sign-in is no longer
    valid, sign in again with the saved password (if that is how this Kodi
    signed in), else ask the listener to sign in again (ask=False: not from
    the background; the next time they open their favourites)."""
    try:
        return call()
    except AuthError:
        user, password = ku.get_setting("username"), ku.get_setting("password")
        if auth().get("method") == "password" and user and password:
            save_sign_in(api, api.login(user, password), "password")
            return call()
        if not ask:
            raise
        forget_sign_in()
        ku.ok_dialog(ku.localize(30035))
        raise


def remember_presets(body):
    ku.write_json(PRESET_IDS, [guide_id_of(o) for _s, o in flatten(body) if guide_id_of(o)])


def list_favourites(api):
    if signed_in():
        body = with_account(api, api.presets)
        remember_presets(body)
        if not flatten(body):
            ku.notify(ku.localize(30013))
        list_body(body)
        end(cache=False)
        return
    favs = favourites()
    if not favs:
        ku.notify(ku.localize(30013))
    for f in favs:
        add_outline(f)
    end(cache=False)


def iptv_favourites(api):
    """The favourites' outlines, for IPTV Manager's channels."""
    if not signed_in():
        return favourites()
    return [o for _s, o in flatten(with_account(api, api.presets, ask=False))]


def fav_add(api, data):
    try:
        outline = json.loads(data)
    except ValueError:
        return
    gid = outline.get("guide_id") or ""
    if signed_in():
        with_account(api, lambda: api.set_favourite(gid, True))
        ids = [i for i in (ku.read_json(PRESET_IDS, []) or []) if i != gid] + [gid]
        ku.write_json(PRESET_IDS, ids)
    else:
        favs = [f for f in favourites() if f.get("guide_id") != gid]
        favs.append(outline)
        ku.write_json(FAVOURITES, favs)
    ku.notify(ku.localize(30014) % outline.get("text", ""))


def fav_remove(api, gid, name=""):
    if signed_in():
        with_account(api, lambda: api.set_favourite(gid, False))
        ku.write_json(PRESET_IDS, [i for i in (ku.read_json(PRESET_IDS, []) or []) if i != gid])
        ku.notify(ku.localize(30015) % (name or gid))
    else:
        favs = favourites()
        gone = [f for f in favs if f.get("guide_id") == gid]
        ku.write_json(FAVOURITES, [f for f in favs if f.get("guide_id") != gid])
        if gone:
            ku.notify(ku.localize(30015) % gone[0].get("text", ""))
    xbmc.executebuiltin("Container.Refresh")


# -- account ----------------------------------------------------------------------

def sign_in(api):
    """Choose: link with a code (enter it at tunein.com/auto on a phone or
    computer) or type a username and password."""
    choice = xbmcgui.Dialog().select(ku.localize(30030), [ku.localize(30036), ku.localize(30037)])
    if choice == 0:
        sign_in_code(api)
    elif choice == 1:
        sign_in_password(api)


def sign_in_code(api):
    link = api.begin_link()
    text = ku.localize(30038) % (link["url"], link["code"])
    dialog = xbmcgui.DialogProgress()
    dialog.create(ku.localize(30036), text)
    started = time.time()
    monitor = xbmc.Monitor()
    tokens = None
    try:
        while not tokens:
            left = link["expires"] - (time.time() - started)
            if left <= 0:
                ku.ok_dialog(ku.localize(30039))
                return
            dialog.update(int(100 * left / link["expires"]), text)
            if monitor.waitForAbort(link["interval"]) or dialog.iscanceled():
                return
            tokens = api.finish_link(link["device_code"])
    finally:
        dialog.close()
    ku.set_setting("username", "")
    ku.set_setting("password", "")
    save_sign_in(api, tokens, "code")
    signed_in_done(api)


def sign_in_password(api):
    user = ku.input_text(ku.localize(30032))
    if not user:
        return
    password = ku.input_text(ku.localize(30033), hidden=True)
    if not password:
        return
    try:
        tokens = api.login(user.strip(), password)
    except AuthError:
        ku.ok_dialog(ku.localize(30040))
        return
    ku.set_setting("username", user.strip())
    ku.set_setting("password", password)
    save_sign_in(api, tokens, "password")
    signed_in_done(api)


def signed_in_done(api):
    """Signed in: offer to copy favourites kept on this Kodi to TuneIn."""
    ku.notify(ku.localize(30041) % ku.get_setting("account"))
    local = favourites()
    if local and xbmcgui.Dialog().yesno(ku.ADDON_NAME, ku.localize(30042) % len(local)):
        failed = []
        for f in local:
            try:
                api.set_favourite(f.get("guide_id") or "", True)
            except ApiError as exc:
                ku.log_error("copy favourite %s: %s" % (f.get("guide_id"), exc))
                failed.append(f)
        if failed:              # kept, and offered again at the next sign-in
            ku.write_json(FAVOURITES, failed)
        else:
            ku.delete_file(FAVOURITES)
    try:                            # so the menus know them before My Favourites is opened
        remember_presets(api.presets())
    except ApiError as exc:
        ku.log_error("favourites after sign-in: %s" % exc)
    xbmc.executebuiltin("Container.Refresh")


def forget_sign_in():
    ku.delete_file(AUTH)
    ku.delete_file(PRESET_IDS)
    ku.set_setting("account", "")
    ku.set_setting("username", "")
    ku.set_setting("password", "")


def sign_out(api):
    if signed_in():
        api.sign_out()
    forget_sign_in()
    ku.notify(ku.localize(30043))
    xbmc.executebuiltin("Container.Refresh")


# -- playing ----------------------------------------------------------------------

def play(api, gid, name="", image="", url=None):
    """A TuneIn station or episode (gid), or the listener's own stream
    address (url, from their favourites)."""
    if url:
        media = ""
    else:
        url, media = api.stream_url(gid)
    li = xbmcgui.ListItem(name, path=url, offscreen=True)
    # The station's logo is small: not stretched over the screen as fanart
    li.setArt({"thumb": image, "icon": image})
    tag = li.getMusicInfoTag()
    tag.setTitle(name)
    tag.setMediaType("song")
    li.setContentLookup(False)
    if media == "hls" or ".m3u8" in url.split("?", 1)[0]:
        li.setMimeType("application/vnd.apple.mpegurl")
    elif media == "aac":
        li.setMimeType("audio/aac")
    elif media == "mp3":
        li.setMimeType("audio/mpeg")
    home = xbmcgui.Window(10000)
    home.clearProperty(lyrics.SONG)
    # A station's lyrics are this add-on's to show (Lyrics View asks it).
    if gid.startswith("s"):
        home.setProperty(lyrics.HANDLER, ku.ADDON_ID)
    elif home.getProperty(lyrics.HANDLER) == ku.ADDON_ID:
        home.clearProperty(lyrics.HANDLER)
    # The service shows what a station plays now (song, artist, art).
    home.setProperty(PLAYING, json.dumps({"id": gid, "url": url, "name": name, "image": image}))
    # A listener's own address can hold a login: not in the log
    ku.log("play %s (%s) %s" % (gid, media, url.split("?", 1)[0] if gid else "own stream address"))
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


# -- lyrics -----------------------------------------------------------------------

def show_lyrics(auto=False):
    """The station's song on air in Lyrics View, switching with each song.
    auto: Lyrics View opened by itself, so say nothing without lyrics."""
    try:
        import lyricsview
    except ImportError:
        ku.notify(ku.localize(30061))
        return
    home = xbmcgui.Window(10000)
    try:
        station = json.loads(home.getProperty(PLAYING) or "{}")
    except ValueError:
        station = {}
    if not (station.get("id") or "").startswith("s"):
        if not auto:
            ku.notify(ku.localize(30062))
        return
    found = {}

    def on_air():
        try:
            return json.loads(home.getProperty(lyrics.SONG) or "{}")
        except ValueError:
            return {}

    def load():
        song, name = on_air(), station.get("name") or ""
        if not song:
            return [], name, "", station.get("image") or ""
        key = song["key"]
        if key not in found:
            try:
                text = lyrics.find(song["title"], song["artist"])
                found[key] = lyricsview.parse_lrc(text) if text else []
            except Exception as exc:  # noqa: BLE001  the view still shows the song
                ku.log_error("lyrics: %r" % exc)
        lines, start = found.get(key) or [], song.get("t0")
        if start is not None:
            try:
                start += float(ku.get_setting("lyrics_delay") or 0)
            except ValueError:
                pass
        return (lyrics.timed(lines, start), song["title"], " \u00b7 ".join(x for x in (song["artist"], name) if x),
                song.get("image") or station.get("image") or "")

    lines, title, subtitle, art = load()
    if auto and not lines:
        return
    lyricsview.show(lines, loader=load, title=title, subtitle=subtitle, art=art, watch=lambda: on_air().get("key"))


def script(args):
    if "lyricsbutton" in args:
        # Estuary's player Lyrics button runs this skin string's script.
        xbmc.executebuiltin("Skin.SetString(LyricScript_Path,script.module.lyricsview)")
        ku.notify(ku.localize(30063))
        return
    try:
        show_lyrics("auto" in args)
    except Exception as exc:  # noqa: BLE001
        ku.log_error("lyrics: %r" % exc)


def test_connection(api):
    """Settings > Test connection: checks what the add-on needs, here, and
    shows a report without private data (for bug reports)."""
    from lib import selftest
    name = ku.localize(30056)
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
        failed, report = selftest.run(on_step, api, signed_in(), auth().get("method", ""))
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    ku.log("test connection, %d problem(s):\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def router(paramstring):
    params = dict(urllib.parse.parse_qsl(paramstring))
    action = params.get("action")
    api = get_api()
    # IPTV Manager calls /iptv/channels and /iptv/epg with ?port=N and wants
    # the answer on that socket, not a directory listing.
    try:
        source = ("mine", "both", "local")[ku.get_setting_int("iptv_source", 0) % 3]
        if iptv.handle(BASE, params.get("port"), api, source, lambda: iptv_favourites(api), ku.log):
            return
    except Exception as exc:  # noqa: BLE001  TuneIn down, or the sign-in ended
        ku.log_error("IPTV Manager: %r" % exc)
        return
    try:
        if action is None:
            root(api)
        elif action == "browse":
            browse(api, params.get("url"), params.get("section"))
        elif action == "search_prompt":
            search_prompt()
        elif action == "search":
            search(api, params.get("q"))
        elif action == "favourites":
            list_favourites(api)
        elif action == "fav_add":
            fav_add(api, params.get("data", ""))
        elif action == "fav_remove":
            fav_remove(api, params.get("id", ""), params.get("name", ""))
        elif action == "sign_in":
            sign_in(api)
        elif action == "logout":
            sign_out(api)
        elif action == "play":
            play(api, params.get("id", ""), params.get("name", ""), params.get("image", ""))
        elif action == "play_url":
            play(api, "", params.get("name", ""), params.get("image", ""), 
                 url=params.get("url") or ku.url_of(params.get("key")))
        elif action == "test_connection":
            test_connection(api)
    except (ApiError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        ku.notify(ku.localize(30021), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_url"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        elif action not in ("fav_add", "fav_remove", "sign_in", "logout", "test_connection", "search_prompt"):
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


if __name__ == "__main__":
    if AS_SCRIPT:
        script(sys.argv[1:])
    else:
        router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
