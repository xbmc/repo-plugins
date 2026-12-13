"""Adult Swim for Kodi: router and ListItem building."""

import os
import sys
import time
import urllib.parse

import requests
import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils as ku
from lib.api import AdultSwim, ApiError, AuthRequired
from lib.qr import png as qr_png, solid
from lib.tve import NotAuthorized, NotSignedIn, Tve, TveError

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE = sys.argv[0] if sys.argv else "plugin://plugin.video.aswim/"
STATE_FILE = "state.json"


def url_for(**kw):
    return BASE + "?" + urllib.parse.urlencode(kw)


def get_api():
    log = ku.log if ku.get_setting_bool("debug_log") else (lambda m: None)
    return AdultSwim(state=ku.read_json(STATE_FILE, {}) or {}, log=log)


def get_tve(api):
    return Tve(api.state, api.page_scripts, log=api.log)


def save_state(api):
    ku.write_json(STATE_FILE, api.state)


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


# -- routes ---------------------------------------------------------------

def root(api):
    tve = get_tve(api)
    folder(ku.localize(32100), url_for(action="shows"), "DefaultTVShows.png")
    folder(ku.localize(32101), url_for(action="live"), "DefaultTVShows.png")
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
                    ku.log("sign-in poll failed, retrying: %r" % (exc,))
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
    ku.log("TV provider sign-in for %s: open %s" % (name, url))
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
    for s in api.shows():
        li = xbmcgui.ListItem(s["title"], offscreen=True)
        li.setArt({"poster": s["poster"], "thumb": s["poster"], "icon": s["poster"], "fanart": s["poster"]})
        tag = li.getVideoInfoTag()
        tag.setMediaType("tvshow")
        tag.setTitle(s["title"])
        tag.setTvShowTitle(s["title"])
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="show", url=s["url"], title=s["title"]), li, True)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    end("tvshows")


def show(api, url, title):
    eps = api.episodes(url, free_only=not get_tve(api).signed_in())
    if not eps:
        ku.notify(ku.localize(32110))
    for v in eps:
        season, episode = v.get("seasonNumber") or 0, v.get("episodeNumber") or 0
        label = v.get("title") or ""
        if season and episode:
            label = "S%02dE%02d - %s" % (season, episode, label)
        li = xbmcgui.ListItem(label, offscreen=True)
        poster = v.get("poster") or ""
        li.setArt({"thumb": poster, "icon": poster, "fanart": poster})
        tag = li.getVideoInfoTag()
        tag.setMediaType("episode")
        tag.setTitle(v.get("title") or "")
        tag.setTvShowTitle(title or "")
        tag.setPlot(v.get("description") or "")
        if season:
            tag.setSeason(int(season))
        if episode:
            tag.setEpisode(int(episode))
        if v.get("duration"):
            tag.setDuration(int(float(v["duration"])))
        if v.get("tvRating"):
            tag.setMpaa(v["tvRating"])
        if v.get("firstAiring"):
            tag.setFirstAired(v["firstAiring"][:10])
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(HANDLE, url_for(action="play", id=v["id"]), li, False)
    end("episodes")


def live(api):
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


def resolve(url, headers=None, title="", live=False):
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
    ku.log("play %s" % url.split("?")[0])
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def router(paramstring):
    params = dict(urllib.parse.parse_qsl(paramstring))
    action = params.get("action")
    api = get_api()
    try:
        if action is None:
            root(api)
        elif action == "shows":
            shows(api)
        elif action == "show":
            show(api, params["url"], params.get("title", ""))
        elif action == "live":
            live(api)
        elif action == "play":
            tve = get_tve(api)
            try:
                url, _media, headers = api.stream(params["id"], tve.token_params if tve.signed_in() else None)
            except NotAuthorized:
                ku.ok_dialog(ku.localize(32130) % (tve.state.get("mvpd_name") or ""))
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                return
            except (AuthRequired, NotSignedIn):
                if tve.signed_in():
                    # The provider's token was refused: the sign-in is gone
                    # on their side, so drop it here too, or every play
                    # would end at this same message.
                    tve.logout()
                    refresh_after_save()
                ku.ok_dialog(ku.localize(32127))
                xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))
                return
            resolve(url, headers)
        elif action == "login":
            login(api)
        elif action == "logout":
            logout(api)
        elif action == "play_live":
            resolve(api.live_url(params["id"]), live=True)
    except (ApiError, Exception) as exc:  # noqa: BLE001  surface, don't crash Kodi
        ku.log_error("%s failed: %r" % (action, exc))
        ku.notify(ku.localize(32111), icon=xbmcgui.NOTIFICATION_ERROR)
        if action in ("play", "play_live"):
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
