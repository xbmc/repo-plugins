"""The on-demand store's titles as the lists show them, a film's HD and SD as one.

From a rail, the rentals, the film search, the favourite programmes or a series' season.

kind: "program" (a film, an episode) or "series" (its seasons open, see ProgrammeViews.do_seasons).
"""

from resources.lib.data import guidedata
from resources.lib.util import isotime

# A favourite programme's playback type when it is an on-demand title ("Kódjátszma", seen 2026-12-23).
ON_DEMAND = "VOD"
# A rail's series' content type ("Mindentudás Egyeteme", seen 2026-12-23).
SERIES = "Series"


def from_asset(asset):
    """Return a rail's or the rentals' title: {"id", "title", "year", "poster", "fanart", "ratings", "stations", "kind"}."""
    thumbnails = asset.get("layout_thumbnails") or {}
    return {
        "id": asset["id"],
        "title": asset.get("title") or "",
        "year": _year(asset.get("release_year")),
        "poster": asset.get("portraitThumbnail") or thumbnails.get("portrait"),
        "fanart": thumbnails.get("landscape") or asset.get("thumbnail"),
        "ratings": asset.get("ratings"),
        "stations": [],
        "kind": "series" if asset.get("content_type") == SERIES else "program",
    }


def from_watchlist(item):
    """Return an on-demand favourite programme (see is_on_demand) as from_asset: the list has no poster, its id's is used."""
    return {
        "id": item["id"],
        "title": item.get("name") or "",
        "year": _year(item.get("release_year")),
        "poster": guidedata.poster("program", item["id"]),
        "fanart": item.get("image_url"),
        "ratings": item.get("ratings"),
        "stations": [],
        "kind": "program",
    }


def is_on_demand(item):
    """Return whether a favourite programme is an on-demand title (a Filmpremier film): played from the store."""
    return item.get("playback_type") == ON_DEMAND


def from_search(movie):
    """Return a film the search found, as from_asset; "stations" lists the channels of a programme on them."""
    return {
        "id": movie["id"],
        "title": movie.get("name") or "",
        "year": _year(movie.get("release_year")),
        # Not every found film has one: its id's poster then (see guidedata.poster).
        "poster": movie.get("poster_image_url") or guidedata.poster("program", movie["id"]),
        "fanart": movie.get("thumbnail"),
        "ratings": movie.get("ratings"),
        "stations": movie.get("station_ids") or [],
        "kind": "program",
    }


def from_episode(episode):
    """Return an episode of a season (see personal.Personal.season) as from_asset: it plays as the store's films."""
    return {
        "id": episode["id"],
        "title": episode.get("name") or "",
        "year": _year(episode.get("year")),
        "poster": episode.get("poster"),
        "fanart": episode.get("poster"),
        "ratings": episode.get("ratings"),
        "stations": [],
        "kind": "program",
    }


def is_series(title):
    """Return whether a title is a series: its seasons open, it has no watch action of its own."""
    return title["kind"] == "series"


def on_demand_ids(titles):
    """Return the ids of the titles that play as the store's (see Store.watch_actions): no series, none on the channels."""
    return [title["id"] for title in titles if not on_channels(title) and not is_series(title)]


def on_channels(title):
    """Return whether a title is a programme on the channels, not an on-demand one: it plays from its airings."""
    return bool(title["stations"])


def as_one(titles, watches):
    """Return [(title, its watch action or None)], a film's HD and SD titles as one: the one that plays, else the first.

    The store lists a film's HD and SD versions as two titles of one name and year (seen 2026-12-23:
    "Toy Story 5", whose HD title does not play while the SD one does). Of two that play, the first
    (the provider lists the HD one first). A programme on the channels is never one with an on-demand title.

    :param watches: {program id: its watch action or None} (see provider.store.Store.watch_actions)
    """
    picked, order = {}, []
    for title in titles:
        key = (title["title"], title["year"], on_channels(title))
        watch = watches.get(title["id"])
        if key not in picked:
            order.append(key)
            picked[key] = (title, watch)
        elif watch and not picked[key][1]:
            picked[key] = (title, watch)
    return [picked[key] for key in order]


def by_end(pairs):
    """Return (title, watch action) pairs in the order they stop playing, the soonest first."""
    return sorted(pairs, key=lambda pair: isotime.stamp(pair[1]["end"]) if pair[1].get("end") else float("inf"))


def _year(value):
    return int(value) if str(value or "").isdigit() else None
