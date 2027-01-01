import xbmc

from resources.lib import media_info
from resources.lib.sync_core import KEY_ORDER as PROVIDER_PRIORITY
from resources.lib.utils import fix_unique_ids, jsonrpc_request


MOVIE_PROPERTIES = ["title", "year", "uniqueid", "playcount", "lastplayed", "resume", "userrating", "dateadded", "file"]
TVSHOW_PROPERTIES = ["title", "uniqueid"]
EPISODE_PROPERTIES = [
    "title", "season", "episode", "tvshowid", "uniqueid",
    "playcount", "lastplayed", "resume", "userrating", "dateadded", "file",
]
# The collection push's media info (see media_info.py) comes from a separate,
# paged streamdetails query: stream lists make every row much bigger, and a
# failure there must only leave media info unknown, never fail the snapshot
# that watched/ratings sync share.
MEDIA_PAGE_SIZE = 500

# MDBList only ever sends tmdb/tvdb for an episode's own id (nested "ids"
# under /sync/watched's full-pull "episode" object, or flat
# episode_tmdb_id/episode_tvdb_id in /sync/journal rows) -- no imdb/trakt/
# mdblist episode id exists in either API shape.
EPISODE_ID_PROVIDER_PRIORITY = ("tmdb", "tvdb")


def resume_position(details):
    """The item's resume point in seconds, from its "resume" property: above
    0 when its last play stopped partway (Kodi then moves lastplayed but
    leaves playcount as it was)."""
    resume = details.get("resume") or {}
    try:
        return float(resume.get("position") or 0)
    except (TypeError, ValueError):
        return 0.0


def movie_record(movie):
    """A movie as JSON-RPC gives it, as a record; None without a usable id."""
    ids = fix_unique_ids(movie.get("uniqueid", {}), "movie")
    if not ids:
        return None
    return dict({"dbtype": "movie", "dbid": movie.get("movieid"), "ids": ids}, **_record_fields(movie))


def episode_record(episode, show_ids):
    # The episode's own id (if any) describes this one specific episode --
    # tried before falling back to show id + season/episode number, since it's
    # immune to shows that renumber seasons/episodes differently across
    # metadata scrapers (common for anime).
    return dict({
        "dbtype": "episode", "dbid": episode.get("episodeid"), "show_ids": show_ids,
        "episode_ids": fix_unique_ids(episode.get("uniqueid", {}), "episode"),
        "season": episode.get("season"), "episode": episode.get("episode"),
    }, **_record_fields(episode))


def _record_fields(details):
    return {
        "title": details.get("title"),
        "playcount": details.get("playcount") or 0,
        "lastplayed": details.get("lastplayed") or None,
        "resume_position": resume_position(details),
        "userrating": details.get("userrating") or 0,
        "dateadded": details.get("dateadded") or None,
        "file": details.get("file") or None,
    }


def read_movie(dbid):
    details = jsonrpc_request("VideoLibrary.GetMovieDetails", {"movieid": dbid, "properties": MOVIE_PROPERTIES}).get("moviedetails")
    return movie_record(details) if details else None


def read_show_of(episode_dbid):
    """The dbid of an episode's show."""
    details = jsonrpc_request("VideoLibrary.GetEpisodeDetails", {"episodeid": episode_dbid, "properties": ["tvshowid"]})
    return (details.get("episodedetails") or {}).get("tvshowid")


def read_episodes(show_dbid):
    """The records of a show's episodes, none if it has no usable id."""
    show = jsonrpc_request("VideoLibrary.GetTVShowDetails", {"tvshowid": show_dbid, "properties": ["uniqueid"]}).get("tvshowdetails") or {}
    show_ids = fix_unique_ids(show.get("uniqueid", {}), "show")
    if not show_ids:
        return []
    episodes = jsonrpc_request("VideoLibrary.GetEpisodes", {"tvshowid": show_dbid, "properties": EPISODE_PROPERTIES}).get("episodes") or []
    return [episode_record(episode, show_ids) for episode in episodes]


def _movies():
    return jsonrpc_request("VideoLibrary.GetMovies", {"properties": MOVIE_PROPERTIES}).get("movies") or []


def _media_by_dbid(method, result_key, id_key):
    """{dbid: media fields} from paged streamdetails queries. Media info is a
    bonus: what was read is kept even if the library changed while paging, and
    a failed page just leaves the rest unknown."""
    media, start, first_total = {}, 0, None
    try:
        while True:
            result = jsonrpc_request(method, {
                "properties": ["streamdetails"],
                "limits": {"start": start, "end": start + MEDIA_PAGE_SIZE},
            })
            rows = result.get(result_key) or []
            for row in rows:
                media[row.get(id_key)] = media_info.from_streamdetails(row.get("streamdetails"))
            start += MEDIA_PAGE_SIZE
            total = (result.get("limits") or {}).get("total", 0)
            first_total = total if first_total is None else first_total
            if not rows or start >= total:
                if total != first_total or len(media) != total:
                    xbmc.log("MDBList Sync: library changed while reading media info, some of it may be missing",
                             level=xbmc.LOGINFO)
                return media
    except Exception as e:
        xbmc.log("MDBList Sync: media info query failed, leaving the rest unknown - {}".format(e), level=xbmc.LOGWARNING)
        return media


def _tvshow_ids_by_dbid():
    shows = jsonrpc_request("VideoLibrary.GetTVShows", {"properties": TVSHOW_PROPERTIES}).get("tvshows") or []
    result = {}
    for show in shows:
        ids = fix_unique_ids(show.get("uniqueid", {}), "show")
        if ids:
            result[show.get("tvshowid")] = ids
    return result


def _episodes():
    return jsonrpc_request("VideoLibrary.GetEpisodes", {"properties": EPISODE_PROPERTIES}).get("episodes") or []


def build_snapshot(include_media=False):
    """Full local library snapshot used to match remote sync state against
    Kodi library rows: movies and episodes, each indexed by every canonical
    external id they carry (movies) or their parent show carries (episodes),
    combined with season/episode number.

    TV shows/seasons are intentionally not tracked as their own units here --
    Kodi has no directly writable "show watched"/"show rating" field beyond
    what's derived from its episodes, so watched/ratings/collection sync all
    operate at movie+episode granularity, same as live scrobbling already does.
    """
    # The id indexes keep one record per id; "movie_records"/"episode_records"
    # keep every library entry, so two files of the same title (e.g. a 4K and
    # a 1080p version) both reach the collection push as copies.
    snapshot = {"movie": {}, "episode": {}, "movie_records": [], "episode_records": []}

    movie_media = _media_by_dbid("VideoLibrary.GetMovies", "movies", "movieid") if include_media else {}
    for movie in _movies():
        record = movie_record(movie)
        if not record:
            continue
        ids = record["ids"]
        record["media"] = movie_media.get(movie.get("movieid")) or {}
        snapshot["movie_records"].append(record)
        for provider, value in ids.items():
            snapshot["movie"]["{}:{}".format(provider, value)] = record

    show_ids_by_dbid = _tvshow_ids_by_dbid()

    episode_media = _media_by_dbid("VideoLibrary.GetEpisodes", "episodes", "episodeid") if include_media else {}
    for episode in _episodes():
        show_ids = show_ids_by_dbid.get(episode.get("tvshowid"))
        if not show_ids:
            continue
        record = episode_record(episode, show_ids)
        season, episode_number, episode_ids = record["season"], record["episode"], record["episode_ids"]
        record["media"] = episode_media.get(episode.get("episodeid")) or {}
        snapshot["episode_records"].append(record)
        for provider, value in show_ids.items():
            key = "{}:{}:{}:{}".format(provider, value, season, episode_number)
            snapshot["episode"][key] = record
        for provider in EPISODE_ID_PROVIDER_PRIORITY:
            value = episode_ids.get(provider)
            if value not in (None, ""):
                snapshot["episode"]["episode-id:{}:{}".format(provider, value)] = record

    return snapshot


MOVIE_RATING_PROPERTIES = ["title", "uniqueid", "userrating", "dateadded", "file"]
EPISODE_RATING_PROPERTIES = ["title", "season", "episode", "tvshowid", "uniqueid", "userrating", "dateadded", "file"]


def build_ratings_snapshot():
    """Lighter version of build_snapshot() for a frequent local ratings-only
    poll (see sync_orchestrator.check_ratings_local): Kodi's native "Rate" UI
    doesn't reliably announce VideoLibrary.OnUpdate the way marking watched
    does (confirmed -- no notification arrives when rating through the video
    info dialog), so there's no event to react to and this has to poll."""
    snapshot = {"movie_records": [], "episode_records": []}
    for movie in jsonrpc_request("VideoLibrary.GetMovies", {"properties": MOVIE_RATING_PROPERTIES}).get("movies") or []:
        record = movie_record(movie)
        if record:
            snapshot["movie_records"].append(record)

    show_ids_by_dbid = _tvshow_ids_by_dbid()
    episodes = jsonrpc_request("VideoLibrary.GetEpisodes", {"properties": EPISODE_RATING_PROPERTIES}).get("episodes") or []
    for episode in episodes:
        show_ids = show_ids_by_dbid.get(episode.get("tvshowid"))
        if show_ids:
            snapshot["episode_records"].append(episode_record(episode, show_ids))
    return snapshot


def canonical_movie_key(ids):
    for provider in PROVIDER_PRIORITY:
        value = ids.get(provider)
        if value not in (None, ""):
            return "movie:{}:{}".format(provider, value)
    return None


def canonical_episode_key(show_ids, season, episode):
    for provider in PROVIDER_PRIORITY:
        value = show_ids.get(provider)
        if value not in (None, ""):
            return "episode:{}:{}:{}:{}".format(provider, value, season, episode)
    return None


def find_movie_match(snapshot, ids):
    bucket = snapshot.get("movie") or {}
    for provider in PROVIDER_PRIORITY:
        value = ids.get(provider)
        if value in (None, ""):
            continue
        match = bucket.get("{}:{}".format(provider, value))
        if match:
            return match
    return None


def find_episode_match(snapshot, show_ids, season, episode, episode_ids=None):
    """Looks up an episode by its own id first (immune to shows that
    renumber seasons/episodes differently across metadata scrapers),
    falling back to show id + season/episode number."""
    bucket = snapshot.get("episode") or {}

    if episode_ids:
        for provider in EPISODE_ID_PROVIDER_PRIORITY:
            value = episode_ids.get(provider)
            if value in (None, ""):
                continue
            match = bucket.get("episode-id:{}:{}".format(provider, value))
            if match:
                return match

    if season in (None, "") or episode in (None, ""):
        return None
    for provider in PROVIDER_PRIORITY:
        value = show_ids.get(provider)
        if value in (None, ""):
            continue
        match = bucket.get("{}:{}:{}:{}".format(provider, value, season, episode))
        if match:
            return match
    return None


def find_known_item(snapshot, item):
    """The library record of an item remembered in sync state, or None if
    it's no longer in the library."""
    if item.get("type") == "movie":
        return find_movie_match(snapshot, item.get("ids") or {})
    return find_episode_match(
        snapshot, item.get("show_ids") or {}, item.get("season"), item.get("episode"), item.get("episode_ids"))


def iter_movies(snapshot):
    seen = set()
    for record in (snapshot.get("movie") or {}).values():
        if record["dbid"] in seen:
            continue
        seen.add(record["dbid"])
        yield record


def iter_all_movies(snapshot):
    """Every movie library entry, including several entries of the same title
    (iter_movies yields one per id-indexed record)."""
    return iter(snapshot["movie_records"])


def iter_all_episodes(snapshot):
    """Every episode library entry; see iter_all_movies."""
    return iter(snapshot["episode_records"])


def iter_episodes(snapshot):
    seen = set()
    for record in (snapshot.get("episode") or {}).values():
        if record["dbid"] in seen:
            continue
        seen.add(record["dbid"])
        yield record
