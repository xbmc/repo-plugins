"""The on-demand store: Filmpremier's genres and their films, the film search, the rented titles."""

import xbmc
import xbmcgui
import xbmcplugin

from resources.lib import kodiutil
from resources.lib import provider
from resources.lib.data import continuelist
from resources.lib.data import guidedata
from resources.lib.data import storetitles
from resources.lib.util import isotime
from resources.lib.util import localtime
from resources.lib.views import listing
from resources.lib.views import rows

_s = kodiutil.string
# Filmpremier in the web player's menu, by its title there.
FILMPREMIER = "FILMPREMIER"
# Kodi's movie genre icons (the ones Estuary shows a genre with), used only if the pack is enabled.
GENRE_ICONS = "resource.images.moviegenreicons.transparent"
# The pack's icons (version 0.0.6), by the genre names Kodi gives them, matched case-insensitively to a
# rail's English name (see provider.store.Store.rails); and the rails named otherwise that have one.
GENRE_ICON_NAMES = (
    "Action Adventure Animation Biography Children Christmas Comedy Crime Documentary Drama Family Fantasy "
    "History Holiday Horror Kids Music Musical Mystery Romance Sci-Fi Sport Thriller War Western"
).split()
GENRE_ICON_ALIASES = {"romantic": "Romance", "concert": "Music"}
# An offer's line by its transaction type (see client.title_offers); and the currencies' names, as the web player has them.
OFFER_LINES = {"Rent": 30288, "Purchase": 30289, "Subscription": 30290}
CURRENCIES = {"HUF": "Ft"}


class StoreViews:
    """The on-demand store (see views.routes).

    :param call: the plugin call (see views.call.Call)
    """

    def __init__(self, call):
        self._call = call

    def do_filmpremier(self):
        """List Filmpremier as the web player's page: the film search first, then its genres (its rails) as folders."""
        page = self._page(FILMPREMIER)
        if page is None:
            return self._gone()
        search = rows.menu_item(kodiutil.kodi_string(137), "DefaultAddonsSearch.png")
        xbmcplugin.addDirectoryItem(self._call.handle, self._call.url(action="film_search_ask"), search, isFolder=False)
        icons = xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % GENRE_ICONS)
        for rail in self._call.client.store_rails(page):
            li = rows.menu_item(rail["title"], genre_icon(rail["name"]) if icons else "DefaultGenre.png")
            url = self._call.url(action="rail", page=page["page_id"], page_title=page["title"], rail=rail["id"])
            xbmcplugin.addDirectoryItem(self._call.handle, url, li, isFolder=True)
        xbmcplugin.endOfDirectory(self._call.handle)

    def do_rail(self):
        """List a page of one of Filmpremier's genres (see _list_rail)."""
        params = self._call.params
        page = {"page_id": params["page"], "title": params["page_title"]}
        rail = next((r for r in self._call.client.store_rails(page) if r["id"] == params["rail"]), None)
        if rail is None:  # the page has it no more (a Kodi favourite of it, say)
            return self._gone()
        return self._list_rail(rail, [_s(30282), rail["title"]])

    def do_featured(self):
        """List a page of a front page slide's rail (a main menu row, see MainMenu), as a genre's (see _list_rail)."""
        rail_id = self._call.params["rail"]
        featured = next((f for f in self._call.client.store_featured() if f["rail"]["id"] == rail_id), None)
        if featured is None:  # the slide is gone (the gift films' after 12-28): a Kodi favourite of it, say
            return self._gone()
        return self._list_rail(featured["rail"], [featured["title"]])

    def _list_rail(self, rail, category):
        """List a page of a rail's films, as Kodi's film lists: those that do not play now greyed, a next page row last.

        :param category: where the list is, for the skin's breadcrumb (see rows.set_category)
        """
        rows.set_category(self._call.handle, category, typed=True)
        offset = int(self._call.params.get("offset") or 0)
        found, following = self._call.client.store_titles(rail, offset)
        self._list_titles([storetitles.from_asset(a) for a in found], fresh=self._rented_ids())
        if following >= 0:
            self._next_page(dict(self._call.params, offset=following))
        self._end()

    def do_episodes(self):
        """List an on-demand series' season (see ProgrammeViews.do_seasons) as Kodi's episodes, played as the store's films.

        One that does not play now is greyed and "Not available" (see title_item).
        """
        params, handle = self._call.params, self._call.handle
        number = int(params.get("number") or 0)
        name = params.get("name") or ""
        rows.set_category(handle, [_s(30282), name, params.get("season_name") or ""], typed=True)
        episodes = self._call.client.season(params["id"], params["season"], number)
        titles = [storetitles.from_episode(episode) for episode in episodes]
        watches = self._call.client.watch_actions(storetitles.on_demand_ids(titles))
        self._call.laps("watch actions")
        positions = positions_of(self._call.client)
        for episode, title in zip(episodes, titles):
            watch = watches.get(title["id"])
            li = title_item(title, watch, {"plot": episode.get("plot")}, None, positions.get(title["id"]))
            tag = li.getVideoInfoTag()
            tag.setMediaType("episode")
            tag.setTvShowTitle(name)
            tag.setSeason(number)
            if str(episode.get("number") or "").isdigit():
                tag.setEpisode(int(episode["number"]))
                li.setLabel("%s. %s" % (episode["number"], li.getLabel()))  # as its web page's list
            xbmcplugin.addDirectoryItem(handle, title_url(self._call, title, watch), li, isFolder=False)
        xbmcplugin.setContent(handle, "episodes")
        rows.right_labels_from_production_code(handle)
        xbmcplugin.endOfDirectory(handle)

    def do_film_search_ask(self):
        """Ask for the text to search films by (Kodi's keyboard), then list what is found (see do_film_search)."""
        text = xbmcgui.Dialog().input(kodiutil.kodi_string(137))
        if text:
            xbmc.executebuiltin("Container.Update(%s)" % self._call.url(action="film_search", text=text))

    def do_film_search(self):
        """List the films found, as the web search's "Film" tab.

        On-demand ones as in a rail; those on the channels are picked from their airings.
        """
        params = self._call.params
        rows.set_category(self._call.handle, [_s(30282), params["text"]], typed=True)
        offset = int(params.get("offset") or 0)
        found, more = self._call.client.search_films(params["text"], offset)
        self._list_titles([storetitles.from_search(m) for m in found], fresh=self._rented_ids())
        if more:
            self._next_page(dict(params, offset=offset + len(found)))
        self._end()

    def do_rentals(self):
        """List the rented titles that play now (the web's "Kikölcsönzött tartalmaim").

        Each says when it stops, the soonest first.
        """
        client = self._call.client
        rented = [storetitles.from_asset(a) for a in client.rented_titles()]
        watches = client.watch_actions([t["id"] for t in rented], fresh={t["id"] for t in rented})
        self._call.laps("titles")
        playing = [pair for pair in storetitles.as_one(rented, watches) if pair[1]]
        self._add_rows(storetitles.by_end(playing))
        self._end()

    def do_store_unavailable(self):
        """Say how a greyed title would play, as the channels outside the subscription say it: its offers, with their prices.

        Taken on the Telekom TV GO website, not here. Asked only now: a list has its titles' watch actions alone.
        """
        self._call.decline_play()
        try:
            offers = self._call.client.title_offers(self._call.params["program"])
        except provider.ApiError as e:
            kodiutil.log("the title's offers are unknown: %s" % e)
            offers = []
        lines = [line for line in (offer_line(o) for o in offers) if line]
        text = "\n".join([_s(30285)] + lines) if lines else rows.not_available()
        xbmcgui.Dialog().ok(kodiutil.name(), text)

    def _page(self, title):
        """Return the web player's page of this menu title; None if its menu has it no more."""
        categories, _ = self._call.client.store_categories()
        return next((c for c in categories if c.get("title") == title), None)

    def _gone(self):
        """Say what was asked for is not there any more, and end the list as failed."""
        xbmcgui.Dialog().notification(kodiutil.name(), rows.not_available())
        self._call.end(False)

    def _rented_ids(self):
        """Return the rented titles' ids: their kept "does not play" is asked again (rented since)."""
        return {a["id"] for a in self._call.client.rented_titles()}

    def _list_titles(self, titles, fresh=()):
        """Add rows for these titles with their watch actions (see storetitles.as_one).

        A programme on the channels has none: it plays from its airings; nor has a series: its seasons open.
        """
        watches = self._call.client.watch_actions(storetitles.on_demand_ids(titles), fresh=fresh)
        self._call.laps("watch actions")
        self._add_rows(storetitles.as_one(titles, watches))

    def _add_rows(self, pairs):
        """Add a row for each (title, watch action) (see TitleRows.add)."""
        client = self._call.client
        favourites = {item.get("id") for item in client.watchlist()} if client.authed else None
        cast_kinds = kodiutil.cast_kinds()
        pages = listing.pages(self._call, [(title["kind"], title["id"]) for title, _ in pairs], full=bool(cast_kinds))
        cast = rows.cast_of(pages, cast_kinds)
        added = TitleRows(self._call, [title for title, _ in pairs])
        for title, watch in pairs:
            key = (title["kind"], title["id"])
            favourite = None if favourites is None else title["id"] in favourites
            added.add(title, watch, pages.get(key) or {}, cast.get(key), favourite)

    def _next_page(self, params):
        li = rows.menu_item(_s(30284), "DefaultFolder.png")
        xbmcplugin.addDirectoryItem(self._call.handle, self._call.url(**params), li, isFolder=True)

    def _end(self):
        # Kodi's film views (posters, info, its sorts); on the right when a title stops playing.
        xbmcplugin.setContent(self._call.handle, "movies")
        rows.right_labels_from_production_code(self._call.handle)
        xbmcplugin.endOfDirectory(self._call.handle)


class TitleRows:
    """Adds the store's title rows to a list (see title_item), with what they share asked once.

    :param call: the plugin call (see views.call.Call)
    :param titles: those to be added: their trailers are looked up (see provider.store.Store.with_trailers)
    """

    def __init__(self, call, titles):
        self._call = call
        self._positions = positions_of(call.client)
        # Kept with the watch actions already asked: no call of their own.
        self._trailers = call.client.with_trailers(storetitles.on_demand_ids(titles))

    def add(self, title, watch, page, title_cast, favourite=None, year_in_label=False):
        """Add a title's row: played, picked from its airings, its seasons, or greyed.

        :param favourite: whether it is a favourite programme (its context menu says so); None without a login
        :param year_in_label: as title_item's
        """
        trailer = trailer_url(self._call, title) if title["id"] in self._trailers else None
        li = title_item(title, watch, page, title_cast, self._positions.get(title["id"]), trailer, year_in_label)
        if favourite is not None:
            li.addContextMenuItems([favourite_menu(self._call, title, favourite)])
        url = title_url(self._call, title, watch)
        xbmcplugin.addDirectoryItem(self._call.handle, url, li, isFolder=storetitles.is_series(title))


def positions_of(client):
    """Return {program id: the account's position} in on-demand titles (see continuelist.on_demand)."""
    marks = continuelist.on_demand(client.bookmarks(details=True)) if client.authed else []
    return {m["program_id"]: m for m in marks}


def title_url(call, title, watch):
    """Return a title row's click: played, picked from its airings, its seasons, or its offers said (see do_store_unavailable)."""
    if storetitles.is_series(title):  # its seasons, as a favourite series' (see ProgrammeViews.do_seasons)
        return call.url(action="seasons", id=title["id"], on_demand=1)
    if storetitles.on_channels(title):  # its airings to pick from, as a favourite's (see ProgrammeViews.do_pick)
        return call.url(action="pick", id=title["id"], kind="program")
    if not watch:
        return call.url(action="store_unavailable", program=title["id"])
    # Kodi's own "Resume" or "Play" says where it starts (see guidedata.kodi_answer).
    return call.url(action="vod", program=title["id"], title=title["title"], then=guidedata.KODI_RESUME)


def trailer_url(call, title):
    """Return a title's trailer's address: Kodi's film information plays it from its "Trailer" (see PlayViews.do_trailer)."""
    return call.url(action="trailer", program=title["id"], title=title["title"])


def favourite_menu(call, title, favourite):
    """Return a title's context menu item: onto the favourite programmes, or off them (see ProgrammeViews.do_watch)."""
    url = call.url(action="watch", id=title["id"], kind=title["kind"], on=0 if favourite else 1)
    return kodiutil.kodi_string(14077 if favourite else 14076), "RunPlugin(%s)" % url


def genre_icon(name):
    """Return Kodi's movie genre icon of a rail's English name; Kodi's own genre icon if the pack has none."""
    icon = GENRE_ICON_ALIASES.get(name.lower()) or next((n for n in GENRE_ICON_NAMES if n.lower() == name.lower()), None)
    return "resource://%s/%s.png" % (GENRE_ICONS, icon) if icon else "DefaultGenre.png"


def title_item(title, watch, page, title_cast, position, trailer=None, year_in_label=False):
    """Return a title's row: a film of Kodi's, greyed and "Not available" when it does not play now.

    One that plays says on its right until when; one on the channels, that it is on them. A series is a
    TV show of Kodi's, never greyed: its episodes say whether they play.

    :param page: its info page (its plot); {} without one
    :param title_cast: its cast (see rows.set_credits); None without one
    :param position: the account's position in it; None without one
    :param trailer: its trailer's address (see trailer_url); None without one
    :param year_in_label: the year after the title, in a list that is not one of Kodi's film views (which show it themselves)
    """
    label = rows.film_title(title["title"] or "?", title["year"]) if year_in_label else title["title"] or "?"
    playable = bool(watch) or storetitles.on_channels(title) or storetitles.is_series(title)
    li = xbmcgui.ListItem(label if playable else rows.greyed(rows.with_note(label, rows.not_available())), offscreen=True)
    rows.set_art(li, {"poster": title["poster"], "fanart": title["fanart"], "thumb": title["poster"]})
    tag = li.getVideoInfoTag()
    tag.setTitle(title["title"])
    tag.setMediaType("tvshow" if storetitles.is_series(title) else "movie")
    if title["year"]:
        tag.setYear(title["year"])
    tag.setPlot(page.get("plot") or "")
    tag.setGenres(page.get("genres") or [])
    if trailer:  # Kodi's film information then has its "Trailer" button
        tag.setTrailer(trailer)
    rows.set_credits(tag, title_cast)
    rows.set_mpaa(tag, title["ratings"])
    if watch:
        rows.set_length(tag, int(watch.get("runtime_seconds") or 0))
        if position:
            tag.setResumePoint(float(position.get("time_seconds") or 0), float(position.get("runtime_seconds") or 0))
        if watch.get("end"):
            tag.setProductionCode(_s(30286) % localtime.local_date(isotime.stamp(watch["end"])))
    elif storetitles.on_channels(title):
        tag.setProductionCode(_s(30287))
    # Played here: a playable row (Kodi asks "Resume" itself); the others are actions, as the pickers.
    li.setProperty("IsPlayable", "true" if watch else "false")
    rows.hide_kodi_favourites(li)
    return li


def offer_line(offer):
    """Return an offer's line ("Rent: 699 Ft, 2 nap (SD)", "FilmKlub subscription: 1500 Ft/month"); None for another kind."""
    string = OFFER_LINES.get(offer.get("transaction_type"))
    if not string or offer.get("price") is None:
        return None
    price = "%g %s" % (float(offer["price"]), CURRENCIES.get(offer.get("currency"), offer.get("currency") or ""))
    if offer["transaction_type"] == "Subscription":
        return _s(string) % (offer.get("package_name") or "", price.strip())
    line = _s(string) % ", ".join(filter(None, [price.strip(), offer.get("content_expiry_message")]))
    return "%s (%s)" % (line, offer["quality"]) if offer.get("quality") else line
