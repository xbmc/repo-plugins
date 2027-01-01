"""Two-way sync of watched status and ratings: connects the logic in sync_core,
which explains it, to Kodi, MDBList and the saved state."""
import hashlib
import time

import xbmc

from resources.lib import mdblist_api, sync_core, sync_payload, sync_state
from resources.lib.sync_core import RATINGS, WATCHED
from resources.lib.utils import JSONRPCError, jsonrpc_request, local_time_to_utc_iso, utc_iso_to_local_time

_ENDPOINT = {WATCHED: "/sync/watched", RATINGS: "/sync/ratings"}
_FIELD = {WATCHED: "watched_at", RATINGS: "rating"}
_JOURNAL_CATEGORY = {WATCHED: "watched", RATINGS: "rated"}


def _log(message, level=xbmc.LOGDEBUG):
    xbmc.log("MDBList Sync: {}".format(message), level=level)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


# --- Kodi --------------------------------------------------------------------

def _copy_key(record):
    """Changes when the file is replaced: Kodi can give the new file the old
    one's dbid, so the path and the date it was added are part of it."""
    text = "{}|{}".format(record.get("file"), record.get("dateadded"))
    return "{}:{}:{}".format(record["dbtype"], record["dbid"], hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def _value(category, playcount, lastplayed, rating):
    if category == RATINGS:
        return rating or None
    if not playcount:
        return None
    return (local_time_to_utc_iso(lastplayed) or "")[:19]


def _title(category, record):
    """A Kodi library record as a sync_core title with one copy."""
    watched, movie = category == WATCHED, record["dbtype"] == "movie"
    copy = sync_core.Copy(
        _copy_key(record), _value(category, record.get("playcount"), record.get("lastplayed"), record.get("userrating")),
        # Kodi keeps the playcount per file, and a rating per episode
        partial=watched and (record.get("resume_position") or 0) > 0,
        played_at=local_time_to_utc_iso(record.get("lastplayed")) if watched else None,
        group=record.get("file") if watched and not movie else None, ref=record)
    return {
        "type": record["dbtype"], "ids": record["ids" if movie else "show_ids"], "season": record.get("season"),
        "episode": record.get("episode"), "episode_ids": record.get("episode_ids") or {}, "copies": [copy],
    }


def _titles(category, snapshot):
    return [_title(category, record) for record in snapshot["movie_records"] + snapshot["episode_records"]]


def _describe(title):
    numbers = "" if title["type"] == "movie" else " S{}E{}".format(title["season"], title["episode"])
    return "{}{} {}".format(title["type"], numbers, title["ids"])


class _Library:
    """Kodi's library, changed one entry at a time."""

    def __init__(self, category):
        self.category = category

    def read(self, record):
        """What Kodi has for the entry right now; raises JSONRPCError if it's gone."""
        kind, dbid = record["dbtype"], record["dbid"]
        method = "VideoLibrary.GetMovieDetails" if kind == "movie" else "VideoLibrary.GetEpisodeDetails"
        properties = ["userrating"] if self.category == RATINGS else ["playcount", "lastplayed"]
        details = jsonrpc_request(method, {kind + "id": dbid, "properties": properties}).get(kind + "details") or {}
        return _value(self.category, details.get("playcount"), details.get("lastplayed"), details.get("userrating"))

    def change(self, title, copy, value):
        record = copy.ref
        try:
            if self.read(record) != copy.value:
                _log("{} changed in Kodi during this sync, left for the next one".format(_describe(title)))
                return False, None
            if self.category == RATINGS:
                params = {"userrating": value or 0}
            else:
                params = {"playcount": 0 if value is None else max(record.get("playcount") or 0, 1)}
                if value:
                    params["lastplayed"] = utc_iso_to_local_time(value)
                    if (record.get("resume_position") or 0) > 0 and (local_time_to_utc_iso(record.get("lastplayed")) or "")[:19] <= value[:19]:
                        # Finished elsewhere: nothing left to continue here
                        params["resume"] = {"position": 0, "total": 0}
            method = "VideoLibrary.SetMovieDetails" if record["dbtype"] == "movie" else "VideoLibrary.SetEpisodeDetails"
            jsonrpc_request(method, dict(params, **{record["dbtype"] + "id": record["dbid"]}))
        except JSONRPCError as exception:
            _log("Kodi couldn't save a change for {}, trying again on the next sync - {}".format(_describe(title), exception),
                 xbmc.LOGWARNING)
            return False, None
        try:
            # Not always what was asked for: a date Kodi's local time has twice
            return True, self.read(record)
        except JSONRPCError:
            return True, value


# --- MDBList -----------------------------------------------------------------

def _date(value):
    return (value or "").replace(" ", "T")[:19]


def _remote(category, kind, ids, watched_at, rating, at, season=None, episode=None, episode_ids=None, removed=False):
    def known(values):
        return {provider: value for provider, value in (values or {}).items() if value not in (None, "")}

    title = {"type": kind, "ids": known(ids), "season": season, "episode": episode, "episode_ids": known(episode_ids)}
    return sync_core.Remote(title, None if removed else _remote_value(category, watched_at, rating), _date(at))


def _remote_value(category, watched_at, rating):
    return (_date(watched_at) if category == WATCHED else rating) or None


class Reads:
    """What one run read from MDBList. The same answer has both watches and
    ratings, so syncing the second one needn't ask again."""

    def __init__(self):
        self._since, self._journal, self._states = None, None, {}

    def journal(self, since):
        """The changes since then, or None when they no longer go back that far."""
        if self._since is None or since < self._since or (self._journal is None and since != self._since):
            journal = mdblist_api.fetch_journal(since=since)
            self._since, self._journal = since, None if journal.get("requires_full_sync") else journal["entries"]
        if self._journal is None:
            return None
        return [entry for entry in self._journal if _date(entry.get("action_at")) >= _date(since)]

    def state(self, kind, provider, ids):
        key = (kind, provider, tuple(ids))
        if key not in self._states:
            self._states[key] = mdblist_api.fetch_sync_state(kind, provider, ids)
        return self._states[key]


class _Service:
    """MDBList, see sync_core.TitleSync."""

    def __init__(self, category, reads):
        self.category, self.reads = category, reads

    def read_changes(self, since):
        """The journal's changes. Show and season rows are left out: their
        episodes have rows of their own."""
        journal = self.reads.journal(since)
        if journal is None:
            return None
        changes = [
            _remote(self.category, entry["item_type"], entry.get("ids"), entry.get("value_at") or entry.get("action_at"),
                    entry.get("rating"), entry.get("action_at"), entry.get("season"), entry.get("episode"),
                    {"tmdb": entry.get("episode_tmdb_id"), "tvdb": entry.get("episode_tvdb_id")}, entry.get("status") == "removed")
            for entry in journal
            if entry.get("category") == _JOURNAL_CATEGORY[self.category] and entry.get("item_type") in ("movie", "episode")]
        _log("{} sync since {}: {} changes".format(self.category, since, len(changes)))
        return changes

    def read_all(self):
        # Not ids_only: that has only TMDb ids, and a title can be in the
        # library without one
        data = mdblist_api.fetch_sync_items(_ENDPOINT[self.category], extended=None)
        at = "last_watched_at" if self.category == WATCHED else "rated_at"
        result = [
            _remote(self.category, "movie", (e.get("movie") or {}).get("ids"), e.get("last_watched_at"), e.get("rating"), e.get(at))
            for e in data.get("movies", [])]
        for entry in data.get("episodes", []):
            episode = entry.get("episode") or {}
            result.append(_remote(
                self.category, "episode", (episode.get("show") or {}).get("ids"), entry.get("last_watched_at"),
                entry.get("rating"), entry.get(at), episode.get("season"), episode.get("number"), episode.get("ids")))
        _log("{} sync: {} titles listed".format(self.category, len(result)))
        return result

    def ask(self, kind, provider, ids):
        return {
            str(entry["id"]): (
                _remote_value(self.category, entry.get("last_watched_at"), entry.get("rating")),
                _date(entry.get("last_watched_at" if self.category == WATCHED else "rated_at")))
            for entry in self.reads.state(kind, provider, ids)}

    def send(self, changes, remove):
        """Sends changes of one type: all with a value, or all cleared."""
        fields = [{} if remove else {_FIELD[self.category]: change["value"] or None} for change in changes]
        if changes[0]["type"] == "movie":
            payload = {"movies": [dict(ids=change["ids"], **field) for change, field in zip(changes, fields)]}
        else:
            payload = {"shows": sync_payload.build_shows_payload([
                (change["ids"], change["season"], change["episode"],
                 dict(field, ids=change["episode_ids"]) if change["episode_ids"] else field)
                for change, field in zip(changes, fields)])}
        reply = mdblist_api.push_sync_items(_ENDPOINT[self.category] + ("/remove" if remove else ""), payload)
        failed = sync_payload.rejected_items(reply, changes)
        for change in failed:
            _log("{} write rejected for {}".format(self.category, _describe(change)), xbmc.LOGWARNING)
        return failed


# --- the saved state ---------------------------------------------------------

class _Store:
    """The state of one category, for the account linked when it was first read."""

    def __init__(self, category):
        self.category, self.link = category, None

    def read(self):
        seen, queue, synced_at, link = sync_state.get_titles_state(self.category)
        if self.link is None:
            self.link = link
        return seen, queue, synced_at

    def save(self, update):
        sync_state.save_titles_state(self.category, update, self.link)


def _sync(category, reads=None):
    return sync_core.TitleSync(category, _Service(category, reads or Reads()), _Store(category))


# --- what the add-on uses ----------------------------------------------------

def sync(category, snapshot, server_time, reads):
    """server_time: MDBList's own time from /sync/last_activities.
    reads: a Reads() for both categories of one run.
    Returns the push and pull counts, or None when there was no library to
    sync."""
    engine, titles = _sync(category, reads), _titles(category, snapshot)
    if category == RATINGS:
        # Kodi doesn't say whether the user cleared a rating or refreshing the
        # title lost it. So it's never removed on MDBList, which is asked for it.
        seen = engine.store.read()[0]
        lost = {title["copies"][0].key for title in titles if sync_core.has_lost(title, seen)}
        if lost:
            engine.store.save(sync_core.StateUpdate({key: dict(seen[key], ask=True) for key in lost}))
    counts = engine.sync(_Library(category), titles, server_time)
    if counts is None:
        _log("{} sync skipped, the library is empty".format(category))
        return None
    push = {"pushed_add": counts.added, "pushed_remove": counts.removed}
    if counts.rejected:
        push["rejected"] = counts.rejected
    return (
        push,
        {"pulled_applied": counts.applied, "mode": "full" if counts.full else "incremental"},
    )


def push(category, changes):
    """Queues changes just made in Kodi and sends them. Raises MDBListApiError
    when that fails: the next sync does it then.

    changes: [(library record, when it was changed)], in order."""
    engine = _sync(category)
    queued = engine.queue([(_title(category, record), at) for record, at in changes])
    if queued:
        _log("live {}: {}".format(category, ", ".join("{} {}".format(_describe(change), change["value"]) for change in queued)))
        engine.send(queued)


def has_queued(category):
    return bool(sync_state.get_titles_state(category)[1])


def has_rating_changes(snapshot):
    """Whether something in the library got another rating since the last sync,
    or lost it, without asking MDBList. Not before the first one, which reads
    all."""
    seen, _, synced_at, _ = sync_state.get_titles_state(RATINGS)
    if not synced_at:
        return False
    for title in _titles(RATINGS, snapshot):
        copy = title["copies"][0]
        if sync_core.title_key(title) and copy.value != (seen.get(copy.key) or {}).get("value"):
            return True
    return False


def rate(title, rating, keep, send=True):
    """Sends a rating given in the add-on's own prompt.

    keep: whether ratings are synced, so one that can't be sent now is by the
    next sync. send: False to leave it to that.
    Returns whether MDBList has it already."""
    engine, at = _sync(RATINGS), now()
    change = sync_core.queued_change(title, rating, at)
    if keep:
        try:
            engine.queue_rating(title, rating, at)
        except sync_state.SyncStateError as exception:
            _log("rating not queued - {}".format(exception), xbmc.LOGWARNING)
            keep = False
    if keep and not send:
        return False
    try:
        rejected = bool(engine.service.send([change], False))
        if rejected and not keep:
            raise mdblist_api.MDBListApiError("MDBList rejected the rating")
    except mdblist_api.MDBListApiError as exception:
        if not keep:
            raise
        _log("rating not sent, the next sync does it - {}".format(exception), xbmc.LOGWARNING)
        return False
    if keep:
        try:
            engine.store.save(sync_core.StateUpdate(rejected=[change]) if rejected else sync_core.StateUpdate(done=[change]))
        except sync_state.SyncStateError as exception:
            # The next sync sends the same again
            _log("rating sent but not recorded - {}".format(exception), xbmc.LOGWARNING)
    return not rejected
