"""Pulls the positions titles were paused at on other devices (opt-in). Apart
from the watched and ratings sync: it only ever sets the resume point and
date of an unwatched title, and remembers nothing. Sending them is scrobbling's job."""
import collections

import xbmc

from resources.lib import mdblist_api
from resources.lib.mdblist_api import MDBListApiError
from resources.lib.sync_core import TitleIndex
from resources.lib.utils import JSONRPCError, jsonrpc_request, local_time_to_utc_iso, utc_iso_to_local_time

# Kodi's own default for keeping a position. Without it, a title only sampled
# here would come back from MDBList, which keeps any position.
MIN_POSITION_SECONDS = 180
# In percent. Within it, it's most likely this device's own pause.
TOLERANCE = 1

# Without streamdetails, runtime is 0 when only the file says how long it is
_PROPERTIES = ["playcount", "lastplayed", "resume", "runtime", "streamdetails"]


def _title(kind, ids, season=None, episode=None, episode_ids=None, record=None):
    def known(values):
        return {provider: value for provider, value in (values or {}).items() if value not in (None, "")}

    return {"type": kind, "ids": known(ids), "season": season, "episode": episode, "episode_ids": known(episode_ids), "record": record}


def _library(snapshot):
    """The library's titles. Not those in a file with several episodes: it has
    one position, which is in none of them in particular."""
    episodes_in = collections.Counter(record["file"] for record in snapshot["episode_records"] if record["file"])
    return TitleIndex(
        [_title("movie", record["ids"], record=record) for record in snapshot["movie_records"]]
        + [_title("episode", record["show_ids"], record["season"], record["episode"], record["episode_ids"], record)
           for record in snapshot["episode_records"] if episodes_in[record["file"]] <= 1])


def _paused_title(row):
    if row.get("movie"):
        return _title("movie", row["movie"].get("ids"))
    episode = row.get("episode") or {}
    return _title("episode", (row.get("show") or {}).get("ids"), episode.get("season"), episode.get("number"), episode.get("ids"))


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _set(record, progress, paused_at):
    # Read again, not from the snapshot: the watched sync just ran
    kind = record["dbtype"]
    name, item = "Movie" if kind == "movie" else "Episode", {kind + "id": record["dbid"]}
    details = jsonrpc_request("VideoLibrary.Get{}Details".format(name), dict(item, properties=_PROPERTIES)).get(kind + "details") or {}
    resume = details.get("resume") or {}
    # Only a resume point has the file's real length
    total = _number(resume.get("total")) or _number(details.get("runtime"))
    position = round(total * progress / 100)
    if details.get("playcount") or position < MIN_POSITION_SECONDS:
        return False
    if (local_time_to_utc_iso(details.get("lastplayed")) or "") >= paused_at:
        return False
    if abs(100 * _number(resume.get("position")) / total - progress) <= TOLERANCE:
        return False
    # As if paused here: lists of what's in progress are sorted by the date
    jsonrpc_request("VideoLibrary.Set{}Details".format(name), dict(
        item, resume={"position": position, "total": total}, lastplayed=utc_iso_to_local_time(paused_at)))
    return True


def pull(snapshot):
    """Returns how many resume points were set, or None if MDBList failed:
    logged, not raised, as it must not fail the rest of the sync."""
    try:
        rows = mdblist_api.request("GET", "/sync/playback")
        if not isinstance(rows, list):
            raise MDBListApiError("Malformed response from /sync/playback")
    except MDBListApiError as exception:
        xbmc.log("MDBList Sync: resume points not read - {}".format(exception), level=xbmc.LOGWARNING)
        return None

    library, applied = _library(snapshot) if rows else None, 0
    for row in rows:
        progress, paused_at = _number(row.get("progress")), (row.get("paused_at") or "").replace(" ", "T")[:19]
        if not (0 < progress < 100 and paused_at):
            continue
        for title in library.find(_paused_title(row)):
            try:
                applied += _set(title["record"], progress, paused_at)
            except JSONRPCError as exception:
                xbmc.log("MDBList Sync: Kodi couldn't save the resume point of {} - {}".format(title["record"]["title"], exception),
                         level=xbmc.LOGWARNING)
    return applied
