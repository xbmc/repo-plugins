"""YouTube TV for Kodi -- plugin entry point."""

import re
import sys
import threading
import time
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcgui
import xbmcplugin

from lib import api, auth, epg, kodiutils, playback

HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else -1
BASE_URL = sys.argv[0] if sys.argv else "plugin://plugin.video.youtubetv/"


def url(**kwargs):
    return "%s?%s" % (BASE_URL, urlencode(kwargs))


_NUMBERED = re.compile(r"^(.*?)(\d+)(.*)$")


def _sort_label(label):
    """A label with its number zero-padded, for sorting only.

    Shown as YouTube TV writes it -- "Season 1", "Season 40" -- and sorted
    as "Season 0001" and "Season 0040", so a show with forty seasons is
    still in order if a view is switched to alphabetical. Sorting on the
    displayed label puts Season 10 before Season 2, and renaming the folder
    to "Season 01" to dodge that would be changing the service's own words
    to work around Kodi's sort.

    A label with no number in it -- "Extras" -- sorts as itself.
    """
    found = _NUMBERED.match(label or "")
    if not found:
        return label or ""
    return "%s%04d%s" % (found.group(1), int(found.group(2)),
                         found.group(3))


def add_dir(label, art=None, plot=None, fanart=None, sort_label=None,
            folder=True, **params):
    item = xbmcgui.ListItem(label=label)
    if sort_label:
        setter = getattr(item.getVideoInfoTag(), "setSortTitle", None)
        if setter:
            try:
                setter(sort_label)
            except Exception as exc:
                kodiutils.log("could not set a sort title: %s" % exc)
    if art or fanart:
        shown = {}
        if art:
            shown["thumb"] = shown["icon"] = art
        if fanart:
            shown["fanart"] = fanart
        item.setArt(shown)
    if plot:
        item.getVideoInfoTag().setPlot(plot)
    xbmcplugin.addDirectoryItem(HANDLE, url(**params), item, isFolder=folder)


def finish(content="", update=False):
    """End the directory, keeping the order this addon put things in.

    Nothing here set a sort method, which does not mean "unsorted" -- it
    means Kodi applies whatever sort was last used for that content type.
    Every listing in this addon is already in an order that means
    something, and alphabetical is wrong for all of them: a show with forty
    seasons reads "Season 1, Season 10, Season 11 ... Season 2, Season 20",
    a channel's schedule stops being chronological, and Home's rows stop
    being the order YouTube TV chose.

    NONE is added first because the first one added is the default. LABEL
    is offered after it so alphabetical is still one press away for anyone
    who wants it.

    ``update`` draws over the listing on screen instead of opening another.
    """
    if content:
        xbmcplugin.setContent(HANDLE, content)
    for method in (getattr(xbmcplugin, "SORT_METHOD_NONE", None),
                   getattr(xbmcplugin, "SORT_METHOD_LABEL", None)):
        if method is None:
            continue
        try:
            xbmcplugin.addSortMethod(HANDLE, method)
        except Exception as exc:
            kodiutils.log("could not set a sort method: %s" % exc)
    xbmcplugin.endOfDirectory(HANDLE, updateListing=update)


def _client(quiet=False):
    """An Api bound to the stored session, or None once the user is told why.

    ``quiet`` returns None instead of saying so, for a caller that can do
    without one -- the front page reads its categories from disk when there
    is no session to fetch them with, and a dialog there would be in the way
    of a menu that draws perfectly well.
    """
    try:
        return api.Api()
    except auth.AuthError:
        if not quiet:
            kodiutils.ok_dialog(
                "Choose %s on the add-on's menu first."
                % kodiutils.localize(30106), "Not signed in")
        return None


# -- routes ----------------------------------------------------------------

def _account_entry(label, plot, action):
    # Not a folder: opening one puts Kodi's busy dialog over the code, and
    # leaves the menu at an address that would log out again on a refresh.
    add_dir(label, art="DefaultUser.png", plot=plot, folder=False,
            action=action)


def _redraw_root():
    """Show the menu as it now is, logged in or out.

    Chosen in the menu or the settings there is no listing to answer, so
    whatever is on screen is asked to reload. Only an old favourite still
    opens one of these as a folder, and that is owed a listing.
    """
    if HANDLE >= 0:
        route_root(update=True)
    else:
        xbmc.executebuiltin("Container.Refresh")


def route_login():
    from lib import login
    login.run()
    _redraw_root()


def route_signout():
    if not auth.signed_in():
        kodiutils.notify("Not signed in")
    elif xbmcgui.Dialog().yesno("YouTube TV", "Forget the stored session?"):
        auth.sign_out()
        kodiutils.notify("Signed out")
    _redraw_root()


def route_root(update=False):
    # Read from the stored file rather than through oauth.access_token(),
    # which may go to Google to refresh -- not something to do while drawing
    # a menu.
    if not auth.signed_in():
        _account_entry(kodiutils.localize(30106), kodiutils.localize(30107),
                       "login")
        finish(update=update)
        return

    add_dir("Home", plot="What YouTube TV puts on its own front page: "
                         "resume watching, top picks, and the genre rows.",
            action="home")
    add_dir("Live channels", plot="Every channel in your lineup, playing now.",
            action="channels")
    add_dir("Guide", plot="What is on across the next few hours.",
            action="guide")
    add_dir("Library", plot="Your recordings, purchases and what is "
                            "scheduled to record.", action="library")
    add_dir("Networks", plot="Every network you can watch.",
            action="networks")
    # The five categories sit here rather than two folders down. They come
    # off the Browse tab, which is 712 KB, so they are remembered between
    # visits: this reads that copy and never waits on a request. The
    # service fills it a moment after Kodi starts, and opening Networks
    # refreshes it, so the only draw that shows none is the one before
    # either has happened.
    for category in api.remembered_categories():
        add_dir(category["title"],
                plot="What YouTube TV puts under %s." % category["title"],
                action="browse", browse_id=category["browse_id"],
                name=category["title"], params=category["params"])
    add_dir("Search", action="search")
    _account_entry(kodiutils.localize(30108), "", "signout")
    finish(update=update)


def _fetch_stations(client, hours=3, pages=1):
    """The lineup, and as much schedule as ``pages`` requests will reach.

    One request covers the window it asks for and hands back a token for the
    next. The second page of the 2026-08-29 guide carried 748 more airings
    across the same 148 channels -- describing each channel only on the
    first page and sending only a stationId and more airings thereafter --
    so following it takes the same lineup from 953 airings to 1555, a
    median of 10 per channel rather than 6.

    Asking for a longer window instead is not the same thing and is not
    what the web client does: it asks for about six hours and paginates.
    """
    response = client.epg(hours=hours,
                          order=kodiutils.get_setting_int("epg.order", 0))
    stations = epg.parse_epg(response)

    token = epg.continuation_token(response) if pages > 1 else None
    fetched = 1
    while token and fetched < pages:
        try:
            page = client.continuation(token)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("guide: page %d did not open: %s" % (fetched + 1, exc))
            break
        fetched += 1
        parsed = epg.parse_epg(page)
        added = epg.merge_airings(stations, parsed)
        kodiutils.log("guide: page %d parsed %d row(s) and added %d airing(s)"
                      % (fetched, len(parsed), added))
        if not added:
            # A page that answered and gave nothing is the interesting case:
            # either it holds no airings, or it holds them in a shape this
            # addon cannot read. Only the response says which.
            kodiutils.log("guide page %d shape: %s" % (fetched, epg.describe(page)))
            kodiutils.dump_response("guide-page-shape.json", page)
        following = epg.continuation_token(page)
        if not added or not following or following == token:
            break
        token = following

    _guide_census(stations, response)
    return stations


def _guide_census(stations, response):
    """Say what the guide gave and, precisely, what got dropped.

    route_channels skips any station whose current airing has no video id,
    and route_guide skips any station with no airings, both without a word.
    A lineup that lists eighty channels where the web app shows a hundred
    and fifty looks the same in the log as one that works. These are three
    different faults and they are counted apart:

      * no station parsed at all -- the guide's own shape has changed;
      * a station with no airings -- it parsed, but its row carried no
        programme, so Guide drops it;
      * a station whose airing has no video id -- it has a programme with
        nowhere to play from, so Live channels drops it.

    The response is kept only when nothing at all is playable, or when more
    than half the lineup is being dropped. It is a couple of megabytes, and
    writing it on every guide open would be its own problem.
    """
    airings = sum(len(station.airings) for station in stations)
    empty = [s.name for s in stations if not s.airings]
    silent = [s.name for s in stations
              if s.airings and not (s.now and s.now.video_id)]
    playable = len(stations) - len(empty) - len(silent)
    kodiutils.log("guide: %d station(s), %d airing(s), %d playable now"
                  % (len(stations), airings, playable))

    def some(names):
        shown = ", ".join(names[:20])
        return shown + (" ... and %d more" % (len(names) - 20)
                        if len(names) > 20 else "")

    if empty:
        kodiutils.log("guide: %d station(s) came back with no airings at all, "
                      "so Guide drops them: %s" % (len(empty), some(empty)))
    if silent:
        kodiutils.log("guide: %d station(s) have a programme with no video "
                      "id, so Live channels drops them: %s"
                      % (len(silent), some(silent)))
    # A station with no name and no logo is not dropped -- it lists as its
    # own id -- so the counts above would call that lineup healthy. Counted
    # separately, and when many are nameless the field names the stations
    # actually carry are logged: only 7 of the 148 in the web capture have a
    # "name" at all, the rest being named by the accessibility label on
    # their logo, so a client that files that logo under another key loses
    # the name and the picture together.
    nameless = [s for s in stations if s.name == s.station_id]
    logoless = [s for s in stations if not s.logo]
    if nameless or logoless:
        kodiutils.log("guide: %d station(s) with no name and %d with no logo"
                      % (len(nameless), len(logoless)))
        fields = {}
        for count, renderer in enumerate(epg.walk(response,
                                                  "epgStationRenderer")):
            if count >= 40 or not isinstance(renderer, dict):
                break
            for key in renderer:
                fields[key] = fields.get(key, 0) + 1
        kodiutils.log("guide: station fields (first %d) -- %s"
                      % (min(40, len(stations)),
                         ", ".join("%s x%d" % pair for pair in
                                   sorted(fields.items(), key=lambda p: -p[1]))
                         or "none"))

    # A guide carrying about one airing per station is a guide with no
    # schedule in it: the 2026-08-29 web capture returned 953 airings for
    # these 148 stations over six hours, and this account's own requests
    # return 143. Whatever the difference is, the response is the only thing
    # that can say, so it is kept.
    thin = stations and airings < len(stations) * 2
    if thin:
        kodiutils.log("guide: %d airing(s) for %d station(s) -- about one "
                      "each, so the schedule did not come back"
                      % (airings, len(stations)))
    if (not playable or thin
            or len(empty) + len(silent) > len(stations) / 2
            or len(nameless) > len(stations) / 2):
        kodiutils.log("guide shape: %s" % epg.describe(response))
        kodiutils.dump_response("guide-shape.json", response)


def route_channels():
    client = _client()
    if not client:
        finish()
        return

    try:
        stations = _fetch_stations(client, hours=2)
    except auth.AuthError as exc:
        kodiutils.ok_dialog(str(exc), "Sign-in problem")
        finish()
        return
    except api.ApiError as exc:
        kodiutils.ok_dialog(str(exc), "Could not load the guide")
        finish()
        return

    # The same reading a channel's own schedule gets. This row is a
    # programme as much as a channel is -- what is on right now -- so the
    # programme's show is worth asking about here too.
    playing = [station.now for station in stations
               if station.now and station.now.video_id]
    _learned(client, "on now",
             [epg.Item(browse_id=now.show_id, title=now.title)
              for now in playing if now.show_id])

    for station in stations:
        now = station.now
        if not now or not now.video_id:
            continue
        label = station.name
        plot = now.title
        if now.description:
            plot = "%s\n\n%s" % (now.title, now.description)
        if station.next_up:
            plot += "\n\nNext: %s" % station.next_up.label()

        known = _meta_for(now.show_id) or {}
        item = xbmcgui.ListItem(label=label)
        # The programme's own still first, then its show's artwork, and the
        # channel logo only when there is neither. The channel's schedule
        # was changed to do this and this listing was not, so "what is on
        # now" stayed a wall of station logos: the still it should have
        # been showing was in the guide response all along.
        #
        # The logo stays the icon. A row here *is* a channel, whatever is
        # on it, and a skin that draws an icon beside the artwork should
        # draw the channel's.
        shown = now.art or known.get("art") or station.logo
        item.setArt({"thumb": shown, "landscape": shown,
                     "icon": station.logo,
                     "fanart": known.get("art") or now.art or station.logo})
        info = item.getVideoInfoTag()
        info.setTitle(label)
        info.setPlot(plot if not known.get("plot")
                     else "%s\n\n%s" % (plot, known["plot"]))
        info.setMediaType("video")
        if known:
            _set_meta(info, known)
        _set_meta(info, _airing_meta(now))
        item.addContextMenuItems(_show_menu(now.show_id, now.title))
        item.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(
            HANDLE,
            url(action="play", video_id=now.video_id, label=label),
            item, isFolder=False)

    finish("videos")


def route_guide():
    """Channels as folders, each listing its own schedule."""
    client = _client()
    if not client:
        finish()
        return
    try:
        stations = _fetch_stations(client, hours=6)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not load the guide")
        finish()
        return

    for station in stations:
        if not station.airings:
            continue
        now = station.now
        plot = station.now.title if station.now else None
        if now and now.description:
            plot = "%s\n\n%s" % (now.title, now.description)
        # The channel's logo stays the thumb -- a row here is the channel,
        # not the programme -- but what is on it now is worth showing
        # behind, and until the info panel was read there was nothing to
        # show: an airing carries no picture of its own.
        add_dir(station.name, art=station.logo,
                fanart=(now.art if now else "") or station.logo,
                plot=plot,
                action="station", station_id=station.station_id,
                name=station.name)
    finish("videos")


def route_station(station_id, name):
    client = _client()
    if not client:
        finish()
        return
    try:
        stations = _fetch_stations(client, hours=6, pages=4)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not load the guide")
        finish()
        return

    station = next((s for s in stations if s.station_id == station_id), None)
    if not station:
        kodiutils.notify("That channel is no longer in the guide")
        finish()
        return

    # A programme names its show, and a show's page is where the synopsis,
    # the cast and the genres are. Without this the guide gave a title and
    # a channel logo: "St. Elmo's Fire", no still, nothing else. Bounded
    # and remembered like every other listing, so a channel's schedule
    # fills in over a few visits and then costs nothing.
    _learned(client, name, [epg.Item(browse_id=airing.show_id,
                                     title=airing.title)
                            for airing in station.airings if airing.show_id])

    for airing in station.airings:
        # Past programmes are listed but not playable: YouTube TV catch-up is
        # a separate entitlement, and offering a dead link reads as a bug
        # (is_now, below).
        known = _meta_for(airing.show_id) or {}
        item = xbmcgui.ListItem(label=airing.label())
        # The airing's own still first, then the show's banner, and the
        # channel logo only when neither exists. A programme with no still
        # was showing the channel's logo while its show's artwork sat in
        # what had just been fetched for it.
        shown = airing.art or known.get("art") or station.logo
        item.setArt({"thumb": shown, "landscape": shown,
                     "fanart": known.get("art") or airing.art or station.logo})
        info = item.getVideoInfoTag()
        info.setTitle(airing.title)
        info.setPlot(airing.description or known.get("plot", ""))
        info.setMediaType("video")
        if known:
            _set_meta(info, known)
        # The airing's own facts last, because they beat the show's where
        # both exist: this episode's rating, this episode's runtime.
        _set_meta(info, _airing_meta(airing))
        if airing.episode:
            info.setMediaType("episode")
            for name, value in (("setSeason", airing.season),
                                ("setEpisode", airing.episode)):
                setter = getattr(info, name, None)
                if setter and value:
                    try:
                        setter(value)
                    except Exception as exc:
                        kodiutils.log("could not set %s: %s" % (name, exc))
        # A programme names its show, so its series can be recorded from
        # here -- which is the useful thing to do with a listing of what is
        # coming up.
        item.addContextMenuItems(_show_menu(airing.show_id, airing.title))
        if airing.is_now and airing.video_id:
            item.setProperty("IsPlayable", "true")
            xbmcplugin.addDirectoryItem(
                HANDLE,
                url(action="play", video_id=airing.video_id, label=station.name),
                item, isFolder=False)
        else:
            item.setProperty("IsPlayable", "false")
            xbmcplugin.addDirectoryItem(HANDLE, "", item, isFolder=False)
    finish("videos")


def _show_menu(browse_id, name):
    """A show's library and reminder entries, for a tile.

    A tile does not say whether its show is in the library or has a
    reminder on (the record toggles in tile menus carry no isToggled), and
    a context menu is drawn when the list is, before anything is asked. The
    show's own page does say -- dvrOn and bellFollowState in its header --
    so each entry reads it when chosen: adding or setting goes straight
    ahead, removing or turning off asks first (route_in_library,
    route_reminder)."""
    if not browse_id:
        return []
    return [("YouTube TV: add to / remove from library",
             "RunPlugin(%s)" % url(action="in_library", browse_id=browse_id,
                                   name=name)),
            ("YouTube TV: reminder",
             "RunPlugin(%s)" % url(action="reminder", browse_id=browse_id,
                                   name=name))]


def _reminder_one(browse_id, name, state):
    """The reminder entry that applies, where the page says which; both
    when its state is one not seen before; none when it offers none."""
    if not browse_id or state is None:
        return []
    on = ("YouTube TV: remind me when %s airs" % name,
          "RunPlugin(%s)" % url(action="follow", on="1",
                                browse_id=browse_id, name=name))
    off = ("YouTube TV: turn off the reminder for %s" % name,
           "RunPlugin(%s)" % url(action="follow", on="0",
                                 browse_id=browse_id, name=name))
    return {"on": [off], "off": [on]}.get(state, [on, off])


def _show_page(browse_id, name):
    """A show's page, or None having said why not."""
    client = _client()
    if not client:
        return None
    try:
        return client.browse(browse_id)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (name or browse_id))
        return None


def _either(what, labels):
    """Which of two, when the page does not say; None on backing out."""
    picked = xbmcgui.Dialog().select(what, labels)
    return None if picked < 0 else picked == 0


def route_in_library(browse_id, name):
    """Add a show to the library, or -- after asking -- take it out, by
    what its page says it is."""
    page = _show_page(browse_id, name)
    if page is None:
        return
    what = name or browse_id
    recording = epg.dvr_state(page)
    if recording is None:
        add = _either(what, ["Add to library", "Remove from library"])
        if add is not None:
            route_dvr(browse_id, name, add)
    elif not recording:
        route_dvr(browse_id, name, True)
    elif xbmcgui.Dialog().yesno("YouTube TV", "%s is in your library. "
                                "Remove it, and stop recording it?" % what):
        route_dvr(browse_id, name, False)


def route_reminder(browse_id, name):
    """Set a show's reminder, or -- after asking -- turn it off, by what its
    page says; say so when YouTube TV offers none for it."""
    page = _show_page(browse_id, name)
    if page is None:
        return
    what = name or browse_id
    state = epg.reminder_state(page)
    if state is None:
        kodiutils.notify("YouTube TV doesn't offer a reminder for %s" % what)
    elif state == "off":
        route_follow(browse_id, name, True, page)
    elif state == "on":
        if xbmcgui.Dialog().yesno("YouTube TV", "The reminder for %s is on. "
                                  "Turn it off?" % what):
            route_follow(browse_id, name, False, page)
    else:
        on = _either(what, ["Remind me when it airs", "Turn off the reminder"])
        if on is not None:
            route_follow(browse_id, name, on, page)


def route_follow(browse_id, name, on, page=None):
    """Set a show's reminder, or turn it off, through its page's button.

    YouTube TV's API calls it bell follow; its app calls it a reminder
    ("... reminder" / "... reminder on", and a toast promising a
    notification when the title goes live -- recon 2026-12-08). Its
    living-room app sends unpluggedBellFollowEndpoint to
    /youtubei/v1/bell_follow with the command's own fields. A show page's
    header carries the button -- unpluggedContentDetailsHeaderRenderer >
    bellFollowButton > unpluggedBellFollowButtonRenderer, with a
    startBellFollowEndpoint and a stopBellFollowEndpoint, each holding
    {bellFollowParams, id} (seven of the title pages sampled 2026-12-07) --
    so the page is fetched and the one that applies is sent as it is."""
    client = _client()
    if not client:
        return
    what = name or browse_id
    if page is None:
        try:
            page = client.browse(browse_id)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.ok_dialog(str(exc), "Could not open %s" % what)
            return
    command = None
    for button in epg.walk(page, "unpluggedBellFollowButtonRenderer"):
        holder = (button or {}).get(
            "startBellFollowEndpoint" if on else "stopBellFollowEndpoint")
        command = (holder or {}).get("unpluggedBellFollowEndpoint")
        if command:
            break
    if not command:
        # Most titles have none: seven of 24 title pages sampled carried the
        # button (2026-12-07). YouTube TV's own app shows none on them.
        kodiutils.notify("YouTube TV doesn't offer a reminder for %s" % what)
        return
    try:
        said = client.bell_follow(command)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not change the reminder")
        return
    kodiutils.notify(said or ("Reminder on for %s" % what if on
                              else "Reminder off for %s" % what))


def route_dvr(browse_id, name, on):
    """Add a show to the library, or take it out again.

    YouTube TV records a series rather than an airing, so the id here is
    always a show's, never a programme's -- for a guide airing it comes out
    of the side-sheet command, which names both.
    """
    client = _client()
    if not client:
        return
    what = name or browse_id
    try:
        if on:
            said = client.start_dvr(browse_id)
        else:
            said = client.stop_dvr(browse_id)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not change the recording")
        return
    # YouTube TV's own words when it says any, because a refusal comes back
    # as a 200 with a different sentence in it, and "Recording X" printed
    # over the top of that would be a lie the log could not correct.
    kodiutils.notify(said or ("Recording %s" % what if on
                              else "No longer recording %s" % what))


# Renderers that name something other than a show. The DVR records a series
# and takes a show's id, so offering "record this show" on a network or on a
# genre chip offers to record something that is not a programme.
_NOT_A_SHOW = ("unpluggedGridChannelRenderer", "unpluggedChipRenderer",
               "unpluggedIntentChipRenderer")


def _label_of(item):
    """The title, with the airing time in front when the row has one.

    Two scheduled recordings of one show list as the same word twice --
    "Phineas and Ferb", "Phineas and Ferb", an hour apart -- and the start
    time is the only thing that tells them apart in a menu that shows
    labels and not plots. Rows with no start time (episodes, films,
    channels) are left exactly as they are.
    """
    if not item.start_ms:
        return item.title
    when = time.localtime(item.start_ms / 1000.0)
    fmt = "%H:%M" if when[:3] == time.localtime()[:3] else "%a %H:%M"
    return "%s  %s" % (time.strftime(fmt, when), item.title)


def _tell_apart(items):
    """{index: label} for rows whose titles do not tell them apart.

    A syndicated show names every episode after itself. Family Feud's
    Season 24 came back as 186 rows reading "Family Feud" 186 times: no
    episode names, and no season or episode numbers to draw one from.

    The same problem the guide already had -- "two scheduled recordings of
    one show list as the same word twice" -- and the same answer: put the
    one thing that differs in front of the label. There the airing time
    was it; here it is whatever the tile carries beside its title.

    Only rows that actually collide are touched. A season whose episodes
    are named is left exactly as it is, and so is a colliding row with
    nothing to tell it apart by.
    """
    where = {}
    for index, item in enumerate(items):
        where.setdefault(item.title, []).append(index)

    labels = {}
    for title, rows in where.items():
        if len(rows) < 2:
            continue
        # Only the part of the subtitle that actually differs. Family Feud's
        # Season 24 reads "Game Show Network * TV-PG * Recorded 5 months
        # ago" on every one of its 186 rows, and the first two thirds of
        # that are the same on all of them. Appending the whole line would
        # be 186 rows of mostly identical text; appending what is left is
        # "Family Feud -- Recorded 5 months ago".
        pieces = [[part.strip()
                   for part in (items[i].subtitle or "").split("\u2022")
                   if part.strip()] for i in rows]
        shared = set(pieces[0])
        for other in pieces[1:]:
            shared &= set(other)
        for i, parts in zip(rows, pieces):
            rest = [part for part in parts if part not in shared]
            said = " \u2022 ".join(rest)
            if not said:
                # The subtitles are word for word the same. The tile's own
                # synopsis is the next thing that might not be: a show that
                # names every episode after itself still describes each one
                # separately.
                said = (items[i].plot or "")[:70]
                if said and said == (items[rows[0]].plot or "")[:70] \
                        and i != rows[0]:
                    said = ""
            if not said:
                continue
            labels[i] = "%s  --  %s" % (_label_of(items[i]), said)
    return labels


def _add_items(items, content="videos"):
    """List parsed items: playable ones resolve, folders browse deeper."""
    queues = _episode_queues(items)
    _remember_episodes(items, "", queues)
    for item in items:
        _add_item(item, queue=queues.get(item.video_id))
    finish(content)


# How many episodes after the one picked its play link carries.
AUTOPLAY_QUEUE = 25
EPISODES_FILE = "episodes.json"
EPISODES_KEPT = 600


def _remember_episodes(items, show, queues):
    """Keep what Up Next shows about each queued episode, by video id.

    Up Next's pop-up names the next episode -- title, season, episode, art,
    the show -- and the play route only has the video ids. The listing that
    built the queue has the rest, so it is written down here and read back
    when one of these plays (playback.upnext_data)."""
    if not queues:
        return
    kept = kodiutils.read_json(EPISODES_FILE, default={}) or {}
    for item in items:
        if item.video_id in queues:
            kept[item.video_id] = {
                "title": item.title, "season": item.season or 0,
                "episode": item.episode or 0, "art": item.art or "",
                "plot": (item.plot or "")[:400], "show": show or "",
                "duration": item.duration or 0, "at": int(time.time())}
    if len(kept) > EPISODES_KEPT:
        newest = sorted(kept.items(), key=lambda kv: kv[1].get("at", 0))
        kept = dict(newest[-EPISODES_KEPT:])
    kodiutils.write_json(EPISODES_FILE, kept)


def _episode_queues(items):
    """video_id -> the video ids of the episodes after it, in order.

    For autoplay. YouTube TV's own pick is not the next episode often enough
    to follow: asked of eight episodes across two shows (2026-12-07,
    tools/api_autoplay.py), next's autoplay overlay named one of the same
    show's episodes three times in six, and its byline was the show's title
    in none. A season listing does know the order -- each episode carries
    its season and episode number -- so the order comes from there, and only
    from there: a listing with fewer than two numbered episodes gets none.
    The same numbers twice (an airing and its recording) keep the first.
    """
    numbered = [item for item in items if item.video_id and item.episode]
    if len(numbered) < 2:
        return {}
    ordered, seen = [], set()
    for item in sorted(numbered, key=lambda i: (i.season or 0, i.episode)):
        if (item.season, item.episode) in seen:
            continue
        seen.add((item.season, item.episode))
        ordered.append(item)
    return {item.video_id: [later.video_id for later in
                            ordered[place + 1:place + 1 + AUTOPLAY_QUEUE]]
            for place, item in enumerate(ordered)}


def _dvr_one(browse_id, name, recording):
    """The one DVR entry that applies, where the page says which.

    A tile cannot say whether a title is already in the library, so both
    entries are offered there. A title's own page can -- its header carries
    dvrOn -- and offering both when the answer is known is how a recording
    gets cancelled by somebody aiming for the other one.
    """
    if not browse_id:
        return []
    if recording:
        return [("YouTube TV: remove %s from your library" % name,
                 "RunPlugin(%s)" % url(action="dvr", on="0",
                                       browse_id=browse_id, name=name))]
    return [("YouTube TV: add %s to your library" % name,
             "RunPlugin(%s)" % url(action="dvr", on="1",
                                   browse_id=browse_id, name=name))]


def _airing_meta(airing):
    """What a guide airing says about itself, in the shape _set_meta takes.

    Everything here comes from the airing's info panel, which is where the
    guide keeps its picture, its synopsis, its genres, its rating, its
    runtime and its episode numbers -- the airing renderer beside it
    carries none of them.
    """
    meta = {"genres": airing.genres, "mpaa": airing.mpaa}
    if airing.duration:
        meta["duration"] = airing.duration
    return {key: value for key, value in meta.items() if value}


def _set_meta(info, meta):
    """Everything a title's own page says about it, onto the info tag.

    A tile carries a year and a rating and nothing else. The page carries
    genres, a synopsis, the studio, who directed it and sixteen cast
    members with the parts they played -- all of it already fetched to
    find out whether the thing was a film at all.

    Each setter is guarded on its own: an older Kodi missing one of them
    should cost that field, not the listing.
    """
    if meta.get("duration"):
        setter = getattr(info, "setDuration", None)
        if setter:
            try:
                setter(meta["duration"])
            except Exception as exc:
                kodiutils.log("could not set the duration: %s" % exc)
    for name, value in (("setGenres", meta.get("genres")),
                        ("setDirectors", meta.get("directors")),
                        ("setWriters", meta.get("writers")),
                        ("setStudios", meta.get("studios")),
                        ("setYear", meta.get("year")),
                        ("setMpaa", meta.get("mpaa")),
                        ("setTvShowStatus", meta.get("status")),
                        ("setPremiered", meta.get("premiered"))):
        if not value:
            continue
        setter = getattr(info, name, None)
        if setter:
            try:
                setter(value)
            except Exception as exc:
                kodiutils.log("could not set %s: %s" % (name, exc))
    people = meta.get("cast")
    if people and hasattr(info, "setCast") and hasattr(xbmc, "Actor"):
        try:
            # Remembered as pairs before the photos were read, so a cast
            # kept by an older build still lists rather than raising.
            info.setCast([xbmc.Actor(person[0], person[1], order,
                                     person[2] if len(person) > 2 else "")
                          for order, person in enumerate(people)])
        except Exception as exc:
            kodiutils.log("could not set the cast: %s" % exc)


def _add_item(item, plot="", dvr=None, meta=None, label=None, queue=None):
    """One row, without ending the directory.

    ``plot`` overrides the tile's own line, for a page that carries a real
    synopsis its tiles do not. ``dvr`` is (browse_id, name, recording) where
    the page knows the library state, and adds the one entry that applies.
    ``meta`` is the rest of what that page said: genres, cast, director.
    """
    listitem = xbmcgui.ListItem(label=label or _label_of(item))
    known = meta or _meta_for(item.browse_id) or {}
    # A tile's own image is the poster. The wide one behind it is the
    # page's banner, which no tile carries -- 3840x2160 on John Wick.
    banner = known.get("art") or item.art
    wide = item.art if not item.upright else banner
    art = {"thumb": item.art or banner, "fanart": banner}
    # Only an upright image is a poster. A show's tile is a wide still, and
    # putting that in a skin's poster slot is what made Marshals look
    # stretched out of shape. A show's page carries no portrait image at
    # all -- everything on it is 3840x2160 -- so where there is no poster
    # there is none to give, and a skin showing its own placeholder is the
    # honest outcome. The wide image is offered as landscape, which is what
    # it is, for the skins that ask for that.
    if item.art and item.upright:
        art["poster"] = item.art
    if wide:
        art["landscape"] = wide
    listitem.setArt(art)
    info = listitem.getVideoInfoTag()
    info.setTitle(item.title)
    # The tile's own synopsis first: on a season shelf that is the
    # episode's, where ``plot`` here is the show's and the same on all of
    # them.
    if item.plot or plot or item.subtitle:
        info.setPlot(item.plot or plot or item.subtitle)
    if item.duration:
        info.setDuration(item.duration)
    info.setMediaType("video")
    meta = known or None
    if item.content_type == "SHOW":
        info.setMediaType("tvshow")
    if item.season or item.episode:
        # An episode, and Kodi labels one from the numbers rather than from
        # the string they were written in.
        info.setMediaType("episode")
        for name, value in (("setSeason", item.season),
                            ("setEpisode", item.episode)):
            setter = getattr(info, name, None)
            if setter and value:
                try:
                    setter(value)
                except Exception as exc:
                    kodiutils.log("could not set %s: %s" % (name, exc))
    if meta:
        if not plot and meta.get("plot"):
            info.setPlot(meta["plot"])
        if not item.duration and meta.get("duration"):
            info.setDuration(meta["duration"])
        _set_meta(info, meta)
    if item.playable:
        listitem.setProperty("IsPlayable", "true")
        if dvr:
            listitem.addContextMenuItems(
                _dvr_one(*dvr[:3]) + _reminder_one(*dvr[:2] + (dvr[3],)))
        if item.multiview:
            # The official app's lens: one channel of the mosaic, full
            # screen (route_multiview_pick).
            listitem.addContextMenuItems(
                [("YouTube TV: watch one channel",
                  "RunPlugin(%s)" % url(action="multiview_pick",
                                        video_id=item.video_id,
                                        label=item.title))])
        link = {"action": "play", "video_id": item.video_id,
                "label": item.title}
        if queue:
            link["queue"] = ",".join(queue)
        xbmcplugin.addDirectoryItem(HANDLE, url(**link), listitem,
                                    isFolder=False)
    elif item.content_type == "MOVIE":
        # A film has one thing to play, so selecting it plays it. Its
        # tile carries no video id -- only a browseEndpoint -- so the
        # id is fetched off its page when it is picked, and the page
        # itself moves to the context menu, which is where YouTube TV's
        # own tile keeps it ("Go to The Accountant").
        listitem.setProperty("IsPlayable", "true")
        info.setMediaType("movie")
        # Not "Go to <title>" any more. A film's page is four tabs --
        # Watch now, About, Lead cast, Suggested -- and this addon reads
        # two of them: the one that plays, which selecting the film now
        # does, and the one that recommends. So the menu offers the half
        # that is left rather than a page whose other half is the button
        # that was just pressed.
        listitem.addContextMenuItems(
            [("Extras and suggested titles",
              "Container.Update(%s)"
              % url(action="browse_suggested", browse_id=item.browse_id,
                    name=item.title, params=item.params))]
            + _show_menu(item.browse_id, item.title))
        xbmcplugin.addDirectoryItem(
            HANDLE,
            url(action="play_movie", browse_id=item.browse_id,
                label=item.title),
            listitem, isFolder=False)
    else:
        if item.source not in _NOT_A_SHOW:
            # The same menu a film gets, for the same reason. A show's page
            # is its episodes; its cast and its suggestions are two more
            # tabs beside them, and listing those as folders *inside* the
            # show put "Lead cast (0)" and "Suggested (0)" under the
            # episodes -- two empty-looking folders in the way of the thing
            # somebody opened the show for. A film keeps them on the menu
            # and a show has no reason to differ.
            extra = []
            if item.browse_id:
                extra = [("Cast and suggested titles",
                          "Container.Update(%s)"
                          % url(action="browse_suggested",
                                browse_id=item.browse_id, name=item.title,
                                params=item.params))]
            listitem.addContextMenuItems(
                extra + _show_menu(item.browse_id, item.title))
        xbmcplugin.addDirectoryItem(
            HANDLE,
            url(action="browse", browse_id=item.browse_id,
                name=item.title, params=item.params),
            listitem, isFolder=True)


def route_search():
    query = kodiutils.input_text("Search YouTube TV")
    if not query:
        finish()
        return
    client = _client()
    if not client:
        finish()
        return
    try:
        response = client.search(query)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Search failed")
        finish()
        return

    _list_search(client, query, response)


def _search_pages(client, response, limit=4):
    """A search and the pages it defers, which is where the films are.

    Not one search result in fourteen read as a film, and the kind was not
    the reason: "blues" answers with Shows, Sports and "On now & upcoming",
    and hands back a continuation carrying "From your library", "On demand"
    and Movies -- where The Blues Brothers is, saying MOVIE plainly. A
    search read one page deep finds no films at all.

    The token goes to search rather than to browse, unlike every other
    continuation here.
    """
    pages = [response]
    token = epg.page_continuation(response)
    while token and len(pages) < limit:
        try:
            page = client.search_continuation(token)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("search: page %d did not open: %s" % (len(pages) + 1, exc))
            break
        pages.append(page)
        following = epg.page_continuation(page)
        if not following or following == token:
            break
        token = following
    return pages


def _type_results(client, rows, limit=24, workers=6, cast_limit=12):
    """What each result actually is, asked for in the cheapest order.

    Search types a film SHOW and its tiles carry no menu, so nothing in a
    search result says. Three things do, and they are tried in order of
    what they cost:

    1. What is already remembered. A title does not change what it is.
    2. The result's own page, for whatever is left, fetched together the
       way a show page's deferred shelves are.

    Everything learned is remembered, so the second search for the same
    thing asks for none of it. That is what carries this: "john" cost 24
    lookups the first time, 3 the second, and "blues" none at all.

    **suggest is not one of the steps, though it should have been.** In a
    browser it answers with the kind in words beside the browse id, and
    that is what epg.suggestion_kinds reads. Asked by this client it
    answers with ten searchSuggestionRenderers -- plain query text -- and
    no entity suggestions whatever, so there is nothing in it to read. The
    reader stays because the shape is real; the call does not, because it
    cost a request per search and returned nothing.

    Bounded: nothing playable and nothing already known is looked up, and
    at most ``limit`` pages are fetched for one search, so a query that
    answers with a hundred folders does not become a hundred requests. The
    cap converges rather than truncating -- what it did not reach this time
    is unknown next time, and gets asked then.
    """
    known = dict(api.remembered_kinds())

    def apply(source):
        """Type what ``source`` names; return the ids a page is still owed.

        A page is owed for two reasons, not one. An id whose *kind* is
        unknown needs it to find out whether the thing is a film. An id
        whose kind is known but whose *details* are not needs it just as
        much -- and asking only the first question is why a listing stayed
        bare: once the kinds were remembered nothing was ever fetched
        again, so the genres and the cast had nowhere to come from.
        """
        left = []
        for row in rows:
            for item in row.items:
                if item.playable or not item.browse_id:
                    continue
                said = source.get(item.browse_id)
                if said:
                    item.content_type = said
                kind = said or item.content_type
                if item.browse_id in left:
                    continue
                if not kind and item.content_type != "MOVIE":
                    left.append(item.browse_id)          # what is it?
                elif kind in _WORTH_DETAIL and not _meta_for(item.browse_id):
                    left.append(item.browse_id)          # what is it like?
        return left

    # What is remembered first. If that accounts for everything, nothing is
    # asked for at all -- the second search for the same thing should cost
    # nothing.
    wanted = apply(known)[:limit]
    if not wanted:
        return 0, _films(rows)

    # A show's cast is a second request, so it is rationed: the first few
    # titles in a row that need one get one, and the rest fill in on a
    # later visit. Without this a row of shows costs twice a row of films
    # and takes twice as long to draw.
    casts = [cast_limit]
    guard = threading.Lock()

    def ask(browse_id):
        """The page says what it is -- and, in the same breath, all the rest.

        Reading only contentType out of it was the reason a listing showed
        a year and a rating and nothing else: the genres, the synopsis and
        the cast were in the response and thrown away.

        A show's cast is not in it, though. A film carries its own inline;
        a show leaves LEAD CAST empty and holds it behind a token, so that
        is fetched here rather than only when the show is opened -- the
        info panel is read from the listing, and a show was bare in it.
        """
        try:
            response = client.browse(browse_id)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("could not type %s: %s" % (browse_id, exc))
            return browse_id, "", None
        header = epg.title_header(response)
        kind = (header or {}).get("contentType")
        meta = _page_meta(response, header)
        if not meta.get("cast"):
            with guard:
                spare = casts[0] > 0
                if spare:
                    casts[0] -= 1
            if spare:
                cast = _cast_behind(client, epg.browse_tabs(response, least=1))
                if cast:
                    meta["cast"] = [list(person) for person in cast]
        return (browse_id, kind if isinstance(kind, str) else "", meta)

    from concurrent.futures import ThreadPoolExecutor
    found, details = {}, {}
    with ThreadPoolExecutor(max_workers=min(workers, len(wanted))) as pool:
        for browse_id, kind, meta in pool.map(ask, wanted):
            if kind:
                found[browse_id] = kind
            if meta:
                details[browse_id] = meta
    api.remember_meta(details)
    _REMEMBERED_META.update(details)
    known.update(found)
    api.remember_kinds(known)
    apply(known)
    return len(wanted), _films(rows)


def _films(rows):
    return sum(1 for row in rows for item in row.items
               if item.content_type == "MOVIE")


def _list_search(client, query, response):
    """Search results as the rows YouTube TV grouped them into.

    Its rows, not this addon's. Asked as this client a search comes back as
    "Top picks" holding every kind at once, where a browser gets Shows,
    Sports and Movies separately -- but that is how it is sent, and a row
    invented here is a row that does not exist on the service.
    """
    pages = _search_pages(client, response)
    rows = _sections_of(pages)
    # By kind as well as by count, the same as a category logs. A film
    # listed under a row called Shows is the thing to find, and it can be
    # in either place -- YouTube TV names these rows and this addon names a
    # category's -- so both say what they actually hold.
    asked, films = _type_results(client, rows)
    kodiutils.log("search %r: %d page(s), %d row(s), %d page(s) asked, "
                  "%d film(s) -- %s"
                  % (query, len(pages), len(rows), asked, films,
                     "; ".join("%s (%s)" % (r.title, _kinds_in(r.items))
                               for r in rows) or "nothing"))
    # The per-item dump that answered this is gone; what it found is
    # written down in _content_type and in the protocol notes. In short:
    # this client types a film as SHOW here, and its airings carry no type
    # at all, so nothing in a search result says "film".
    if rows:
        _list_sections(rows, "search_row", extra={"query": query})
        finish()
        return
    # No rows this addon knows: list whatever the pages named, flat.
    items = []
    seen = set()
    for page in pages:
        for item in epg.parse_search(page):
            key = (item.video_id or item.browse_id, item.params)
            if key not in seen:
                seen.add(key)
                items.append(item)
    if not items:
        kodiutils.notify("Nothing found for %s" % query)
    _type_results(client, [epg.Section(query, items)])
    _add_items(items)


def route_search_row(query, name, token=""):
    """One row of a search, in full."""
    client = _client()
    if not client or not query:
        finish()
        return
    try:
        response = client.search(query)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Search failed")
        finish()
        return
    rows = _sections_of(_search_pages(client, response))
    section = next((r for r in rows if r.title == name), None)
    if section is None and token:
        section = epg.Section(name, [], token)
    if section is None:
        kodiutils.notify("%s is no longer in those results"
                         % (name or "That row"))
        finish()
        return
    # Typed here, not only where the rows were listed. Listing them types
    # folder names and a log line; *this* is the screen with the films on
    # it, and until it was typed too a film from search stayed a folder --
    # no playing it, and no menu beside it. Costs nothing after the
    # listing: everything it learned is already remembered.
    items = _follow_pages(client, section, fetch=client.search_continuation)
    asked, films = _type_results(client, [epg.Section(name, items)])
    kodiutils.log("%s: %d item(s), %d page(s) asked, %d film(s)"
                  % (name or "that row", len(items), asked, films))
    _add_items(items)


def _expand_sections(client, response, items):
    """Fetch the shelves the page deferred, and add what they hold.

    A show page carries its newest episode or two and defers the rest: Rick
    and Morty answers with two, and hides Seasons 1-9 and Extras behind ten
    continuation tokens. Listing the page alone showed two episodes on an
    account entitled to nine.

    The shelves are fetched together rather than one after another. Ten
    round trips in series is a folder that takes several seconds to open,
    and they do not depend on each other.
    """
    sections = epg.section_continuations(response)
    if not sections:
        return items

    kodiutils.log("the page itself carried %d item(s) and defers %d shelf/ves"
                  % (len(items), len(sections)))
    seen = {item.video_id or item.browse_id for item in items}

    def fetch(pair):
        label, token = pair
        try:
            shelf = client.continuation(token)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("could not open %s: %s" % (label or "a shelf", exc))
            return label, [], 0
        return label, epg.parse_items(shelf), epg.unplayable_count(shelf)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(6, len(sections))) as pool:
        fetched = list(pool.map(fetch, sections))

    barred = 0
    for label, found, unplayable in fetched:
        added = 0
        for item in found:
            key = item.video_id or item.browse_id
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
            added += 1
        barred += unplayable
        # Named, not just counted. "Extras: 70 of 70 were new" says a shelf
        # called Extras holds seventy things and nothing about what they
        # are -- and no capture has ever spent an Extras token, so the
        # titles are the only way to find out whether they are trailers,
        # clips, specials, or episodes with no season number.
        if found:
            kodiutils.log("%s holds: %s%s"
                          % (label or "a shelf",
                             "; ".join(item.title for item in found[:6]),
                             " ..." if len(found) > 6 else ""))
        # An empty shelf and a shelf of episodes this account has no rights
        # to both used to log "0 of 0", and only one of those is a show you
        # cannot watch.
        kodiutils.log("%s: %d of %d were new%s"
                      % (label or "shelf", added, len(found),
                         ", and %d listed that this account cannot play"
                         % unplayable if unplayable else ""))
    kodiutils.log("listing %d item(s) in all%s"
                  % (len(items),
                     " -- %d more are listed but not playable on this "
                     "account" % barred if barred else ""))
    return _in_episode_order(items)


_EPISODE = re.compile(r"^S(\d+)\s*E(\d+)\b")


def _in_episode_order(items):
    """Sort a merged list into episode order, when it is one.

    Merging leaves the page's own two newest episodes in front of the
    seasons that follow, so Rick and Morty listed S9E10, S9E9, then S7E10,
    S8E1, S9E8 and down -- every episode present and none of them in order.

    Only when every title names a season and an episode, which is what a
    show page's shelves give and what a channel or a film page does not.
    Anything else keeps the order the server chose.
    """
    numbered = [_EPISODE.match(item.title or "") for item in items]
    if not items or not all(numbered):
        return items
    order = {id(item): (int(m.group(1)), int(m.group(2)))
             for item, m in zip(items, numbered)}
    return sorted(items, key=lambda item: order[id(item)])


def route_browse(browse_id, name, params=""):
    """A show, movie or channel page reached from search or the Browse tab.

    Search answers with shows rather than episodes, so this is where the
    playable things actually live.

    ``params`` is carried because one browseId is not always one page: the
    Browse tab's category chips are all FEunplugged_chips and name which
    category they mean only there.
    """
    client = _client()
    if not client:
        finish()
        return
    # A category is a page of rows, and is the one page here known to defer
    # rows to a second request. Routed by its id rather than by shape,
    # because the shape that would catch it -- "a page with named rows" --
    # also catches a show page, whose seasons are read a different way and
    # whose capture pins that reading.
    if browse_id == api.CHIPS_ID:
        route_category(browse_id, name, params)
        return
    try:
        response = client.browse(browse_id, params or None)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (name or browse_id))
        finish()
        return

    # A network page is tabs -- LIVE, SERIES, MOVIES, ORIGINALS -- and only
    # the one on screen ships with anything in it. Listing the page flat
    # showed what was on now and nothing else, because the rest of it was
    # seven tokens nobody spent.
    tabs = epg.browse_tabs(response)
    if tabs:
        kodiutils.log("%s: %d tab(s) -- %s"
                      % (name or browse_id, len(tabs),
                         ", ".join("%s (%d)" % (t.title, len(t.items))
                                   for t in tabs)))
        # Every tab the page carried, read or not, and logged even when all
        # of them read. Adult Swim answered the web client with four tabs
        # and this one with two, and the count alone cannot say whether the
        # other two were dropped here or never sent -- which is the
        # difference between a reader to fix and a request to change.
        shapes = epg.tab_shapes(response)
        kodiutils.log("%s: tabs on the page -- %s"
                      % (name or browse_id, "; ".join(shapes)))
        # The page itself is no longer kept when a tab goes unread. That
        # answered the question it was written for -- these tabs defer
        # themselves in a reloadContinuationData, which the line above now
        # prints the path to -- and a title's page drops two tabs every
        # time by design: About and Lead cast name a description and 22
        # people, and neither is somewhere to go.
        # A tab stays a tab while the page has more than one. Live is a
        # kind of its own -- what is on that network now -- and folding it
        # into the page put eleven programmes above four folders on AMC,
        # which reads as a listing with some folders lost in it rather than
        # as a network with a Live tab. A page carrying a single tab has no
        # menu to be: that one is listed in place.
        #
        # A page about one *title* is the other exception, and the header
        # names it: a film or show carries an
        # unpluggedContentDetailsHeaderRenderer where a network carries an
        # unpluggedNetworkPromoHeaderRenderer. Its tabs are not a menu --
        # they are the thing, and then some notes about it -- so Rogue One
        # opens on Rogue One, with Suggested behind it, rather than on two
        # folders. That is what a film reached from search needs: search
        # calls it a SHOW, so it is a folder, and this is the page it opens.
        header = epg.title_header(response)
        playing = _plays(tabs)
        if header and playing is not None:
            recording = epg.dvr_state(response)
            dvr = (browse_id, name or epg.text(header.get("title")),
                   recording, epg.reminder_state(response)
                   ) if recording is not None else None
            meta = _page_meta(response, header)
            # A show defers its cast where a film inlines it: Rick and
            # Morty's LEAD CAST tab is empty on the page and holds seven
            # people behind its token. Worth one request when a show is
            # opened; not worth one for every title in a listing, which is
            # why this is here and not in the typing.
            if not meta.get("cast"):
                cast = _cast_behind(client, tabs)
                if cast:
                    meta["cast"] = [list(person) for person in cast]
            if browse_id:
                api.remember_meta({browse_id: meta})
            plot = meta.get("plot", "")
            # The tab defers shelves of its own, and YouTube TV names each
            # one: "Season 1".."Season 26", and "Extras". Those names are
            # the page's own structure and are worth keeping.
            #
            # Fetching all of them and listing the result flat is what this
            # did, and on a long-running show it is unusable: Family Feud
            # answered with thirteen seasons and an Extras shelf, and the
            # addon put **3,822 items in one folder** with the seventy
            # extras at the bottom of it. So several shelves become several
            # folders, and the page's own items -- the newest episodes,
            # which are what someone opening a show usually wants -- stay
            # listed above them.
            deferred = epg.section_continuations(response)
            shown = list(playing.items)
            if len(deferred) < 2:
                # One shelf is not a menu. A show with a single season, or
                # none, lists its episodes and nothing is gained by making
                # somebody open a folder to reach the only thing in it.
                shown = _expand_sections(client, response, shown)
            else:
                # Several seasons: the folders are the listing. The page's
                # own episodes are not listed beside them, because they are
                # the same episodes -- Family Feud carried 383 of them over
                # thirteen seasons that hold 4,192 between them -- and a
                # show that opens on 383 rows with the seasons below has
                # buried the thing it was asked for.
                kodiutils.log("%s: %d shelf/ves, so the page's own %d "
                              "item(s) are left to them"
                              % (name or browse_id, len(deferred),
                                 len(shown)))
                shown = []
            queues = _episode_queues(shown)
            _remember_episodes(shown, epg.text(header.get("title")) or name,
                               queues)
            for item in shown:
                _add_item(item, plot=plot, dvr=dvr, meta=meta,
                          queue=queues.get(item.video_id))
            if len(deferred) >= 2:
                shelves = [epg.Section(label or "More", [], token)
                           for label, token in deferred]
                _list_sections(shelves, "season",
                               extra={"browse_id": browse_id,
                                      "params": params})
            kodiutils.log("%s: %d to play, %s; %s alongside"
                          % (name or browse_id, len(shown),
                             ", ".join(
                                 filter(None,
                                        ["%d genre(s)" % len(meta["genres"])
                                         if meta.get("genres") else "",
                                         "%d in the cast" % len(meta["cast"])
                                         if meta.get("cast") else "",
                                         "directed by %s"
                                         % ", ".join(meta["directors"])
                                         if meta.get("directors") else ""]))
                             or "no details",
                             ", ".join("%s (%d)" % (t.title, len(t.items))
                                       for t in tabs if t is not playing)
                             or "nothing"))
            # The tabs beside the one that plays are *not* listed here any
            # more. They are the cast and the suggestions, they arrive
            # empty with a token each, and as folders they read "Lead cast
            # (0)" and "Suggested (0)" sitting under the episodes. They are
            # on the show's context menu instead, under "Cast and suggested
            # titles", which is where a film has kept them all along.
            finish("movies" if header.get("contentType") == "MOVIE"
                   else "videos")
            return
        if len(tabs) == 1 and tabs[0].items:
            _add_items(tabs[0].items)
            return
        _list_sections(tabs, "browse_section",
                       extra={"browse_id": browse_id, "params": params})
        finish()
        return

    items = _expand_sections(client, response, epg.parse_items(response))
    # Once per shelf, and only when the rows cannot be told apart by their
    # titles: what the renderers carried, so "the addon does not read the
    # field" and "the service does not send it" are distinguishable.
    if len({item.title for item in items}) < max(2, len(items) // 4):
        for line in epg.item_fields(response):
            kodiutils.log("%s carries -- %s" % (name or "a shelf", line))
    if not items:
        kodiutils.notify("Nothing playable under %s" % (name or browse_id))
    _add_items(items)


def _kinds_in(items):
    """How many of each kind a row holds, for the log."""
    counts = {}
    for item in items:
        kind = item.content_type or "-"
        counts[kind] = counts.get(kind, 0) + 1
    return ", ".join("%s x%d" % pair for pair in sorted(counts.items()))


def route_category(browse_id, name, params):
    """One of the Browse tab's categories: Sports, Shows, Movies, News, Family.

    Rows, not a list -- "Picked for you", "On now & upcoming", "Thriller
    movies" -- and it defers more of them to a second request, the way Home
    does. Under them go the page's own genre chips, which are how it
    narrows itself and which name no row of their own.
    """
    client = _client()
    if not client:
        finish()
        return
    first_page, pages, error = _whole_page(
        client, lambda: client.browse(browse_id, params or None))
    if error:
        kodiutils.ok_dialog(error, "Could not open %s" % (name or "that category"))
        finish()
        return

    rows = _sections_of(pages)
    if not rows:
        for page in pages:
            rows.extend(epg.any_rows(page))
    chips = epg.page_chips(first_page)
    # The params are the whole of what a category is: all five share one
    # browse id and differ only there. So the request is logged beside what
    # came back, per row and by kind. Films listed under Shows are then one
    # of two things, and these two lines say which: the wrong category was
    # asked for, or this is what YouTube TV puts in that one.
    kodiutils.log("%s: asked FEunplugged_chips params=%s"
                  % (name or browse_id, params or "(none)"))
    kodiutils.log("%s: %d page(s), %d row(s), %d chip(s) -- %s"
                  % (name or browse_id, len(pages), len(rows), len(chips),
                     "; ".join("%s (%s)"
                               % (r.title, _kinds_in(r.items))
                               for r in rows) or "nothing"))
    if not rows and not chips:
        kodiutils.log("%s shape: %s" % (name or browse_id,
                                        epg.describe(first_page)))
        _add_items(epg.parse_items(first_page))
        return

    _list_sections(rows, "browse_section",
                   extra={"browse_id": browse_id, "params": params})
    # Listed with add_dir rather than through _add_items: a genre is not a
    # show, and the context menu there offers to record one.
    for chip in chips:
        add_dir(chip.title, art=chip.art,
                plot="Narrow %s to %s." % (name or "this category", chip.title),
                action="browse", browse_id=chip.browse_id,
                name="%s: %s" % (name, chip.title) if name else chip.title,
                params=chip.params)
    finish("videos")


def route_season(browse_id, name, params="", token=""):
    """One shelf of a title's page -- a season, or whatever else it names.

    The page is fetched again and the shelf found by its label, rather than
    the token in the url being spent. Same reason every other row here does
    it: a token is the part most likely to go stale, and a season reopened
    from a bookmark tomorrow should be that season as it is tomorrow.

    Named for seasons because that is what these shelves nearly always are,
    and it takes whatever else the page names without caring: the label is
    YouTube TV's own and is used as given.
    """
    client = _client()
    if not client:
        finish()
        return
    try:
        response = client.browse(browse_id, params or None)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (name or "that"))
        finish()
        return

    deferred = epg.section_continuations(response)
    found = next((tok for label, tok in deferred if label == name), "")
    if not found:
        # Fall back to the token the url carried. It may be stale, and a
        # stale token that answers beats a folder that opens on nothing.
        found = token
    if not found:
        kodiutils.notify("%s is no longer on this page" % (name or "That row"))
        finish()
        return

    header = epg.title_header(response)
    meta = _page_meta(response, header) if header else {}
    plot = meta.get("plot", "")
    recording = epg.dvr_state(response)
    dvr = (browse_id, epg.text((header or {}).get("title")) or name,
           recording, epg.reminder_state(response)
           ) if recording is not None else None
    try:
        shelf = client.continuation(found)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (name or "that"))
        finish()
        return
    items = epg.parse_items(shelf)
    barred = epg.unplayable_count(shelf)
    kodiutils.log("%s: %d item(s)%s -- %s"
                  % (name or "a shelf", len(items),
                     ", and %d this account cannot play" % barred if barred
                     else "",
                     "; ".join("%s [%s] {%s}"
                               % (item.title, item.subtitle or "-",
                                  (item.plot or "-")[:40])
                               for item in items[:4]) or "nothing"))
    if not items:
        kodiutils.notify("Nothing playable under %s"
                         % (name or "that")
                         if not barred else
                         "%s lists %d thing(s) this account cannot play"
                         % (name or "That", barred))
    apart = _tell_apart(items)
    queues = _episode_queues(items)
    _remember_episodes(items, epg.text((header or {}).get("title")), queues)
    for index, item in enumerate(items):
        _add_item(item, plot=plot, dvr=dvr, meta=meta,
                  label=apart.get(index), queue=queues.get(item.video_id))
    finish("episodes" if items and items[0].episode else "videos")


def route_browse_section(browse_id, name, params="", token=""):
    """One tab of a network page, or one row of a category.

    The page is asked for again rather than the token being carried in the
    url. That is how Home's and the Library's rows already work, and the
    token is the part most likely to go stale: a tab reopened from a
    bookmarked url an hour later should get this hour's schedule.
    """
    client = _client()
    if not client:
        finish()
        return
    if browse_id == api.CHIPS_ID:
        _first, pages, error = _whole_page(
            client, lambda: client.browse(browse_id, params or None))
        sections = _sections_of(pages)
        if not sections:
            for page in pages:
                sections.extend(epg.any_rows(page))
    else:
        try:
            response = client.browse(browse_id, params or None)
        except (auth.AuthError, api.ApiError) as exc:
            error, sections = str(exc), []
        else:
            error, sections = "", epg.browse_tabs(response)
    if error:
        kodiutils.ok_dialog(error, "Could not open %s" % (name or browse_id))
        finish()
        return

    section = next((s for s in sections if s.title == name), None)
    if section is None and token:
        # The page came back reshuffled and this row is not in it. The token
        # picked up when the row was drawn still names the row, so spend it
        # rather than telling the user a row they can see has gone.
        kodiutils.log("%s: not on the page this time; following its own token"
                      % (name or "that row"))
        section = epg.Section(name, [], token)
    if section is None:
        kodiutils.notify("%s is no longer on this page" % (name or "That row"))
        finish()
        return
    # A tab may name a page of its own rather than a continuation. Opening
    # it is opening that page, so hand it back to route_browse, which knows
    # what to do with rows, tabs and a flat list alike.
    if section.browse_id and not section.items and not section.token:
        route_browse(section.browse_id, name, section.params)
        return
    items = _learned(client, name, _follow_pages(client, section))
    if not items:
        kodiutils.notify("Nothing playable under %s" % (name or browse_id))
    _add_items(items)


def _follow_pages(client, section, limit=10, fetch=None):
    """Everything behind a row's continuation token, page after page.

    One token covers two cases and they are handled the same way: a filter
    whose selected sort came back empty because YouTube TV deferred it, and a
    row whose first page arrived with more behind it. Stops when a page adds
    nothing new, repeats its own token, or the limit is reached, so a server
    that keeps handing back the same token cannot spin here.
    """
    # A search row's token is spent at search, not at browse, like the
    # search page's own. Every other row here is a browse continuation.
    fetch = fetch or client.continuation
    items = list(section.items)
    seen = {(item.video_id or item.browse_id, item.params, item.start_ms)
            for item in items}
    token = section.token
    page = 0
    while token and page < limit:
        page += 1
        try:
            response = fetch(token)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("%s: page %d did not open: %s"
                          % (section.title, page, exc))
            break
        added = 0
        # This page can defer shelves the way a show page does -- and show
        # pages are now reached through a tab, not directly: Brewster's
        # Millions answered with "Watch now" and "Suggested" rather than a
        # flat list. Expanding here is what keeps a season list from being
        # ten empty shelves once it sits behind one.
        for item in _expand_sections(client, response,
                                     epg.parse_items(response)):
            key = (item.video_id or item.browse_id, item.params, item.start_ms)
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
            added += 1
        kodiutils.log("%s: page %d added %d item(s)"
                      % (section.title, page, added))
        if not added:
            # A page that answered and held nothing readable is the
            # interesting case: say what its renderers carry, so the key
            # their endpoint sits under can be read off the log.
            for line in (epg.unreadable_sample(response)
                         or epg.renderer_sample(response, limit=4)):
                kodiutils.log("%s: %s" % (section.title, line))
        following = epg.continuation_token(response)
        if not added or not following or following == token:
            break
        token = following
    return items


def _whole_page(client, fetch, limit=4):
    """A page and the pages of rows it defers, merged into one response list.

    Home arrives four rows at a time: the first response carries "Top picks
    for you", "Resume watching", "Shows" and "Add to membership", and hangs
    the other twenty behind one token on the section list itself. Following
    it is what turns a four-row front page into the twenty-four rows the web
    client shows.
    """
    try:
        response = fetch()
    except (auth.AuthError, api.ApiError) as exc:
        return None, [], str(exc)

    pages = [response]
    token = epg.page_continuation(response)
    while token and len(pages) < limit:
        try:
            page = client.continuation(token)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("page %d did not open: %s" % (len(pages) + 1, exc))
            break
        pages.append(page)
        following = epg.page_continuation(page)
        if not following or following == token:
            break
        token = following
    return response, pages, ""


def _sections_of(pages):
    """Every named row across the pages, first occurrence winning."""
    sections = []
    seen = set()
    for page in pages:
        for section in epg.page_shelves(page):
            if section.title in seen:
                continue
            seen.add(section.title)
            sections.append(section)
    return sections


def _list_sections(sections, action, extra=None):
    """Rows as folders, each carrying its own token as well as its name.

    The name alone is not enough to find a row again. A category is not the
    same page twice: two requests for Movies a moment apart came back with
    "Drama movies" and then "Drama thriller movies", and with 18 and then 17
    fantasy comedies (2026-08-29 23:49). Reopening a row by name means
    reopening a page that has since been reshuffled, and the row that was
    selected may simply not be in it.
    """
    for section in sections:
        # A network's tabs arrive empty with a token each, so "0 item(s)"
        # would be wrong about all but the one that is on the air.
        plot = ("%d item(s)" % len(section.items) if section.items
                else "Fetched when you open it.")
        add_dir(section.title,
                art=section.items[0].art if section.items else "",
                plot=plot, action=action, name=section.title,
                sort_label=_sort_label(section.title),
                token=section.token, **(extra or {}))
    return bool(sections)


def route_home():
    """The front page: resume watching, top picks, and the genre rows.

    Every row becomes a folder rather than being flattened: Home holds five
    hundred titles across two dozen rows, and one list of five hundred is not
    a menu.
    """
    client = _client()
    if not client:
        finish()
        return
    first_page, pages, error = _whole_page(client, client.home)
    if error:
        kodiutils.ok_dialog(error, "Could not open the front page")
        finish()
        return

    sections = _sections_of(pages)
    kodiutils.log("home: %d page(s), %d row(s) -- %s"
                  % (len(pages), len(sections),
                     ", ".join("%s (%d)" % (s.title, len(s.items))
                               for s in sections) or "nothing"))
    if sections:
        _list_sections(sections, "home_row")
        finish()
        return

    # No known container. Look for named rows by shape before giving up,
    # and keep the response either way: the shape having changed is the
    # thing worth knowing.
    kodiutils.log("home shape: %s" % epg.describe(first_page))
    kodiutils.dump_response("home-shape.json", first_page)
    rows = []
    for page in pages:
        rows.extend(epg.any_rows(page))
    if rows:
        kodiutils.log("home: %d row(s) by shape" % len(rows))
        _list_sections(rows, "home_row")
        finish()
        return
    kodiutils.log("home: nothing recognised; listing the page flat")
    _add_items(epg.parse_items(first_page))


def route_home_row(name, token=""):
    """One row of the front page, in full."""
    client = _client()
    if not client:
        finish()
        return
    _first, pages, error = _whole_page(client, client.home)
    if error:
        kodiutils.ok_dialog(error, "Could not open the front page")
        finish()
        return
    sections = _sections_of(pages)
    if not sections:
        for page in pages:
            sections.extend(epg.any_rows(page))
    section = next((s for s in sections if s.title == name), None)
    if section is None and token:
        section = epg.Section(name, [], token)
    if section is None:
        kodiutils.notify("%s is no longer on the front page"
                         % (name or "That row"))
        finish()
        return
    _add_items(_learned(client, name, _follow_pages(client, section)))


def route_networks():
    """Every network in the lineup, one folder from the front page.

    The Browse tab holds them in a row beside its category chips, and the
    chips are on the front page now, so this is that row and nothing else.
    Two folders to reach a channel was one too many.
    """
    client = _client()
    if not client:
        finish()
        return
    first_page, pages, error = _whole_page(client, client.networks)
    if error:
        kodiutils.ok_dialog(error, "Could not open the networks")
        finish()
        return

    # Whoever opens this has just paid for the tab, so the categories the
    # front page lists are refreshed here rather than by the front page,
    # which never waits on a request.
    categories = api.remember_categories(first_page)
    _cats, networks = epg.browse_rows(first_page)
    kodiutils.log("networks: %d network(s), %d category/ies remembered"
                  % (len(networks.items) if networks else 0, len(categories)))
    if networks is not None:
        _add_items(_follow_pages(client, networks))
        return

    # The capture is the web client's. Should the TV client answer this tab
    # in a container of its own -- as it does the Library -- keep the
    # response: the shape is the only thing that says what to write next.
    kodiutils.log("networks shape: %s" % epg.describe(first_page))
    kodiutils.dump_response("networks-shape.json", first_page)
    kodiutils.log("networks: nothing recognised; listing the tab flat")
    _add_items(epg.parse_items(first_page))


def _networks_sections(pages):
    """The tab's named rows, by container first and by shape second."""
    sections = _sections_of(pages)
    if sections:
        return sections
    rows = []
    for page in pages:
        rows.extend(epg.any_rows(page))
    return rows


def _library_sections(response):
    """(rows, filters, recognised) for a library response.

    The grid readers were written from web-client captures. The TV client
    answers with something else -- 0 rows and 0 filters on a real account --
    so when neither matches, fall back to finding named rows by shape. That
    reader needs no container name, and on the web captures it recovers the
    same rows plus the grid's own "Recordings & purchases".
    """
    rows, filters = epg.parse_library(response)
    if rows or filters:
        return rows, filters, True
    return epg.any_rows(response), [], False


def route_library():
    """Recordings, purchases and scheduled recordings.

    The page answers with its curated rows -- "New in your library", "Most
    watched", "Scheduled recordings" -- and a grid filtered All / Shows /
    Movies / Sports / Events / Purchased. "All" is the library itself, so its
    contents are listed here rather than hidden one click down; everything
    else becomes a folder. Filters the account has nothing under never
    appear: library_filters drops the empty-state cards.
    """
    client = _client()
    if not client:
        finish()
        return
    try:
        response = client.library()
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open your library")
        finish()
        return

    shelves, filters, known = _library_sections(response)
    kodiutils.log("library: %d row(s) and %d filter(s)%s -- %s"
                  % (len(shelves), len(filters),
                     "" if known else " (by shape: no known container)",
                     ", ".join("%s (%d)" % (s.title, len(s.items))
                               for s in shelves + filters) or "nothing"))
    if not known:
        kodiutils.log("library shape: %s" % epg.describe(response))
        kodiutils.dump_response("library-shape.json", response)

    # Any empty tab is worth explaining, not only an entirely empty page:
    # the first time this ran, Scheduled's single item was enough to keep
    # the whole diagnostic quiet while eight tabs listed nothing.
    if any(not section.items for section in filters):
        for line in epg.unreadable_sample(response):
            kodiutils.log("library: %s" % line)
        for line in epg.renderer_sample(response):
            kodiutils.log("library: %s" % line)
        kodiutils.dump_response("library-shape.json", response)

    _list_sections(shelves, "library_section")
    _list_sections(filters[1:], "library_section")

    if filters:
        _add_items(_follow_pages(client, filters[0]))
        return
    if shelves:
        finish("videos")
        return
    # Nothing named a row. List what the page names anyway; the shape log and
    # the dump above say what arrived instead.
    kodiutils.log("library: nothing recognised; listing the page flat")
    items = epg.parse_items(response)
    if not items:
        kodiutils.notify("Nothing in your library yet")
    _add_items(items)


def route_library_section(name, token=""):
    """One row or one filter of the library, in full."""
    client = _client()
    if not client:
        finish()
        return
    try:
        response = client.library()
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open your library")
        finish()
        return

    shelves, filters, _known = _library_sections(response)
    section = next((s for s in shelves + filters if s.title == name), None)
    if section is None and token:
        section = epg.Section(name, [], token)
    if section is None:
        kodiutils.notify("%s is no longer in your library"
                         % (name or "That row"))
        finish()
        return
    _add_items(_learned(client, name, _follow_pages(client, section)))


def _why_not():
    """What to tell someone whose play produced nothing.

    The bridge knows why and used to keep it: an n that could not be signed
    and no runtime to retry it with was shown as "YouTube did not offer a
    DASH manifest", which sent a real Android failure looking for a DASH
    path that was never the problem. The generic line is now only for the
    case it actually describes.
    """
    from lib import sabr_bridge
    said = ""
    try:
        said = sabr_bridge.last_failure()
    except Exception:
        said = ""
    return said or ("YouTube did not offer a DASH manifest for this stream, "
                    "only its own SABR endpoint, which Kodi cannot play.")


def route_play(video_id, label, queue="", selftest=False):
    client = _client()
    if not client:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    def refuse(text, heading, short):
        # Settings > Test connection's play leaves no dialog on screen: it
        # says why to the test instead, at once (lib/selftest.py).
        if selftest:
            kodiutils.log("test play not started: %s" % text)
            from lib import license_proxy
            license_proxy.report_test(license_proxy.TEST_PLAY, False, short)
        else:
            kodiutils.ok_dialog(text, heading)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())

    try:
        _response, item = playback.prepare(
            client, video_id, label=label,
            queue=[v for v in (queue or "").split(",") if v],
            selftest=selftest)
    except api.NotPlayable as exc:
        refuse(str(exc), "Cannot play this", "not playable on this account")
        return
    except (auth.AuthError, api.ApiError) as exc:
        from lib import selftest as test
        refuse(str(exc), "Playback failed", test.shown(exc))
        return

    if item is None:
        said = _why_not()
        refuse(said, "Cannot play this",
               said.split(":")[0][:60] if "signed" in said
               else "no stream could be built")
        return

    xbmcplugin.setResolvedUrl(HANDLE, True, item)


def route_play_movie(browse_id, label):
    """Play a film, whose tile names its page rather than its stream.

    Nothing in a movie tile carries a video id: the navigationEndpoint is a
    browseEndpoint and the menu offers "Go to <title>". The id lives on that
    page, so it is fetched here, on selection, rather than a page being put
    in front of somebody who picked a film to watch it.

    Which of the page's videos is the film is read from the page's order:
    the first playable thing on it. That order is the right one, and the
    second entry is not a trailer -- it is your own recording. John Wick 3
    answered with the film and with "AMC • R • 4w ago", an airing recorded
    a month earlier, in that order. The film is the copy without the ad
    breaks, so first is also best. Every candidate is logged anyway, since
    one page is one page.
    """
    client = _client()
    if not client:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        response = client.browse(browse_id)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (label or browse_id))
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    # A tabbed page keeps what it plays in its own first tab; an untabbed
    # one carries it directly. Either way the film is the first playable
    # thing the page names.
    header = epg.title_header(response)
    if header and browse_id:
        api.remember_meta({browse_id: _page_meta(response, header)})
    tabs = epg.browse_tabs(response, least=1)
    found = []
    for tab in tabs:
        found = [item for item in tab.items if item.playable]
        if found:
            break
    if not found:
        found = [item for item in epg.parse_items(response) if item.playable]
    kodiutils.log("%s: %d playable on the page -- %s"
                  % (label or browse_id, len(found),
                     ", ".join("%s (%s)" % (item.title, item.video_id)
                               for item in found[:6]) or "nothing"))
    if not found:
        kodiutils.log("%s: its page holds -- %s"
                      % (label or browse_id,
                         "; ".join(epg.tab_shapes(response)) or "no tabs"))
        kodiutils.ok_dialog(
            "YouTube TV lists %s but names nothing to play on its page -- it "
            "is probably one to buy. What the page does hold is on the "
            "context menu, under \"Extras and suggested titles\"."
            % (label or "this film"), "Nothing to play")
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    route_play(found[0].video_id, label or found[0].title)


def _page_meta(response, header=None):
    """Everything a title's page says about it, ready for a list item.

    The same dict whether it came from the page just fetched or from what
    was remembered of one, so a listing and a title page show the same
    thing.
    """
    header = header if header is not None else epg.title_header(response)
    about = epg.about_fields(response)
    rating, year = epg.rating_and_year((header or {}).get("secondaryText"))
    # A show's header carries no rating and no runtime -- Rick and Morty's
    # secondaryText is "2013 - Present" and that is all of it. Its episodes
    # carry both, so where the header has nothing they are asked instead.
    episode_rating, runtime = epg.episode_facts(response)
    rating = rating or episode_rating
    meta = {"genres": about.get("genres") or [],
            "directors": about.get("directors") or [],
            "cast": [list(person) for person in epg.cast_of(response)],
            "plot": about.get("description", ""),
            "year": about.get("year") or year,
            "mpaa": rating,
            # Who made it, most particular first. A film names its
            # production companies and its provider; a show names the
            # networks it is on, and that is the closest thing it has.
            "studios": (about.get("companies") or about.get("studio")
                        or about.get("network") or []),
            # A typical episode's, for a show; the film's own, for a film.
            "duration": runtime,
            # "2013 - Present" and "1994 - 2004" say more than a year: one
            # of these shows is still running and the other finished.
            "status": about.get("status", ""),
            "art": epg.title_art(header)}
    for name in ("writers", "producers", "network"):
        if about.get(name):
            meta[name] = about[name]
    if about.get("unknown"):
        kodiutils.log("about says something new -- %s"
                      % "; ".join(about["unknown"]))
    # A page that yields little says what it did send, a few times per run.
    # Keyed on the genres alone, not on the genres and the cast together: a
    # show fetches its cast from the tab that defers it, so requiring both
    # to be empty meant the one case that needed naming -- a show with a
    # cast and no genres -- was the one case that never printed.
    if not meta["genres"] and _BARE[0] < 3:
        _BARE[0] += 1
        kodiutils.log("%s: its about carried [%s]"
                      % (epg.text((header or {}).get("title")) or "a title",
                         "; ".join(about.get("lines") or []) or "nothing"))
    return {key: value for key, value in meta.items() if value}


_BARE = [0]
_REMEMBERED_META = {}
_LOADED_META = [False]


def _meta_for(browse_id):
    """What is remembered about this title, read from disk once per run."""
    if not browse_id:
        return None
    if not _LOADED_META[0]:
        _REMEMBERED_META.update(api.remembered_meta())
        _LOADED_META[0] = True
    return _REMEMBERED_META.get(browse_id)


# Kinds worth a page of their own. A team's page has no cast and no
# genres, and a film that is already known to be a film is still worth
# fetching once for what it is about.
_WORTH_DETAIL = ("MOVIE", "SHOW")


def _learned(client, name, items):
    """Find out what a row's titles are and what they are about.

    Every listing of titles goes through here, because "which screen was
    it?" kept being the answer to why nothing showed. A category fetches no
    pages of its own, and neither do Home's rows or the Library's, so their
    films and shows carried a year and a rating and nothing else however
    well the details were read elsewhere.

    Airings are skipped, being playable already, and so are teams. What is
    fetched is remembered, and it is capped, so a long row fills itself in
    over a few visits rather than in one long wait.
    """
    asked, films = _type_results(client, [epg.Section(name, items)])
    if asked:
        kodiutils.log("%s: asked %d page(s) -- %d film(s) among them"
                      % (name or "that row", asked, films))
    return items


def _cast_behind(client, tabs):
    """A show's cast, from the tab that defers it.

    Found by name, which is what there is: the tab is "LEAD CAST" on a show
    and "Lead cast" on a film, and nothing else about it says what it holds
    until it has been fetched. A tab that is already read is not refetched.
    """
    for tab in tabs:
        if "cast" not in tab.title.lower() or not tab.token:
            continue
        try:
            return epg.cast_of(client.continuation(tab.token))
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log("could not open %s: %s" % (tab.title, exc))
        return []
    return []


def _plays(tabs):
    """The tab holding the thing itself, or None when nothing plays.

    Not tabs[0]. A film nobody has bought has no Watch now items at all, so
    that tab is dropped for holding nothing and Suggested takes its place
    -- and taking the first tab as the one that plays then hid the only
    tab there was. The Blues Brothers came back "beside the one that plays
    -- nothing" with 26 suggestions sitting in it.
    """
    return next((tab for tab in tabs
                 if any(item.playable for item in tab.items)), None)


def route_browse_suggested(browse_id, name, params=""):
    """Everything on a title's page except the thing that plays.

    Reached from the context menu on a film, where it replaced "Go to
    <title>". Rogue One's page is Watch now, About, Lead cast and Suggested,
    of which this addon reads the first and the last, and selecting the film
    already does what the first is for.

    Named for extras as well as suggestions because a title that has them
    should keep them here. Nothing in any capture names a trailer or a bonus
    feature -- neither the search of 2026-08-30 01:00 nor Rogue One's own
    page holds the word -- so what such a title answers with is not
    established. Every tab is logged, so the first title that has any says
    where they live.
    """
    client = _client()
    if not client:
        finish()
        return
    try:
        response = client.browse(browse_id, params or None)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open %s" % (name or browse_id))
        finish()
        return

    # least=1 here, unlike a page being opened. Two tabs are asked for
    # there because one tab is not a menu; here the page is known to be a
    # title's and the question is what else it has. A film nobody has
    # bought leaves exactly one tab standing -- Watch now is dropped for
    # holding nothing, About and Lead cast for naming nowhere to go -- and
    # asking for two threw that one away too.
    tabs = epg.browse_tabs(response, least=1)
    playing = _plays(tabs)
    rest = [tab for tab in tabs if tab is not playing]
    kodiutils.log("%s: beside the one that plays -- %s"
                  % (name or browse_id,
                     ", ".join("%s (%d)" % (t.title, len(t.items))
                               for t in rest) or "nothing"))
    if not rest:
        kodiutils.log("%s: its page holds -- %s"
                      % (name or browse_id,
                         "; ".join(epg.tab_shapes(response)) or "no tabs"))
        kodiutils.notify("%s has nothing else on its page"
                         % (name or "That title"))
        finish()
        return
    if len(rest) == 1:
        _add_items(_follow_pages(client, rest[0]))
        return
    _list_sections(rest, "browse_section",
                   extra={"browse_id": browse_id, "params": params})
    finish()


def route_play_channel(station_id):
    """Play whatever is on this channel now.

    IPTV Manager writes channel urls into a playlist that outlives any one
    programme, so the url it stores names the station and the airing is
    looked up here, at the moment of playing. The same route is what makes a
    channel bookmarkable from inside the addon.
    """
    client = _client()
    if not client:
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    try:
        stations = _fetch_stations(client, hours=2)
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not load the guide")
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return

    station = next((s for s in stations if s.station_id == station_id), None)
    # Three different things, and they were one sentence. A bookmark to a
    # channel the lineup no longer carries was told "nothing is playing
    # right now", which reads as "wait a while" for something that will
    # never come back.
    if not station:
        kodiutils.ok_dialog(
            "This channel is not in the lineup any more, so there is nothing "
            "to play on it. If it is bookmarked, the bookmark is stale.",
            "Channel not found")
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    if not station.now:
        kodiutils.ok_dialog(
            "The guide lists no programme on %s right now." % station.name,
            "Nothing on now")
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    if not station.now.video_id:
        # Counted separately in the guide diagnostics for the same reason:
        # a channel whose current programme carries no watchEndpoint is not
        # a channel with nothing on it.
        kodiutils.ok_dialog(
            "%s is showing \"%s\", but the guide names no stream for it -- "
            "this usually means the channel is not in your plan."
            % (station.name, station.now.title), "Cannot play this")
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())
        return
    route_play(station.now.video_id, station.name)


def route_iptv(what, port):
    """Answer service.iptv.manager on the socket it just opened."""
    if not port:
        kodiutils.log_error("iptv manager: called with no port")
        return
    from lib import iptv
    manager = iptv.IPTVManager(port)
    if what == "channels":
        manager.send_channels()
    else:
        manager.send_epg()


def route_multiview_pick(video_id, label=""):
    """One channel of a multiview, full screen, as the official app's lens
    does: the mosaic's player answer lists its channels
    (compositeVideoConfig.sourceConfigs[].videoId), each the channel's own
    live airing -- the id the guide plays -- so picking one plays that."""
    client = _client()
    if not client:
        return
    try:
        response = client.player(video_id, api.new_cpn())
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not open the multiview")
        return
    sources = (((response.get("playerConfig") or {})
                .get("compositeVideoConfig") or {}).get("sourceConfigs") or [])
    ids = [s.get("videoId") for s in sources if s.get("videoId")]
    if len(ids) < 2:
        kodiutils.notify("%s is not a multiview" % (label or "This"))
        return
    from lib import sabr_bridge
    names = sabr_bridge._channel_names(ids)
    labels = [names.get(v) or "Channel %d" % (n + 1)
              for n, v in enumerate(ids)]
    pick = xbmcgui.Dialog().select("Watch one channel", labels)
    if pick < 0:
        return
    kodiutils.log("multiview: playing %s on its own" % labels[pick])
    xbmc.executebuiltin("PlayMedia(%s)" % url(
        action="play", video_id=ids[pick], label=labels[pick]))


# YouTube TV's own Settings > Privacy, as its living-room app (ytvlr) does
# them: an empty request to the endpoint each setting names. Read off the
# app's command table 2026-12-07 -- UNPLUGGED_PRIVACY_CLEAR_WATCH_HISTORY and
# UNPLUGGED_PRIVACY_CLEAR_SEARCH_HISTORY, form {}.
_CLEAR = {
    "watch": ("history/clear_watch_history", "watch history",
              "This removes everything you have watched from YouTube TV: "
              "Resume watching empties and recommendations start over. "
              "It cannot be undone."),
    "search": ("history/clear_search_history", "search history",
               "This forgets everything you have searched for on YouTube "
               "TV. It cannot be undone."),
}


def route_clear_history(what):
    endpoint, name, warning = _CLEAR.get(what, (None, None, None))
    if not endpoint:
        return
    if not xbmcgui.Dialog().yesno("YouTube TV: clear %s?" % name, warning):
        return
    client = _client()
    if not client:
        return
    try:
        response = client.call(endpoint, {})
    except (auth.AuthError, api.ApiError) as exc:
        kodiutils.ok_dialog(str(exc), "Could not clear the %s" % name)
        return
    said = epg.action_text(response)
    kodiutils.log("%s -> %s" % (endpoint, said or ", ".join(sorted(response))))
    kodiutils.notify(said or ("%s cleared" % name.capitalize()))


def route_export_oauth():
    """Show the YOUTUBETV_OAUTH secret the repository's online check needs.

    tools/smoke_test.py signs in the way this add-on does: a Google API
    project and a refresh token. Both are here, the project from wherever
    oauth.credentials() finds it -- this add-on's settings, the YouTube
    add-on's, or the build -- and the token from the stored sign-in. The
    refresh token only works with the project that minted it, which is the
    one credentials() answers with as long as nothing has changed since.

    Shown, and kept in the profile for copying off the box, but never
    logged: logs get shared, and this is the account.
    """
    import json
    import os
    from lib import oauth
    client_id, secret = oauth.credentials()
    refresh_token = oauth.load().get("refresh_token") or ""
    missing = [what for what, value in (
        ("no Google API project is set up", client_id and secret),
        ("this add-on is not signed in", refresh_token)) if not value]
    if missing:
        kodiutils.ok_dialog("Nothing to export yet: %s. Log in first, then "
                            "try again." % " and ".join(missing),
                            "Export sign-in")
        return
    blob = json.dumps({"client_id": client_id, "client_secret": secret,
                       "refresh_token": refresh_token}, separators=(",", ":"))
    path = os.path.join(kodiutils.profile_dir(), "youtubetv_oauth.json")
    try:
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                  "w") as handle:
            handle.write(blob)
        saved = "It is also saved, readable only by you, as\n%s\n\n" % path
    except Exception as exc:
        kodiutils.log_error("export sign-in: could not save the file: %s"
                            % type(exc).__name__)
        saved = ""
    kodiutils.log("export sign-in: shown on screen%s; the values are not "
                  "logged" % (" and saved to the profile" if saved else ""))
    xbmcgui.Dialog().textviewer(
        "YOUTUBETV_OAUTH",
        "On GitHub: the repository's Settings > Secrets and variables > "
        "Actions > New repository secret. Name it YOUTUBETV_OAUTH and paste "
        "this whole line as its value:\n\n%s\n\n%s"
        "Anyone who has this line can use your YouTube TV account. Paste it "
        "only into GitHub's secret settings -- never into an issue, a chat "
        "or a log. Signing out of the add-on does not cancel it; removing "
        "the app's access at myaccount.google.com/connections does."
        % (blob, saved))


def test_connection():
    """Settings > Test connection: checks that YouTube TV answers here and
    shows a report without private data (lib/selftest.py)."""
    from lib import selftest
    name = kodiutils.localize(30103)
    # The play at the end takes one of the account's streams: asked first.
    with_playback = bool(xbmcgui.Dialog().yesno(name,
                                                kodiutils.localize(30105)))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps = []

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 9), step)
        return not progress.iscanceled()

    try:
        failed, report = selftest.run(on_step, with_playback)
    finally:
        progress.close()
    kodiutils.log("test, %d failed:\n%s" % (failed, report))
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


def main():
    params = dict(parse_qsl(sys.argv[2][1:])) if len(sys.argv) > 2 else {}
    action = params.get("action")

    if action == "test_connection":
        # A settings action: no directory to end.
        test_connection()
    elif action in ("login", "signin"):
        # "signin" is what it was called until 2027.1.2.
        route_login()
        return
    elif action == "export_oauth":
        route_export_oauth()
    elif action == "in_library":
        route_in_library(params.get("browse_id", ""), params.get("name", ""))
    elif action == "reminder":
        route_reminder(params.get("browse_id", ""), params.get("name", ""))
    elif action == "follow":
        route_follow(params.get("browse_id", ""), params.get("name", ""),
                     params.get("on") == "1")
    elif action == "multiview_pick":
        route_multiview_pick(params.get("video_id", ""), params.get("label", ""))
    elif action == "clear_history":
        route_clear_history(params.get("what", ""))
    elif action == "signout":
        route_signout()
        return
    elif action == "channels":
        route_channels()
        return
    elif action == "guide":
        route_guide()
        return
    elif action == "station":
        route_station(params.get("station_id", ""), params.get("name", ""))
        return
    elif action == "home":
        route_home()
        return
    elif action == "home_row":
        route_home_row(params.get("name", ""), params.get("token", ""))
        return
    elif action == "library":
        route_library()
        return
    elif action == "library_section":
        route_library_section(params.get("name", ""),
                              params.get("token", ""))
        return
    elif action == "search":
        route_search()
        return
    elif action == "search_row":
        route_search_row(params.get("query", ""), params.get("name", ""),
                         params.get("token", ""))
        return
    elif action == "networks":
        route_networks()
        return
    elif action == "browse":
        route_browse(params.get("browse_id", ""), params.get("name", ""),
                     params.get("params", ""))
        return
    elif action == "browse_suggested":
        route_browse_suggested(params.get("browse_id", ""),
                               params.get("name", ""),
                               params.get("params", ""))
        return
    elif action == "browse_section":
        route_browse_section(params.get("browse_id", ""),
                             params.get("name", ""), params.get("params", ""),
                             params.get("token", ""))
        return
    elif action == "season":
        route_season(params.get("browse_id", ""), params.get("name", ""),
                     params.get("params", ""), params.get("token", ""))
        return
    elif action == "dvr":
        # RunPlugin, not a directory: nothing to draw, and the listing the
        # menu was opened from stays where it is.
        route_dvr(params.get("browse_id", ""), params.get("name", ""),
                  params.get("on") == "1")
        return
    elif action == "play":
        route_play(params.get("video_id", ""), params.get("label", ""),
                   params.get("queue", ""), params.get("selftest") == "1")
        return
    elif action == "play_movie":
        route_play_movie(params.get("browse_id", ""), params.get("label", ""))
        return
    elif action == "play_channel":
        route_play_channel(params.get("station_id", ""))
        return
    elif action in ("iptv_channels", "iptv_epg"):
        # RunPlugin, not a directory: there is no handle to finish and
        # nothing to draw. The answer goes back over IPTV Manager's socket.
        route_iptv(action.split("_", 1)[1], params.get("port", ""))
        return

    route_root()


if __name__ == "__main__":
    main()
