"""Adult Swim for Kodi: router and ListItem building."""

import calendar
import os
import re
import sys
import time
import urllib.parse

import requests
import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils as ku
from lib import selftest
from lib.api import CATALOGUE_TTL, AdultSwim, ApiError, AuthRequired, VideoGone
from lib.qr import png as qr_png, solid
from lib.tve import NotAuthorized, NotSignedIn, Tve, TveError

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.aswim/"
STATE_FILE = "state.json"
CATALOGUE_FILE = "catalogue.json"


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode(kw)


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return AdultSwim(state=ku.read_json(STATE_FILE, {}) or {}, log=log)


def get_tve(api):
    return Tve(api.state, api.page_scripts, log=api.log)


def save_state(api):
    if selftest_playing():
        return      # the test's play: it saves nothing (see selftest_playing)
    ku.write_json(STATE_FILE, api.state)


def selftest_playing():
    """True while Settings > Test connection plays an episode (lib/selftest.py
    sets the Home-window property around its play). The play route then
    passes no provider token (the test plays a FREE episode only: a locked
    one is refused, not unlocked), shows no dialog, never signs out, and
    saves no state. There is no service and nothing is reported to Adult
    Swim, so nothing else needs gating; a few seconds leave no Kodi resume
    point or watched mark."""
    return bool(xbmcgui.Window(10000).getProperty(selftest.PLAY_PROPERTY))


# A listing refresh asked for by this call, done once its state is saved: a
# refresh started earlier could read the old state.json and write it back
# (undoing a sign-in or sign-out).
REFRESH = []


def refresh_after_save():
    REFRESH.append(True)


def end(content="videos", cache=True):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def folder(label, url, icon=None, art=None, plot=""):
    li = xbmcgui.ListItem(label, offscreen=True)
    li.setArt(art or {"icon": icon or "DefaultFolder.png"})
    if plot:
        li.getVideoInfoTag().setPlot(plot)
    xbmcplugin.addDirectoryItem(HANDLE, url, li, True)


def catalogue(api, needed=True):
    """Every video, kept for some hours. needed=False: {} when it did not load."""
    cat = ku.read_json(CATALOGUE_FILE, {}) or {}
    if cat.get("videos") and 0 <= time.time() - cat.get("at", 0) < CATALOGUE_TTL:
        return cat
    try:
        cat = api.load_catalogue()
        ku.write_json(CATALOGUE_FILE, cat)
    except (ApiError, requests.RequestException) as exc:
        ku.log_error("list of videos: %s" % ku.error_text(exc))
        if needed and not cat.get("videos"):
            raise
    return cat                                 # an older list is better than none


def add_video(v, show="", mixed=False, note=""):
    """An episode or clip to play. mixed: in a list of several shows, whose
    name then goes first; note: shown after the title."""
    season, episode = int(v.get("seasonNumber") or 0), int(v.get("episodeNumber") or 0)
    label = v.get("title") or ""
    if mixed:
        label = "%s - %s" % (show, label) if show else label
        if season and episode:
            label = "%s (S%02dE%02d)" % (label, season, episode)
    elif season and episode:
        label = "S%02dE%02d - %s" % (season, episode, label)
    if note:
        label = "%s  [COLOR gray]%s[/COLOR]" % (label, note)
    li = xbmcgui.ListItem(label, offscreen=True)
    poster = v.get("poster") or ""
    li.setArt({"thumb": poster, "icon": poster, "fanart": poster})
    tag = li.getVideoInfoTag()
    tag.setMediaType("video" if v.get("type") == "CLIP" else "episode")
    tag.setTitle(v.get("title") or "")
    tag.setTvShowTitle(show or "")
    tag.setPlot(v.get("description") or "")
    if season:
        tag.setSeason(season)
    if episode:
        tag.setEpisode(episode)
    if v.get("duration"):
        tag.setDuration(int(float(v["duration"])))
    if v.get("tvRating"):
        tag.setMpaa(v["tvRating"])
    aired = v.get("firstAiring") or v.get("launchDate")
    if aired:
        tag.setFirstAired(aired[:10])
    li.setProperty("IsPlayable", "true")
    xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", id=v["id"]), li, False)


# -- routes ---------------------------------------------------------------

def root(api):
    tve = get_tve(api)
    folder(ku.localize(32100), url_for(action="shows"), "DefaultTVShows.png")
    folder(ku.localize(32142), url_for(action="recent"), "DefaultRecentlyAddedEpisodes.png")
    folder(ku.localize(32143), url_for(action="leaving"), "DefaultInProgressShows.png")
    folder(ku.localize(32144), url_for(action="clips"), "DefaultVideo.png")
    folder(ku.localize(32101), url_for(action="live"), "DefaultTVShows.png")
    folder(ku.localize(32133), url_for(action="schedule"), "DefaultAddonPVRClient.png")
    folder(ku.localize(32132), url_for(action="search_prompt"), "DefaultAddonsSearch.png")
    if tve.signed_in():
        label = ku.localize(32121) % (tve.state.get("mvpd_name") or tve.state.get("mvpd") or "")
        li = xbmcgui.ListItem(label, offscreen=True)
        li.setArt({"icon": "DefaultUser.png"})
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="logout"), li, False)
    else:
        li = xbmcgui.ListItem(ku.localize(32120), offscreen=True)
        li.setArt({"icon": "DefaultUser.png"})
        li.getVideoInfoTag().setPlot(ku.localize(32122))
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="login"), li, False)
    end("files", cache=False)


class SignInWindow(xbmcgui.WindowDialog):
    """A QR code for the provider sign-in link, the link spelled out, and a
    countdown; polls Adobe until the sign-in lands. Back cancels."""

    def __init__(self):
        super().__init__()
        self.cancelled = False

    def onAction(self, action):
        if action.getId() in (xbmcgui.ACTION_PREVIOUS_MENU, xbmcgui.ACTION_NAV_BACK, 92, 10):
            self.cancelled = True
            self.close()

    @classmethod
    def run(cls, tve, code, url, name):
        path = os.path.join(ku.profile_dir(), "signin-%s.png" % code["code"])
        qr_png(url, path)
        w = cls()
        back = solid(os.path.join(ku.profile_dir(), "signin-back.png"), grey=16)
        w.addControl(xbmcgui.ControlImage(0, 0, 1280, 720, back))
        w.addControl(xbmcgui.ControlLabel(40, 30, 1200, 40, ku.localize(32124) % name,
                                          font="font14", textColor="FFFFFFFF", alignment=2))
        w.addControl(xbmcgui.ControlImage(450, 85, 380, 380, path))
        status = xbmcgui.ControlLabel(40, 650, 1200, 40, "", font="font13", textColor="FFFFFFFF", alignment=2)
        text = xbmcgui.ControlTextBox(60, 480, 1160, 150, font="font10", textColor="FFBBBBBB")
        w.addControls([text, status])
        text.setText(ku.localize(32128) + "[CR]" + url)
        w.show()
        mon, ok = xbmc.Monitor(), False
        try:
            while not w.cancelled and time.time() < code["expires"] and not mon.abortRequested():
                left = int(code["expires"] - time.time())
                status.setLabel(ku.localize(32129) % (left // 60, left % 60))
                try:
                    if tve.poll(code["code"]):
                        ok = True
                        break
                except (requests.RequestException, TveError) as exc:
                    # A dropped connection: keep waiting -- the code is still
                    # good, and the person may be mid-sign-in on their phone.
                    ku.log("sign-in poll failed, retrying: %s" % type(exc).__name__)
                if mon.waitForAbort(5):
                    break
        finally:
            w.close()
            del w
            tve.delete_code(code["code"])
            try:
                os.remove(path)
            except OSError:
                pass
        return ok


def login(api):
    """Provider picker, then the registration code, then poll until the
    browser sign-in lands (the code lasts 30 minutes)."""
    tve = get_tve(api)
    provs = tve.providers()
    if not provs:
        raise ApiError("no TV providers in Adult Swim's config")
    pick = xbmcgui.Dialog().select(ku.localize(32123), [n for _i, n in provs])
    if pick < 0:
        return
    mvpd, name = provs[pick]
    code = tve.regcode()
    url = tve.activation_url(code["code"], mvpd)
    ku.log("TV provider sign-in for %s started" % name)   # not the link: it holds the code
    ok = SignInWindow.run(tve, code, url, name)
    if ok:
        tve.mark_signed_in(name)
        ku.notify(ku.localize(32125) % name)
        refresh_after_save()


def logout(api):
    tve = get_tve(api)
    if xbmcgui.Dialog().yesno(ku.ADDON_NAME, ku.localize(32126)):
        tve.logout()
        refresh_after_save()


def shows(api):
    listed, cat = api.shows(), catalogue(api, needed=False)
    about = cat.get("about") or {}
    if cat.get("videos"):
        listed += api.unlisted_shows(cat, listed, free_only=not get_tve(api).signed_in())
    for s in listed:
        li = xbmcgui.ListItem(s["title"], offscreen=True)
        li.setArt({"poster": s["poster"], "thumb": s["poster"], "icon": s["poster"], "fanart": s["poster"]})
        tag = li.getVideoInfoTag()
        tag.setMediaType("tvshow")
        tag.setTitle(s["title"])
        tag.setTvShowTitle(s["title"])
        tag.setPlot(about.get(s["url"].rstrip("/").split("/")[-1]) or "")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="show", url=s["url"], title=s["title"]), li, True)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    end("tvshows")


def show(api, url, title, season=None):
    free_only, slug = not get_tve(api).signed_in(), url.rstrip("/").split("/")[-1]
    unlisted = "/" not in url                  # a show without a page (shows())
    cat = catalogue(api, needed=unlisted)
    eps = api.listed_episodes(cat, slug, free_only) if unlisted else api.episodes(url, free_only=free_only)
    extra = len(api.clips(cat, slug)) if cat.get("videos") and season is None else 0

    def clips_folder():
        if extra:
            folder("%s (%d)" % (ku.localize(32144), extra), url_for(action="clips", slug=slug), "DefaultVideo.png")

    if not eps and extra:                      # nothing free, but clips to watch
        clips_folder()
        end("files")
        return
    if not eps:
        ku.notify(ku.localize(32110))
        end("episodes")
        return
    seasons = sorted({e.get("seasonNumber") or 0 for e in eps}, key=lambda s: (s == 0, s))
    numbered = [s for s in seasons if s]
    if season is None and len(numbered) > 1:                 # split into season folders
        for s in seasons:
            name = ku.localize(32136) % s if s else ku.localize(32137)
            folder(name, url_for(action="show", url=url, title=title, season=s), "DefaultTVShows.png")
        clips_folder()
        end("seasons")
        return
    if season is not None:
        eps = [e for e in eps if (e.get("seasonNumber") or 0) == int(season)]
    for v in eps:
        add_video(v, title)
    clips_folder()
    end("episodes")


def recent(api):
    for v in api.newest(catalogue(api), free_only=not get_tve(api).signed_in()):
        add_video(v, v["show"], mixed=True)
    end("episodes", cache=False)


def leaving(api):
    """Episodes that go within a week, with the day they go."""
    for v in api.leaving(catalogue(api), free_only=not get_tve(api).signed_in()):
        gone = calendar.timegm(time.strptime(v["expires"][:19], "%Y-%m-%dT%H:%M:%S"))
        add_video(v, v["show"], mixed=True, note=time.strftime("%a %H:%M", time.localtime(gone)))
    end("episodes", cache=False)


def clips(api, slug=None):
    """The shows that have clips, or one show's clips."""
    cat = catalogue(api)
    if slug:
        for v in api.clips(cat, slug):
            add_video(v, v["show"])
        end("videos")
        return
    for name, sl, count, poster in api.clip_shows(cat):
        folder("%s (%d)" % (name, count), url_for(action="clips", slug=sl),
               art={"icon": poster, "thumb": poster, "fanart": poster}, plot=(cat.get("about") or {}).get(sl, ""))
    end("files")


def live(api):
    signed = get_tve(api).signed_in()
    for s in api.simulcasts():
        li = xbmcgui.ListItem(s["title"], offscreen=True)
        poster = s.get("poster") or ""
        li.setArt({"thumb": poster, "icon": poster, "poster": poster, "fanart": s.get("fanart") or poster})
        tag = li.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(s["title"])
        if not signed:
            tag.setPlot(ku.localize(32141))
        li.setProperty("IsPlayable", "true")
        li.setProperty("IsLive", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_simulcast", id=s["media_id"]), li, False)
    for s in api.live_streams():
        li = xbmcgui.ListItem(s["title"], offscreen=True)
        poster = s.get("poster") or ""
        li.setArt({"thumb": poster, "icon": poster, "fanart": poster, "poster": poster})
        tag = li.getVideoInfoTag()
        tag.setMediaType("video")
        tag.setTitle(s["title"])
        tag.setPlot(s.get("description") or "")
        li.setProperty("IsPlayable", "true")
        li.setProperty("IsLive", "true")  # no resume point, no watched mark
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play_live", id=s["stream"]), li, False)
    end("videos", cache=False)


def search_prompt(api):
    kb = xbmc.Keyboard("", ku.localize(32134))
    kb.doModal()
    term = kb.getText().strip() if kb.isConfirmed() else ""
    if term:
        search(api, term)                       # show the results in this listing
    else:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


def search(api, term):
    shows_found, videos = api.search(term)
    if not shows_found and not videos:
        ku.notify(ku.localize(32135))
    for s in shows_found:
        folder(s["title"], url_for(action="show", url=s["url"], title=s["title"]), "DefaultTVShows.png")
    for v in videos:
        add_video(v, v["show"], mixed=True)
    end("episodes")


def schedule(api):
    """What's on the Adult Swim live channel now and next (info only)."""
    rows = api.rundown()
    if not rows:
        ku.notify(ku.localize(32135))
    for p in rows:
        clock = time.strftime("%a %H:%M", time.localtime(p["start"]))
        mark = "[B]\u25b6 [/B]" if p["now"] else ""
        ep = " - %s" % p["title"] if p["title"] and p["title"] != p["show"] else ""
        label = "%s%s  %s%s" % (mark, clock, p["show"], ep)
        li = xbmcgui.ListItem(label, offscreen=True)
        tag = li.getVideoInfoTag()
        tag.setMediaType("episode")
        tag.setTitle(p["title"] or p["show"])
        tag.setTvShowTitle(p["show"])
        tag.setPlot(p["desc"])
        if p["episode"]:
            m = re.search(r"S(\d+):E(\d+)", p["episode"])
            if m:
                tag.setSeason(int(m.group(1)))
                tag.setEpisode(int(m.group(2)))
        if p["rating"]:
            tag.setMpaa(p["rating"])
        if p["year"]:
            tag.setYear(int(p["year"]))
        if p["cast"]:
            tag.setCast([xbmc.Actor(n) for n in p["cast"][:8]])
        xbmcplugin.addDirectoryItem(HANDLE, "", li, False)
    end("episodes", cache=False)


def iptv(api, what, port):
    """IPTV Manager asks for the channels or the guide. It runs on their
    schedule: no dialogs, and no answer when there is a problem."""
    if not port:
        return
    from lib import iptv as answers
    build = (lambda: answers.channels(api)) if what == "iptv_channels" else (lambda: answers.epg(api))
    try:
        answers.answer(port, build, ku.log)
    except (ApiError, OSError, ValueError, TypeError) as exc:
        ku.log_error("IPTV Manager: %s" % ku.error_text(exc))


def resolve(url, headers=None, title="", live=False, captions=""):
    hdr = "&".join("%s=%s" % (k, urllib.parse.quote(v, safe="")) for k, v in (headers or {}).items())
    li = xbmcgui.ListItem(title, path=url, offscreen=True)
    li.setMimeType("application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    if ku.get_setting_bool("use_isa", True):
        li.setProperty("inputstream", "inputstream.adaptive")
        li.setProperty("inputstream.adaptive.manifest_type", "hls")  # ignored on ISA 21+
        if hdr:
            li.setProperty("inputstream.adaptive.manifest_headers", hdr)
            li.setProperty("inputstream.adaptive.stream_headers", hdr)
    elif hdr:
        li.setPath(url + "|" + hdr)
    if live:
        li.setProperty("IsLive", "true")
    if captions:
        li.setSubtitles([captions])
    ku.log("play %s" % url.split("?")[0])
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
        progress.update(min(95, len(steps) * 14), step)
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
        # A dialog, not a folder or a play; it reads the saved state but
        # never saves it (so not through the save in the finally below).
        try:
            test_connection()
        except Exception as exc:  # noqa: BLE001
            ku.log_error("test_connection failed: %s" % ku.error_text(exc))
        return
    api = get_api()
    try:
        if action is None:
            root(api)
        elif action == "shows":
            shows(api)
        elif action == "show":
            show(api, params["url"], params.get("title", ""), params.get("season"))
        elif action == "recent":
            recent(api)
        elif action == "leaving":
            leaving(api)
        elif action == "clips":
            clips(api, params.get("slug"))
        elif action == "live":
            live(api)
        elif action == "schedule":
            schedule(api)
        elif action == "search_prompt":
            search_prompt(api)
        elif action == "search":
            search(api, params.get("q", ""))
        elif action in ("iptv_channels", "iptv_epg"):
            iptv(api, action, params.get("port"))
        elif action == "play":
            tve = get_tve(api)
            test = selftest_playing()
            try:
                url, _media, headers = api.stream(
                    params["id"], tve.token_params if tve.signed_in() and not test else None)
            except NotAuthorized:
                if not test:
                    ku.ok_dialog(ku.localize(32130) % (tve.state.get("mvpd_name") or ""))
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                return
            except (AuthRequired, NotSignedIn):
                if test:
                    # The test's play of a locked episode: refused, nothing
                    # asked, nobody signed out
                    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                    return
                if tve.signed_in():
                    # The provider's token was refused: the sign-in is gone
                    # on their side, so drop it here too, or every play
                    # would end at this same message.
                    tve.logout()
                    refresh_after_save()
                ku.ok_dialog(ku.localize(32127))
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                return
            resolve(url, headers, captions=api.captions(params["id"]) if api.sections == 1 else "")
        elif action == "login":
            login(api)
        elif action == "logout":
            logout(api)
        elif action == "play_live":
            resolve(api.live_url(params["id"]), live=True)
        elif action == "play_simulcast":
            tve = get_tve(api)
            blank = xbmcgui.ListItem(offscreen=True)
            if not tve.signed_in():
                ku.ok_dialog(ku.localize(32141))
                xbmcplugin.setResolvedUrl(HANDLE, False, blank)
                return
            try:
                url, _media, headers = api.stream_from_media(params["id"], tve.token_params, check=False)
            except NotAuthorized:
                ku.ok_dialog(ku.localize(32130) % (tve.state.get("mvpd_name") or ""))
                xbmcplugin.setResolvedUrl(HANDLE, False, blank)
                return
            except (AuthRequired, NotSignedIn):
                tve.logout()
                refresh_after_save()
                ku.ok_dialog(ku.localize(32127))
                xbmcplugin.setResolvedUrl(HANDLE, False, blank)
                return
            resolve(url, headers, live=True)
    except VideoGone as exc:
        ku.log("%s: %s" % (action, exc))
        ku.notify(ku.localize(32131))
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
    except (ApiError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %s" % (action, ku.error_text(exc)))
        ku.notify(ku.localize(32111), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_live", "play_simulcast"):
            xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
        elif action not in ("login", "logout"):
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    finally:
        save_state(api)
        if REFRESH:
            del REFRESH[:]
            xbmc.executebuiltin("Container.Refresh")


if __name__ == "__main__":
    router(sys.argv[2][1:] if len(sys.argv) > 2 else "")
