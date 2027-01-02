"""Starz addon entry point and router."""

import os
import re
import sys
import time
from urllib.parse import urlencode, parse_qsl, quote

import requests
import xbmc
import xbmcgui
import xbmcplugin

from lib import kodiutils
from lib.auth import StarzAuth, StarzAuthError, NotReadyError
from lib.api import (StarzApi, PLAYING_FILE, LIVE_ID, LIVE_CHANNEL,
                     PARENTAL_PIN_NEEDED, PARENTAL_PIN_WRONG)
from lib.license_relay import relay_url, LICENSE_FILE, note_for_test, TEST_PLAY
from lib import account
from lib import iptv
from lib.channels import CHANNELS, NAMES, logo
from lib import programme as programme_info
from lib import qr
from lib import selftest
from lib.api import to_item

HANDLE = int(sys.argv[1])
_ADDON_PATH = kodiutils.addon().getAddonInfo("path")
ADDON_ART = {"icon": _ADDON_PATH + "/resources/icon.png",
             "fanart": _ADDON_PATH + "/resources/fanart.jpg"}
BASE_URL = sys.argv[0]

# How long to wait for an activation code to be entered, and how often to ask.
ACTIVATION_TIMEOUT_SECS = 10 * 60
ACTIVATION_POLL_SECS = 5


def L(string_id):
    return kodiutils.localize(string_id)


def url(**kwargs):
    return BASE_URL + "?" + urlencode(kwargs)


# -- profile pictures with initials ------------------------------------------

def avatar(icon_url, name):
    """A profile picture with the profile's initial on it, as the website
    shows it. Starz's avatars carry no letter (the site draws it on top);
    imgix, which serves them, draws it into the image instead: txt=...
    (endpoint check: the same avatar comes back changed with the text
    parameters). Non-imgix pictures are returned as they are."""
    if not icon_url:
        return ""
    initial = next((ch.upper() for ch in (name or "") if ch.isalnum()), "")
    if "imgix.net" not in icon_url or not initial:
        return icon_url
    return "%s%s%s" % (icon_url, "&" if "?" in icon_url else "?", urlencode({
        "w": 256, "h": 256, "fit": "crop", "txt": initial, "txt-size": 128,
        "txt-color": "FFFFFF", "txt-align": "middle,center",
        "txt-font": "Helvetica Neue,Bold"}))


# -- listing helpers -------------------------------------------------------

def add_dir(label, action, **params):
    li = xbmcgui.ListItem(label)
    # Background only: the default folder icon stays, so menus don't repeat
    # the add-on icon on every entry.
    li.setArt({"fanart": ADDON_ART["fanart"]})
    xbmcplugin.addDirectoryItem(HANDLE, url(action=action, **params), li, True)


def add_action(label, action, **params):
    """A button-like entry: not a folder and not playable, so Kodi runs the
    plugin as a script (handle -1) instead of loading a directory. Needed
    when the action then navigates with Container.Update, which Kodi drops
    while it is still loading a folder."""
    li = xbmcgui.ListItem(label)
    li.setProperty("IsPlayable", "false")
    xbmcplugin.addDirectoryItem(HANDLE, url(action=action, **params), li, False)


def _apply_info(li, item):
    tag = li.getVideoInfoTag()
    tag.setTitle(item.get("title", ""))
    tag.setPlot(item.get("plot", ""))
    try:
        if item.get("year"):
            tag.setYear(int(item["year"]))
        if item.get("duration"):
            tag.setDuration(int(item["duration"]))
        if item.get("season") is not None:
            tag.setSeason(int(item["season"]))
        if item.get("episode") is not None:
            tag.setEpisode(int(item["episode"]))
        if item.get("playcount"):
            tag.setPlaycount(int(item["playcount"]))
        if item.get("resume") and item.get("duration"):
            tag.setResumePoint(float(item["resume"]), float(item["duration"]))
    except (TypeError, ValueError):
        pass
    if item.get("mpaa"):
        tag.setMpaa(item["mpaa"])
    if item.get("genres"):
        tag.setGenres(item["genres"])
    if item.get("cast"):
        tag.setCast([xbmc.Actor(c["name"], "", c["order"])
                     for c in item["cast"]])
    if item.get("directors"):
        tag.setDirectors(item["directors"])
    if item.get("writers"):
        tag.setWriters(item["writers"])
    if item.get("studio"):
        tag.setStudios([item["studio"]])
    if item.get("trailer_id"):
        # Kodi's info dialog shows a Trailer button for this.
        tag.setTrailer(url(action="play", content_id=item["trailer_id"], trailer="1"))
    tag.setMediaType({"movie": "movie", "series": "tvshow", "season": "season",
                      "episode": "episode"}.get(item.get("type"), "video"))
    if item.get("series_title"):
        tag.setTvShowTitle(item["series_title"])
    if item.get("art"):
        li.setArt(item["art"])


# Set by the router: My List context items only make sense when signed in,
# and the ids already on the list decide Add vs Remove.
STATE = {"signed_in": False, "my_list": None, "badges": {}}


def _list_menu(item):
    if not STATE["signed_in"] or item.get("type") not in ("movie", "series"):
        return []
    mine = STATE["my_list"] or {}
    on_list = item["id"] in mine
    action, label = ("list_remove", L(32066)) if on_list else ("list_add", L(32065))
    menu = [(label, "RunPlugin(%s)" % url(action=action, content_id=item["id"]))]
    if item.get("coming_soon"):
        reminding = bool(mine.get(item["id"]))
        menu.append((L(32118) if reminding else L(32117), "RunPlugin(%s)" % url(
            action="remind", content_id=item["id"], on="0" if reminding else "1")))
    return menu


def _people_menu(item):
    """Watch trailer, Cast & crew, and If you like X (for an episode: its
    series, as the website does)."""
    if item.get("type") not in ("movie", "series", "episode"):
        return []
    trailer = []
    if item.get("trailer_id"):
        trailer = [(L(32123), "PlayMedia(%s)" % url(action="play", content_id=item["trailer_id"],
                                                     trailer="1"))]
    like_id = item["id"]
    like_title = item.get("title", "")
    if item.get("type") == "episode" and item.get("series_id"):
        like_id, like_title = item["series_id"], item.get("series_title") or like_title
    return trailer + [
        (L(32096), "Container.Update(%s)" % url(action="people", content_id=item["id"])),
        (L(32097) % like_title, "Container.Update(%s)" % url(
            action="similar", content_id=like_id, title=like_title)),
    ]


def show_people(api, content_id):
    for artist_id, name, roles in api.people(content_id):
        label = "%s  [COLOR grey]%s[/COLOR]" % (name, ", ".join(roles)) if roles else name
        add_dir(label, "artist", artist_id=artist_id)
    xbmcplugin.endOfDirectory(HANDLE)


# The website's corner tags (chunk-C-jVc5mZ.js .content-badge), pre-drawn as
# PNGs in resources/tags (gradient, rounded corners, text; Top 10 stacked)
# and blended onto the title's own image by imgix. Pinned to the commit that
# added them so the URLs never change. {badge key: (width, height)}.
TAG_IMAGES = ("https://raw.githubusercontent.com/Breezyslasher/Kodi-Addons/"
              "f452a38d6e5e02818a05e72097f17e3cfb0fbf8c/plugin.video.starz/resources/tags/")
TAG_SIZES = {"cs": [445, 91], "fr": [179, 91], "ja": [389, 91], "ls": [453, 91], "ne": [436, 91], "nm": [379, 91], "nsea": [417, 91], "nser": [386, 91], "tc": [155, 186]}


def _tagged_art(art, key):
    """The title's own Starz images with the tag for badge ``key`` in the
    corner (Top 10 top-right, the rest top-left, as on the website)."""
    tw, th = TAG_SIZES[key]
    out = dict(art)
    for kind in ("poster", "thumb", "landscape"):
        src = art.get(kind) or ""
        if not src.startswith("https://stz1.imgix.net/Web/"):
            continue
        width = re.search(r"[?&]w=(\d+)", src)
        width = int(width.group(1)) if width else 600
        # A one-line tag is about 6% of a poster's width tall (website).
        height = max(int(width * (0.06 if kind == "poster" else 0.035)), 16)
        height = height * th // 91          # Top 10 is two lines
        out[kind] = src + "&" + urlencode({
            "blend": TAG_IMAGES + key + ".png", "blend-mode": "normal",
            "blend-w": str(height * tw // th), "blend-h": str(height),
            "blend-fit": "scale", "blend-pad": "0",
            "blend-align": "top,right" if key == "tc" else "top,left"})
    return out


def add_item(item):
    label = item.get("title", "")
    extras = [item["label_extra"]] if item.get("label_extra") else []
    # Starz's badges (New Season, New Episode, Top 10, Leaving Soon...); Coming
    # Soon has its own marker below.
    keys = [k for k in item.get("badge_keys") or []
            if k in (STATE.get("badges") or {})]
    if item.get("coming_soon") and "cs" not in keys:
        keys.insert(0, "cs")   # comingSoon flag without the badge key
    drawn = next((k for k in keys if k in TAG_SIZES), None)
    tagged = bool(drawn and STATE.get("poster_tags") and item.get("art"))
    if tagged:
        # Drawn in the image's corner, as on the website; any others (rare)
        # stay in the label.
        item = dict(item, art=_tagged_art(item["art"], drawn))
        keys.remove(drawn)
    # Coming Soon has its own "(Coming soon)" marker below.
    tags = [STATE["badges"][k] for k in keys if k != "cs" and k in STATE["badges"]]
    extras += tags
    if extras:
        label = "%s  [COLOR grey]%s[/COLOR]" % (label, " · ".join(extras))
    li = xbmcgui.ListItem(label)
    _apply_info(li, item)
    menu = _list_menu(item) + _people_menu(item)
    if item.get("in_continue"):
        # Starz hides an episode by its series id (episode hide HAR: the
        # Power S1E1 entry was removed with {"ids": [21220]}, the series).
        hide_id = item["id"]
        if item.get("type") == "episode" and item.get("series_id"):
            hide_id = item["series_id"]
        menu.append((L(32070), "RunPlugin(%s)" % url(action="continue_hide",
                                                     content_id=hide_id)))
    if menu:
        li.addContextMenuItems(menu)
    if item.get("type") == "series":
        target, folder = url(action="series", series_id=item["id"]), True
    elif item.get("type") == "season":
        target, folder = url(action="season", series_id=item.get("series_id", ""),
                             season_id=item["id"]), True
    elif item.get("coming_soon"):
        if not (tagged and drawn == "cs"):   # the poster already says it
            li.setLabel("%s  [COLOR grey]%s[/COLOR]" % (li.getLabel(), L(32116)))
        target, folder = url(action="noop"), False
    else:
        li.setProperty("IsPlayable", "true")
        target, folder = url(action="play", content_id=item["id"]), False
    xbmcplugin.addDirectoryItem(HANDLE, target, li, folder)


def show_items(items, content="videos"):
    xbmcplugin.setContent(HANDLE, content)
    for item in items:
        add_item(item)
    if not items:
        add_action(L(32064), "noop")    # "No results" rather than an empty folder
    xbmcplugin.endOfDirectory(HANDLE)


def _content_for(items):
    kinds = {i.get("type") for i in items}
    if kinds == {"movie"}:
        return "movies"
    if kinds == {"series"}:
        return "tvshows"
    if kinds == {"season"}:
        return "seasons"
    if kinds == {"episode"}:
        return "episodes"
    return "videos"


# -- views -------------------------------------------------------------------

def main_menu(auth):
    if auth.signed_in:
        add_dir(L(32050), "continue")
        add_dir(L(32069), "my_list")
        if auth.profile_id:
            add_dir(L(32085), "recommended")
    else:
        add_action(L(32014), "sign_in")
    add_dir(L(32051), "page", page="HOME")
    add_dir(L(32052), "page", page="SERIES")
    add_dir(L(32053), "page", page="MOVIES")
    add_dir(L(32054), "page", page="BROWSE")
    add_dir(L(32110), "channels")
    add_dir(L(32074), "genres")
    add_dir(L(32075), "categories")
    add_action(L(32013), "search")
    if auth.signed_in:
        li = xbmcgui.ListItem(L(32062) % (auth.profile_name or "-"))
        if auth.profile_icon:
            pic = avatar(auth.profile_icon, auth.profile_name)
            li.setArt({"icon": pic, "thumb": pic, "fanart": ADDON_ART["fanart"]})
        li.setProperty("IsPlayable", "false")
        xbmcplugin.addDirectoryItem(HANDLE, url(action="profile"), li, False)
        # Manage profiles, Manage devices and Activate a TV or device live in
        # Settings > Account: one-off account tasks, not browsing.
        add_action(L(32063) % (auth.username or "-"), "sign_out")
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=False)


def show_page(api, page):
    if page == "MOVIES":
        add_dir(L(32072), "browse", source="all", type="movie", sort="az")
    elif page == "SERIES":
        add_dir(L(32073), "browse", source="all", type="series", sort="az")
    for row in api.page_rows(page):
        add_dir(row["title"], "row", row_id=row["id"])
    xbmcplugin.endOfDirectory(HANDLE)


def show_row(api, row_id):
    rows, items = api.row(row_id)
    if rows:
        for row in rows:
            add_dir(row["title"], "row", row_id=row["id"])
        xbmcplugin.endOfDirectory(HANDLE)
    else:
        show_items(items, _content_for(items))


# -- account -----------------------------------------------------------------

def do_sign_in(auth):
    """One Sign in, in the menu and in the settings: asks which way, as the
    Friendly TV add-on does, then does it."""
    way = xbmcgui.Dialog().contextmenu([L(32055), L(32056), L(32207)])
    if way == 0:
        _sign_in_password(auth)
    elif way == 1:
        _sign_in_code(auth, CodeDialog)
    elif way == 2:
        _sign_in_code(auth, QrWindow)
    else:
        return
    if auth.signed_in:
        pick_profile(auth)
        kodiutils.notify(L(32023) + (": " + auth.username if auth.username else ""))


def _sign_in_password(auth):
    username = kodiutils.input_text(L(32020), default=auth.username or "")
    if not username:
        return
    password = kodiutils.input_text(L(32021), hidden=True)
    if not password:
        return
    try:
        auth.sign_in(username, password)
    except StarzAuthError as exc:
        kodiutils.log_error("Sign-in failed: %s" % exc)
        kodiutils.ok_dialog("%s\n\n%s" % (L(32024), exc))


class CodeDialog(object):
    """Device Code: the code to type in, in Kodi's own progress dialog."""

    def __init__(self, code, link):
        self.text = L(32057) % (link, code)
        self.dialog = xbmcgui.DialogProgress()
        self.dialog.create(L(32056), self.text)

    def update(self, left, lifetime):
        self.dialog.update(int(100 * left / lifetime), self.text)

    def given_up(self):
        return self.dialog.iscanceled()

    def done(self):
        self.dialog.close()


class QrWindow(xbmcgui.WindowDialog):
    """QR Code: a card with the picture to scan, over whatever Kodi is showing.
    Back gives up. Laid out on 1280x720, which Kodi scales to the real screen.

    The picture is starz.com/activate/<code>: the website's own route, which
    opens its sign-in page with the code already taken (email, Google, Apple
    or a TV provider)."""

    BACK = (9, 10, 92)      # parent folder, previous menu, back

    def __init__(self, code, link):
        super(QrWindow, self).__init__()
        self.cancelled = False
        # A new name each time: Kodi keeps showing a picture it has cached
        self.picture = os.path.join(kodiutils.profile_dir(),
                                    "signin_%d.png" % int(time.time() * 1000))
        qr.png("%s/%s" % (link.rstrip("/"), code), self.picture)
        # One white square, stretched and tinted, is every plain shape here.
        white = "special://home/addons/%s/resources/media/white.png" % kodiutils.ADDON_ID

        def box(left, top, width, height, color):
            return xbmcgui.ControlImage(left, top, width, height, white,
                                        colorDiffuse=color)

        def line(top, height, text, color):
            # 2 centres it across, 4 down.
            return xbmcgui.ControlLabel(390, top, 500, height, text, font="font13",
                                        textColor=color, alignment=2 | 4)
        self.clock = line(608, 42, "", "FFBBBBBB")
        self.addControls([
            box(0, 0, 1280, 720, "99000000"),
            box(390, 60, 500, 600, "FF082125"),
            box(390, 60, 500, 58, "FF2DBFC4"),
            line(60, 58, L(32208), "FF082125"),
            xbmcgui.ControlImage(405, 133, 470, 470, self.picture),
            self.clock])
        self.show()

    def onAction(self, action):
        if action.getId() in self.BACK:
            self.cancelled = True

    def update(self, left, lifetime):
        self.clock.setLabel(L(32209) % ("%d:%02d" % divmod(int(left), 60)))

    def given_up(self):
        return self.cancelled

    def done(self):
        self.close()
        try:
            os.remove(self.picture)
        except OSError:
            pass


def _wait_for_code(auth, screen):
    """Show a new code until it is used. True, False if given up, None if it
    ran out. On a monotonic clock: a box sets its time in its first minutes."""
    monitor, shown = xbmc.Monitor(), screen(*auth.activation_code())
    started = time.monotonic()
    poll_at = started + ACTIVATION_POLL_SECS
    try:
        while True:
            left = ACTIVATION_TIMEOUT_SECS - (time.monotonic() - started)
            if left <= 0:
                return None
            shown.update(left, ACTIVATION_TIMEOUT_SECS)
            if monitor.waitForAbort(0.5) or shown.given_up():
                return False
            if time.monotonic() >= poll_at:
                try:
                    if auth.poll_activation():
                        return True
                except requests.RequestException as exc:
                    # A dropped connection: the code is still good, ask again
                    kodiutils.log("Activation poll: %s" % type(exc).__name__)
                poll_at = time.monotonic() + ACTIVATION_POLL_SECS
    finally:
        shown.done()


def _sign_in_code(auth, screen):
    """Sign in with a code, typed in at starz.com/activate or scanned."""
    try:
        while _wait_for_code(auth, screen) is None:
            if not xbmcgui.Dialog().yesno(kodiutils.ADDON_NAME, L(32058)):
                return
    except StarzAuthError as exc:
        kodiutils.ok_dialog("%s\n\n%s" % (L(32024), exc))


def pick_profile(auth):
    try:
        profiles = auth.profiles()
    except StarzAuthError as exc:
        kodiutils.log_error("Profiles: %s" % exc)
        return
    if not profiles:
        return
    if len(profiles) == 1:
        index = 0
    else:
        entries = []
        for p in profiles:
            li = xbmcgui.ListItem(p.get("name", "?"), L(32130) if p.get("isAdmin") else "")
            icon = avatar((p.get("profileIcon") or {}).get("iconUrl"), p.get("name"))
            if icon:
                li.setArt({"icon": icon, "thumb": icon})
            entries.append(li)
        current = [i for i, p in enumerate(profiles) if p.get("id") == auth.profile_id]
        index = xbmcgui.Dialog().select(L(32059), entries, useDetails=True,
                                        preselect=current[0] if current else -1)
        if index < 0:
            return
    try:
        auth.select_profile(profiles[index])
    except StarzAuthError as exc:
        kodiutils.log_error("Profile select: %s" % exc)


def do_sign_out(auth):
    if xbmcgui.Dialog().yesno(kodiutils.ADDON_NAME, L(32030)):
        auth.sign_out()


def do_search(api, query=None):
    """Results live at a URL that carries the query, so a refresh (after
    My List or Remind me) reloads them instead of asking again."""
    if not query:
        # A button (handle -1): ask, then open the results at their own URL.
        query = kodiutils.input_text(L(32026))
        if HANDLE >= 0:
            xbmcplugin.endOfDirectory(HANDLE, succeeded=False, cacheToDisc=False)
        if query and query.strip():
            xbmc.executebuiltin("Container.Update(%s)" % url(action="search", query=query.strip()))
        return
    items = api.search(query)
    if not items:
        kodiutils.notify(L(32064))
    show_items(items, _content_for(items))


def do_series(api, series_id):
    """Seasons, or straight to the episodes when there is only one."""
    series, seasons = api.seasons(series_id)
    if (series.get("previews") or series.get("spots")
            or any(s.get("bonusMaterials") for s in series.get("childContent") or [])):
        add_dir(L(32124), "extras", series_id=series_id)
    add_dir(L(32096), "people", content_id=series_id)
    add_dir(L(32097) % series.get("title", ""), "similar", content_id=series_id,
            title=series.get("title", ""))
    if len(seasons) == 1:
        show_items(api.episodes(series_id, seasons[0]["id"]), "episodes")
    else:
        show_items(seasons, "seasons")


SORT_LABELS = {"az": 32076, "popular": 32077, "year": 32078, "": 32093}
TYPE_LABELS = {"": 32092, "movie": 32053, "series": 32052}
DECADE_LABELS = {"2020": "2020s", "2010": "2010s", "2000": "2000s",
                 "1990": "1990s", "1980": "1980s", "1970": "1970s",
                 "1960": "1960s", "pre1960": "< 1960s"}
RUNTIME_LABELS = {"lt20": "< 20 mins", "20-40": "20 - 40 mins",
                  "40-60": "40 - 60 mins", "gt60": "> 60 mins"}

# Browse state lives in the URL, so Back and favourites keep a filtered list:
# source (all | recommended), type, years, runtime, genre (comma lists), sort.
BROWSE_KEYS = ("source", "type", "years", "runtime", "genre", "sort")


def _csv(value):
    return [v for v in (value or "").split(",") if v]


def _state(params):
    return {k: params.get(k, "") for k in BROWSE_KEYS}


def _filters_summary(st):
    parts = [L(TYPE_LABELS.get(st["type"], 32092))]
    if _csv(st["years"]):
        parts.append(", ".join(DECADE_LABELS.get(d, d) for d in _csv(st["years"])))
    if _csv(st["runtime"]):
        parts.append(", ".join(RUNTIME_LABELS.get(r, r) for r in _csv(st["runtime"])))
    if _csv(st["genre"]):
        parts.append(", ".join(_csv(st["genre"])))
    return " · ".join(parts)


def show_browse(api, st):
    """A full list (whole catalogue or recommendations) with the website's
    view-all controls: a Sort entry and a separate Filters entry."""
    add_action(L(32094) % L(SORT_LABELS.get(st["sort"], 32093)), "pick_sort", **st)
    add_action(L(32095) % _filters_summary(st), "pick_filters", **st)
    items = api.browse(st["source"] or "all", st["type"] or None,
                       _csv(st["years"]), _csv(st["runtime"]), _csv(st["genre"]),
                       st["sort"])
    show_items(items, _content_for(items))


def _go(st):
    if HANDLE >= 0:
        # Opened as a folder (e.g. from a list cached by an older build).
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
    xbmc.executebuiltin("Container.Update(%s,replace)" % url(action="browse", **st))


def do_pick_sort(st):
    sorts = list(StarzApi.SORTS)
    if st["source"] == "recommended":
        sorts = [""] + sorts          # Starz's own order
    i = xbmcgui.Dialog().select(L(32084), [L(SORT_LABELS[x]) for x in sorts],
                                preselect=sorts.index(st["sort"]) if st["sort"] in sorts else 0)
    if i >= 0:
        st["sort"] = sorts[i]
        _go(st)
    elif HANDLE >= 0:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


def _multi(heading, keys, labels, chosen):
    """Checkbox picker. Nothing or everything ticked means no filter, as
    the website's all-ticked default does."""
    pre = [i for i, k in enumerate(keys) if k in chosen] or list(range(len(keys)))
    picked = xbmcgui.Dialog().multiselect(heading, labels, preselect=pre)
    if picked is None:
        return chosen
    if not picked or len(picked) == len(keys):
        return []
    return [keys[i] for i in picked]


def do_pick_filters(api, st):
    """The website's Filters panel: Show, Release Year, Run Time (plus
    Genre), then Reset / Apply. Back cancels without changing anything."""
    st = dict(st)
    years, runtime, genre = _csv(st["years"]), _csv(st["runtime"]), _csv(st["genre"])
    dialog = xbmcgui.Dialog()
    while True:
        all_label = L(32092)
        entries = [
            "%s: %s" % (L(32082), L(TYPE_LABELS.get(st["type"], 32092))),
            "%s: %s" % (L(32088), ", ".join(DECADE_LABELS[d] for d in years) or all_label),
            "%s: %s" % (L(32089), ", ".join(RUNTIME_LABELS[r] for r in runtime) or all_label),
            "%s: %s" % (L(32083), ", ".join(genre) or all_label),
            "[B]%s[/B]" % L(32090),
            "[B]%s[/B]" % L(32091),
        ]
        choice = dialog.select(L(32087), entries)
        if choice < 0:
            if HANDLE >= 0:
                xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
            return
        if choice == 0:
            kinds = ["", "movie", "series"]
            i = dialog.select(L(32082), [L(TYPE_LABELS[k]) for k in kinds],
                              preselect=kinds.index(st["type"]) if st["type"] in kinds else 0)
            if i >= 0:
                st["type"] = kinds[i]
        elif choice == 1:
            keys = list(StarzApi.DECADES)
            years = _multi(L(32088), keys, [DECADE_LABELS[k] for k in keys], years)
        elif choice == 2:
            keys = list(StarzApi.RUNTIMES)
            runtime = _multi(L(32089), keys, [RUNTIME_LABELS[k] for k in keys], runtime)
        elif choice == 3:
            gcs = api.genres(st["type"] or None)
            keys = [g for g, _ in gcs]
            genre = _multi(L(32083), keys, ["%s (%d)" % gc for gc in gcs], genre)
        elif choice == 4:
            st["type"], years, runtime, genre = "", [], [], []
        else:
            st.update(years=",".join(years), runtime=",".join(runtime),
                      genre=",".join(genre))
            _go(st)
            return


def show_genres(api):
    for genre, count in api.genres():
        add_dir("%s (%d)" % (genre, count), "browse", source="all", genre=genre,
                sort="az")
    xbmcplugin.endOfDirectory(HANDLE)


def do_list_change(api, content_id, add):
    if add:
        api.add_to_list(content_id)
        kodiutils.notify(L(32067))
    else:
        api.remove_from_list(content_id)
        kodiutils.notify(L(32068))
    xbmc.executebuiltin("Container.Refresh")


# -- playback ------------------------------------------------------------

def ensure_widevine():
    """Use inputstreamhelper to install/verify the Widevine CDM if available."""
    try:
        import inputstreamhelper  # noqa: provided by script.module.inputstreamhelper
        helper = inputstreamhelper.Helper("mpd", drm="com.widevine.alpha")
        return helper.check_inputstream()
    except ImportError:
        return True
    except Exception as exc:
        kodiutils.log_error("inputstreamhelper error: %s" % exc)
        return False


def _header_string(headers):
    """name=value&name=value with values URL-quoted, as ISA expects in the
    request-headers part of license_key and in stream_headers."""
    return "&".join("%s=%s" % (k, quote(str(v), safe=""))
                    for k, v in (headers or {}).items())


def build_isa_listitem(playback):
    """A ListItem that plays a DASH/HLS + Widevine stream through ISA.

    ISA's 4-part license_key (url|headers|body|response) with R{SSM}: the raw
    challenge goes out, the raw licence comes back. The URL is the service's
    localhost licence relay (lib/license_relay.py) when it is running, so the
    long percent-encoded token never passes through Kodi's URL handling;
    otherwise the direct Starz URL.
    """
    li = xbmcgui.ListItem(path=playback["manifest_url"])
    li.setProperty("inputstream", "inputstream.adaptive")
    # No manifest_type: ISA 21 (our minimum) detects it and warns that the
    # property is deprecated; the MIME type below covers detection.
    li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
    relay = relay_url()
    if relay:
        kodiutils.write_json(LICENSE_FILE, {
            "url": playback["license_url"],
            "headers": playback.get("license_headers") or {}})
        license_key = "%s||R{SSM}|" % relay
    else:
        kodiutils.log("Licence relay not running; licensing directly")
        license_key = "%s|%s|R{SSM}|" % (
            playback["license_url"], _header_string(playback.get("license_headers")))
    li.setProperty("inputstream.adaptive.license_key", license_key)
    if playback.get("stream_headers"):
        li.setProperty("inputstream.adaptive.stream_headers",
                       _header_string(playback["stream_headers"]))
    if playback.get("subtitles"):
        li.setSubtitles(playback["subtitles"])
    li.setMimeType("application/dash+xml"
                   if playback.get("manifest_type", "mpd") == "mpd"
                   else "application/vnd.apple.mpegurl")
    li.setContentLookup(False)
    return li


DEVICE_LIMIT = 1305   # Starz errorCode: "The device limit is reached"


def do_manage_devices(api, auth):
    """Checklist of the account's devices; the ticked ones are logged out.
    This Kodi is shown but not offered, so it cannot sign itself out here.
    Returns True if any device was logged out."""
    devices = api.devices()
    if not devices:
        kodiutils.ok_dialog(L(32101))
        return False
    mine = auth.device_id
    others = [d for d in devices if d.get("deviceId") != mine]
    labels = []
    for d in others:
        where = ", ".join(x for x in (d.get("city"), d.get("countryRegion")) if x)
        labels.append("%s  [COLOR grey]%s · %s %s[/COLOR]" % (
            d.get("name") or d.get("type") or "?", where, L(32102),
            (d.get("lastAccess") or "")[:10]))
    heading = L(32100) % len(devices)
    picked = xbmcgui.Dialog().multiselect(heading, labels)
    if not picked:
        return False
    if not xbmcgui.Dialog().yesno(kodiutils.ADDON_NAME, L(32103) % len(picked)):
        return False
    api.logout_devices([others[i]["deviceId"] for i in picked])
    kodiutils.notify(L(32104) % len(picked))
    return True


def _apply_play_info(li, api, content_id):
    try:
        item = to_item(api.title_detail(content_id))
    except Exception as exc:
        kodiutils.log_error("Title details for %s: %s" % (content_id, exc))
        return
    if item:
        item = dict(item, resume=None, playcount=None, trailer_id=None)
        li.setLabel(item.get("title", ""))
        _apply_info(li, item)


MAX_PROFILES = 5            # Starz's limit per account
MAX_PROFILES_ERROR = 2006   # POST User/profiles: "Maximum profiles exceeded"

# The PIN, once accepted, is kept for the rest of this Kodi session (in
# memory, like the website's sessionStorage "playBack"/"pinCode"), so the
# next episode does not ask again.
PIN_PROPERTY = "plugin.video.starz.pin"


def _playback_with_pin(api, content_id):
    """api.playback, asking for the account PIN when the title is above the
    profile's parental limits (Play 403 errorCode 1501), as the website
    does; a wrong PIN (1500) asks again, up to three times."""
    home = xbmcgui.Window(10000)
    pin = home.getProperty(PIN_PROPERTY) or None
    for _ in range(4):
        try:
            playback = api.playback(content_id, kodiutils.subtitle_languages(), pin=pin)
        except StarzAuthError as exc:
            if exc.code not in (PARENTAL_PIN_NEEDED, PARENTAL_PIN_WRONG):
                raise
            if pin:
                home.clearProperty(PIN_PROPERTY)
                if exc.code == PARENTAL_PIN_WRONG:
                    kodiutils.notify(L(32153))
            pin = xbmcgui.Dialog().numeric(0, L(32176), bHiddenInput=True)
            if not pin:
                raise StarzAuthError(L(32177), code=exc.code)
            continue
        if pin:
            home.setProperty(PIN_PROPERTY, pin)
        return playback
    raise StarzAuthError(L(32153), code=PARENTAL_PIN_WRONG)


def do_play(api, content_id, auth=None, seek_to=None, programme=None, channel=None):
    if not ensure_widevine():
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        try:
            playback = _playback_with_pin(api, content_id)
        except StarzAuthError as exc:
            # At the device limit, offer to free a slot here instead of a
            # dead end, then try once more.
            if exc.code != DEVICE_LIMIT or auth is None or not xbmcgui.Dialog().yesno(
                    kodiutils.ADDON_NAME, "%s\n\n%s" % (exc, L(32105))):
                raise
            if not do_manage_devices(api, auth):
                raise
            playback = _playback_with_pin(api, content_id)
    except Exception as exc:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        if getattr(exc, "code", None) not in (DEVICE_LIMIT, PARENTAL_PIN_NEEDED,
                                              PARENTAL_PIN_WRONG):
            # Say why, when Starz's account checks know: location or access.
            problem = api.access_problem()
            if problem:
                kodiutils.log_error("Playback refused: %s (%s)" % (problem, exc))
                kind, _, detail = problem.partition(":")
                raise StarzAuthError({"proxy": L(32134), "country": L(32135) % detail,
                                      "message": detail,
                                      "access": L(32136) % detail}.get(kind, problem))
        raise
    # Hand the play session to service.py, which reports progress and the
    # final position to Starz (Play/update, Play/stop) once this process ends.
    kodiutils.write_json(PLAYING_FILE, {
        "content_id": str(content_id), "session_id": playback.get("session_id"),
        "keep_alive": playback.get("keep_alive"),
        "manifest_url": playback["manifest_url"], "seek_to": seek_to,
        "live": bool(playback.get("live")), "report_id": playback.get("report_id")})
    li = build_isa_listitem(playback)
    if programme:
        # Played from a channel: show what is on, not just "On now".
        programme_info.apply(li, programme, NAMES.get(channel, ""))
    elif not playback.get("live"):
        # Up Next, autoplay and the TV guide play a bare URL, which gives Kodi
        # no title, plot or artwork: fill them in from the title's details.
        _apply_play_info(li, api, content_id)
    if playback.get("live") and channel:
        # The service follows the schedule and updates this info when the
        # next programme starts.
        info = kodiutils.read_json(PLAYING_FILE, default={}) or {}
        info.update(channel=channel, programme_end=(programme or {}).get("endMs"))
        kodiutils.write_json(PLAYING_FILE, info)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def do_test_play(api, content_id):
    """Settings -> Test connection's play: the same stream as do_play, but
    with no dialogs (no device-limit or PIN prompt: the PIN is only used if
    already given this session), no title info, and a session the service
    closes at 0 without reporting progress. Failures go to the test through
    a home-window property (codes only), not to the screen."""
    try:
        if not ensure_widevine():
            raise NotReadyError("Widevine is not installed")
        pin = xbmcgui.Window(10000).getProperty(PIN_PROPERTY) or None
        playback = api.playback(content_id, kodiutils.subtitle_languages(), pin=pin)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == PARENTAL_PIN_NEEDED:
            detail = "parental PIN needed"
        elif code == DEVICE_LIMIT:
            detail = "device limit reached (code %d)" % DEVICE_LIMIT
        else:
            detail = selftest.reason(exc)
        kodiutils.log_error("Test play of %s: %s" % (content_id, exc))
        note_for_test(TEST_PLAY, False, detail)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    kodiutils.write_json(PLAYING_FILE, {
        "content_id": str(content_id), "session_id": playback.get("session_id"),
        "keep_alive": playback.get("keep_alive"),
        "manifest_url": playback["manifest_url"], "seek_to": None,
        "live": False, "report_id": playback.get("report_id"), "selftest": True})
    li = build_isa_listitem(playback)
    li.getVideoInfoTag().setMediaType("movie")   # Kodi 22 refuses an untyped item
    note_for_test(TEST_PLAY, True, "stream resolved")
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


# -- profiles ------------------------------------------------------------------

def show_profiles(api, auth):
    """Manage profiles as a dialog, so it also opens from Settings (Kodi
    will not switch windows while the Settings dialog is open). Lists each
    profile with its picture, then Add profile; returns when cancelled."""
    while True:
        profiles = auth.profiles()
        items = []
        for p in profiles:
            li = xbmcgui.ListItem(p.get("name", "?"))
            if p.get("id") == auth.profile_id:
                li.setLabel2(L(32140))
            elif p.get("isAdmin"):
                li.setLabel2(L(32130))
            icon = avatar((p.get("profileIcon") or {}).get("iconUrl"), p.get("name"))
            if icon:
                li.setArt({"icon": icon, "thumb": icon})
            items.append(li)
        # Starz allows MAX_PROFILES (User/profiles answers 409 errorCode
        # 2006 "Maximum profiles exceeded" beyond it).
        full = len(profiles) >= MAX_PROFILES
        items.append(xbmcgui.ListItem(L(32178) % MAX_PROFILES if full else L(32141)))
        i = xbmcgui.Dialog().select(L(32158), items, useDetails=True)
        if i < 0:
            return
        if i == len(profiles):
            if full:
                kodiutils.ok_dialog(L(32179) % MAX_PROFILES)
            else:
                do_profile_add(api)
        else:
            do_profile_menu(api, auth, profiles[i].get("id"))


def _pick_icon(api, heading):
    icons = [i.get("iconUrl") for i in api.profile_icons() if i.get("iconUrl")]
    if not icons:
        return ""
    entries = []
    for n, icon in enumerate(icons, 1):
        li = xbmcgui.ListItem("%s %d" % (L(32142), n))
        li.setArt({"icon": icon, "thumb": icon})
        entries.append(li)
    i = xbmcgui.Dialog().select(heading, entries, useDetails=True)
    return icons[i] if i >= 0 else None


def do_profile_add(api):
    name = kodiutils.input_text(L(32143))
    if not name:
        return
    icon = _pick_icon(api, L(32144))
    if icon is None:
        return
    try:
        api.create_profile(name.strip(), icon)
    except StarzAuthError as exc:
        if exc.code != MAX_PROFILES_ERROR:
            raise
        kodiutils.ok_dialog(L(32179) % MAX_PROFILES)
        return
    kodiutils.notify(L(32145) % name.strip())
    xbmc.executebuiltin("Container.Refresh")


def do_profile_menu(api, auth, profile_id):
    profiles = {p["id"]: p for p in auth.profiles()}
    p = profiles.get(profile_id)
    if not p:
        return
    options = [(L(32146), "switch"), (L(32160), "rename"), (L(32161), "picture"),
               (L(32147), "parental")]
    if not p.get("isAdmin"):
        options.append((L(32148), "delete"))   # the account owner's stays
    i = xbmcgui.Dialog().select(p.get("name", ""), [o[0] for o in options])
    if i < 0:
        return
    what = options[i][1]
    if what == "switch":
        auth.select_profile(p)
        kodiutils.notify(L(32149) % p.get("name", ""))
        xbmc.executebuiltin("Container.Refresh")
    elif what in ("rename", "picture"):
        if what == "rename":
            name = kodiutils.input_text(L(32143))
            if not name or not name.strip():
                return
            updated = api.update_profile(p, name=name.strip())
        else:
            icon = _pick_icon(api, L(32144))
            if not icon:
                return
            updated = api.update_profile(p, icon_url=icon)
        if profile_id == auth.profile_id and updated:
            auth.select_profile(updated)   # keeps the menu's name and picture current
        kodiutils.notify(L(32162) % (updated or p).get("name", ""))
        xbmc.executebuiltin("Container.Refresh")
    elif what == "delete":
        if xbmcgui.Dialog().yesno(kodiutils.ADDON_NAME, L(32150) % p.get("name", "")):
            api.delete_profile(profile_id)
            kodiutils.notify(L(32151) % p.get("name", ""))
            if profile_id == auth.profile_id:
                # Don't stay on a profile that no longer exists: Starz
                # applies no limits to it. Move to the account owner's.
                owner = next((x for x in profiles.values() if x.get("isAdmin")), None)
                if owner:
                    auth.select_profile(owner)
                    kodiutils.notify(L(32149) % owner.get("name", ""))
            xbmc.executebuiltin("Container.Refresh")
    else:
        # Starz only takes parental-control changes from the account owner's
        # profile (the website shows them only then); otherwise 403, code 0.
        current = profiles.get(auth.profile_id) or {}
        if not current.get("isAdmin"):
            owner = next((x for x in profiles.values() if x.get("isAdmin")), None)
            if not owner or not xbmcgui.Dialog().yesno(
                    kodiutils.ADDON_NAME, L(32167) % owner.get("name", "")):
                return
            auth.select_profile(owner)
            kodiutils.notify(L(32149) % owner.get("name", ""))
        do_parental(api, p)


def do_parental(api, profile):
    """The website's rating slider: the most a profile may watch, separately
    for TV and for movies, saved with the account PIN. As on the website, an
    account without a PIN creates one first; an existing PIN is checked by
    the save (403 = wrong PIN, so it asks again)."""
    try:
        has_pin = api.has_pin()
    except StarzAuthError:
        has_pin = True
    pin = None
    if not has_pin:
        pin = _new_pin()
        if not pin:
            return
        try:
            api.create_pin(pin)
        except StarzAuthError as exc:
            kodiutils.ok_dialog("%s\n\n%s" % (L(32024), exc))
            return
    controls = api.parental_controls(profile["id"])
    limits = {}
    for kind, heading in (("TV", L(32154)), ("MPAA", L(32155))):
        ratings = [c["rating"] for c in controls if c.get("type") == kind]
        if not ratings:
            continue
        allowed = [c["rating"] for c in controls if c.get("type") == kind and c.get("enabled")]
        # The top rating means no limit, as on the website.
        names = ratings[:-1] + ["%s  [COLOR grey]%s[/COLOR]" % (ratings[-1], L(32156))]
        i = xbmcgui.Dialog().select(heading % profile.get("name", ""), names,
                                    preselect=max(len(allowed) - 1, 0))
        if i < 0:
            return
        limits[kind] = ratings[i]
    for _ in range(3):
        if not pin:
            pin = xbmcgui.Dialog().numeric(0, L(32152), bHiddenInput=True)
            if not pin:
                return
        try:
            api.set_parental_limits(profile["id"], pin, controls, limits)
        except StarzAuthError as exc:
            if getattr(exc, "status", None) == 403 and exc.code == 1500:
                kodiutils.ok_dialog(L(32153))   # "Specified PIN is not correct"
                pin = None
                continue
            raise
        kodiutils.notify(L(32157) % profile.get("name", ""))
        return


def _new_pin():
    """Ask for a new 4-digit PIN twice; None if cancelled or mismatched."""
    first = xbmcgui.Dialog().numeric(0, L(32163), bHiddenInput=True)
    if not first:
        return None
    if len(first) != 4:
        kodiutils.ok_dialog(L(32165))
        return None
    if xbmcgui.Dialog().numeric(0, L(32164), bHiddenInput=True) != first:
        kodiutils.ok_dialog(L(32166))
        return None
    return first


# -- TV schedule -------------------------------------------------------------

def _clock(ms):
    fmt = (xbmc.getRegion("time") or "%H:%M").replace(":%S", "")
    return time.strftime(fmt, time.localtime(ms / 1000.0)).lstrip("0")


def show_channels():
    for code, name, group in CHANNELS:
        # The one channel Starz streams live (STZ1); the rest tune in on demand.
        li = xbmcgui.ListItem(name if code != LIVE_CHANNEL
                              else "%s  [COLOR grey]%s[/COLOR]" % (name, L(32171)))
        icon = logo(_ADDON_PATH, code)
        li.setArt({"icon": icon, "thumb": icon, "fanart": ADDON_ART["fanart"]})
        li.getVideoInfoTag().setPlot(group)
        xbmcplugin.addDirectoryItem(HANDLE, url(action="channel", code=code), li, True)
    xbmcplugin.endOfDirectory(HANDLE)


def show_channel(api, code, day):
    """A channel's line-up for one local day; today starts with On now."""
    day = int(day or 0)
    start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)) + day * 86400
    lo, hi, now = start * 1000, (start + 86400) * 1000, time.time() * 1000
    icon = logo(_ADDON_PATH, code)
    xbmcplugin.setPluginCategory(HANDLE, NAMES.get(code, code))
    elements = [e for e in api.schedule(code, day)
                if e.get("endMs", 0) > lo and e.get("startMs", 0) < hi]
    if day == 0:
        current = [e for e in elements if e.get("startMs", 0) <= now < e.get("endMs", 0)]
        if current:
            li = xbmcgui.ListItem(L(32111) % current[0].get("title", ""))
            li.setArt({"icon": icon, "thumb": icon})
            li.setProperty("IsPlayable", "true")
            xbmcplugin.addDirectoryItem(HANDLE, url(action="live", channel=code), li, False)
        add_dir(L(32112), "channel", code=code, day=1)
    for el in elements:
        content = dict(el)
        content["runtime"] = (el["endMs"] - el["startMs"]) // 1000
        item = to_item(content) or {"id": str(el.get("contentId")), "type": "movie"}
        item["title"] = el.get("title", "")
        label = "%s  %s" % (_clock(el["startMs"]), el.get("title", ""))
        if el.get("startMs", 0) <= now < el.get("endMs", 0):
            label = "[B]%s[/B]" % label
        li = xbmcgui.ListItem(label)
        _apply_info(li, item)
        if el.get("availableOnOtt") and el.get("contentId"):
            li.setProperty("IsPlayable", "true")
            target = url(action="play", content_id=el["contentId"])
        else:
            li.setLabel("[COLOR grey]%s[/COLOR]" % label)
            target = url(action="noop")
        xbmcplugin.addDirectoryItem(HANDLE, target, li, False)
    xbmcplugin.setContent(HANDLE, "videos")
    xbmcplugin.endOfDirectory(HANDLE)


def do_live(api, code, auth):
    """Tune in: play what the channel is showing now, from where it is.
    Starz has no live streams; this is the scheduled title on demand."""
    if code == LIVE_CHANNEL:
        # STARZ has a real live stream: play that, not the title on demand.
        kodiutils.log("Playing the STARZ live stream")
        try:
            now = api.on_now(code)
        except Exception as exc:
            kodiutils.log_error("Schedule for %s: %s" % (code, exc))
            now = None
        do_play(api, LIVE_ID, auth, programme=now, channel=code)
        return
    el = api.on_now(code)
    if not el or not el.get("availableOnOtt"):
        kodiutils.notify(L(32113))
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    offset = max(0, int(time.time() - el["startMs"] / 1000.0))
    kodiutils.log("Tuning in to %s: %s at %ds" % (code, el.get("title"), offset))
    do_play(api, el["contentId"], auth, seek_to=offset if offset > 30 else None,
            programme=el, channel=code)


# -- router --------------------------------------------------------------

def _after_account_action(auth):
    """Finish an account action however it was started.

    From the main menu it is opened as a folder (a real handle), so Kodi waits
    for a listing: give it the refreshed main menu, or it logs "Error getting
    plugin://...". From Settings it runs via RunPlugin (handle -1), where there
    is no listing to end; refresh whatever is showing instead.
    """
    if HANDLE >= 0:
        main_menu(auth)
    else:
        xbmc.executebuiltin("Container.Refresh")


def show_account(auth, api):
    """Settings -> Account and subscription. On screen only, never logged"""
    user, details = api.account()
    try:
        devices = len(api.devices())
    except (StarzAuthError, requests.RequestException):
        devices = None                  # the plan is still worth showing
    rows = account.lines(user, details, auth.username, devices, L,
                         xbmc.getRegion("dateshort") or "%Y-%m-%d")
    text = "\n".join("[B]%s:[/B] %s" % row for row in rows)
    xbmcgui.Dialog().textviewer(L(32183), text or L(32064))


def test_connection(auth, api):
    """Settings -> Test connection: checks the addon here, shows a report without private data"""
    name = L(32180)
    with_stream = False
    if auth.signed_in:
        # Getting a stream address opens a play session on Starz (it can count
        # as one of the account's streams for a moment): only when chosen.
        with_stream = xbmcgui.Dialog().yesno(name, L(32182))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 7), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, auth, api, with_stream)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    kodiutils.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def router(paramstring):
    params = dict(parse_qsl(paramstring))
    action = params.get("action")

    auth = StarzAuth()
    api = StarzApi(auth)
    STATE["signed_in"] = auth.signed_in
    if action in ("row", "page", "search", "my_list", "all", "browse", "recommended",
                  "artist", "similar", "continue"):
        STATE["badges"] = api.badge_labels()
        STATE["poster_tags"] = kodiutils.get_setting_bool("poster_tags", True)
    if auth.signed_in and action in ("row", "series", "search", "my_list", "all",
                                     "recommended", "browse", "artist", "similar"):
        STATE["my_list"] = api.my_list_ids()

    try:
        if action == "sign_in":
            do_sign_in(auth)
            _after_account_action(auth)
        elif action == "profile":
            pick_profile(auth)
            _after_account_action(auth)
        elif action == "sign_out":
            do_sign_out(auth)
            _after_account_action(auth)
        elif action == "continue":
            items = api.continue_watching()
            for item in items:
                item["in_continue"] = True
            show_items(items, _content_for(items))
        elif action == "continue_hide":
            api.hide_from_continue(params.get("content_id"))
            kodiutils.notify(L(32071))
            xbmc.executebuiltin("Container.Refresh")
        elif action == "page":
            show_page(api, params.get("page", "HOME"))
        elif action == "browse":
            show_browse(api, _state(params))
        elif action == "all":            # links from earlier builds
            st = _state(params)
            st["source"] = "all"
            show_browse(api, st)
        elif action == "recommended":
            st = _state(params)
            st["source"] = "recommended"
            show_browse(api, st)
        elif action == "pick_sort":
            do_pick_sort(_state(params))
        elif action in ("pick_filters", "filter"):
            do_pick_filters(api, _state(params))
        elif action == "people":
            show_people(api, params.get("content_id"))
        elif action == "artist":
            name, items = api.artist(params.get("artist_id"))
            xbmcplugin.setPluginCategory(HANDLE, name)
            show_items(items, _content_for(items))
        elif action == "similar":
            xbmcplugin.setPluginCategory(HANDLE, L(32097) % params.get("title", ""))
            items = api.similar(params.get("content_id"))
            show_items(items, _content_for(items))
        elif action == "profiles":
            show_profiles(api, auth)
            if HANDLE >= 0:
                xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        elif action == "profile_add":
            do_profile_add(api)
        elif action == "profile_menu":
            do_profile_menu(api, auth, params.get("profile_id"))
        elif action == "activate_device":
            code = kodiutils.input_text(L(32132))
            if code:
                # The website asks for the password again here too.
                email = xbmcgui.Dialog().input(L(32020), defaultt=auth.username or "")
                password = kodiutils.input_text(L(32021), hidden=True) if email else None
                if email and password:
                    api.activate_device(code, email, password)
                    kodiutils.notify(L(32133))
            if HANDLE >= 0:
                xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        elif action == "devices":
            do_manage_devices(api, auth)
            if HANDLE >= 0:
                xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        elif action == "extras":
            series, items = api.extras(params.get("series_id"))
            xbmcplugin.setPluginCategory(HANDLE, "%s - %s" % (series.get("title", ""), L(32124)))
            show_items(items, "videos")
        elif action == "channels":
            show_channels()
        elif action == "channel":
            show_channel(api, params.get("code"), params.get("day"))
        elif action == "live":
            do_live(api, params.get("channel"), auth)
        elif action == "noop":
            pass
        elif action == "remind":
            on = params.get("on") == "1"
            api.set_reminder(params.get("content_id"), on)
            kodiutils.notify(L(32119) if on else L(32120))
            xbmc.executebuiltin("Container.Refresh")
        elif action == "genres":
            show_genres(api)
        elif action == "categories":
            show_row(api, api.categories_row_id())
        elif action == "row":
            show_row(api, params.get("row_id"))
        elif action == "series":
            do_series(api, params.get("series_id"))
        elif action == "season":
            show_items(api.episodes(params.get("series_id"),
                                    params.get("season_id")), "episodes")
        elif action == "search":
            do_search(api, params.get("query"))
        elif action == "my_list":
            items = api.my_list()
            show_items(items, _content_for(items))
        elif action == "list_add":
            do_list_change(api, params.get("content_id"), True)
        elif action == "list_remove":
            do_list_change(api, params.get("content_id"), False)
        elif action == "play" and params.get("selftest") == "1":
            do_test_play(api, params.get("content_id"))
        elif action == "play":
            do_play(api, params.get("content_id"), auth)
        elif action == "account":
            show_account(auth, api)
        elif action == "test_connection":
            # From Settings (RunPlugin): no listing to end
            test_connection(auth, api)
        else:
            main_menu(auth)
    except NotReadyError as exc:
        kodiutils.log(str(exc))
        kodiutils.ok_dialog("%s\n\n%s" % (L(32040), exc))
    except StarzAuthError as exc:
        kodiutils.log_error(str(exc))
        kodiutils.ok_dialog(str(exc))
    except requests.RequestException as exc:
        kodiutils.log_error("Network error: %s" % exc)
        kodiutils.ok_dialog("%s\n\n%s" % (L(32061), exc))


if __name__ == "__main__":
    # IPTV Manager calls /iptv/channels and /iptv/epg with ?port=N and wants
    # the answer on that socket, not a directory listing.
    _query = dict(parse_qsl(sys.argv[2][1:])) if len(sys.argv) > 2 else {}
    if not iptv.handle(sys.argv[0], _query.get("port"),
                       StarzApi(StarzAuth()), _ADDON_PATH):
        router(sys.argv[2][1:])
