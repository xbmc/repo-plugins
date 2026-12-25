import datetime

import xbmc

from resources.lib import library_snapshot, mdblist_api, sync_payload, sync_state
from resources.lib.utils import JSONRPCError, jsonrpc_request

CATEGORY = "ratings"
JOURNAL_CATEGORY = "rated"


def _now_iso():
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


# --- push: Kodi -> MDBList -----------------------------------------------

def _movie_item(movie):
    return {"type": "movie", "ids": movie["ids"], "rating": movie["userrating"]}


def _episode_item(episode):
    return {
        "type": "episode", "show_ids": episode["show_ids"],
        # Sent as the nested episode's "ids", so MDBList rates the episode
        # with that id even where the library numbers it differently from TMDb
        "episode_ids": episode.get("episode_ids") or {},
        "season": episode["season"], "episode": episode["episode"],
        "rating": episode["userrating"],
    }


def _canonical_key(record):
    if record["dbtype"] == "movie":
        return library_snapshot.canonical_movie_key(record["ids"])
    return library_snapshot.canonical_episode_key(record["show_ids"], record["season"], record["episode"])


def _current_rated_items(snapshot):
    items = {}
    for movie in library_snapshot.iter_movies(snapshot):
        if movie["userrating"] > 0:
            key = library_snapshot.canonical_movie_key(movie["ids"])
            if key:
                items[key] = _movie_item(movie)
    for episode in library_snapshot.iter_episodes(snapshot):
        if episode["userrating"] > 0:
            key = library_snapshot.canonical_episode_key(episode["show_ids"], episode["season"], episode["episode"])
            if key:
                items[key] = _episode_item(episode)
    return items


def _push_add(items):
    sync_payload.push_items(CATEGORY, "/sync/ratings", "rating", items)


def _push_remove(items):
    sync_payload.push_items_remove(CATEGORY, "/sync/ratings/remove", items)


def _rating_changed(known_item, item):
    return known_item.get("rating") != item.get("rating")


def push(snapshot, allow_remove=False):
    """allow_remove: see sync_payload.diff_and_reconcile."""
    current = _current_rated_items(snapshot)
    return sync_payload.diff_and_reconcile(
        CATEGORY, current, _push_add, _push_remove, value_changed=_rating_changed, allow_remove=allow_remove,
        find_in_library=lambda item: library_snapshot.find_known_item(snapshot, item), keep_deleted=True,
    )


def push_single(record, added=False):
    """Immediate push for one item -- see watched_sync.push_single. Used both
    by the live VideoLibrary.OnUpdate listener (Kodi's native rate dialog) and
    by player_monitor's own rating-prompt flow, so the two don't duplicate
    payload-building logic or double-push the same rating.

    Returns False only when the item genuinely couldn't be pushed (no id this
    addon can map to a provider -- e.g. an anime movie with only a kitsu id).
    Returns {} for "nothing to do, already in sync" and a populated dict when
    something was actually pushed -- callers must not treat every non-False
    result as "pushed" (confirmed bug: player_monitor.save_mdblist_rating
    used to report success even when this returned None for the unmapped-id
    case, with no distinction from the harmless already-in-sync no-op).

    added: see watched_sync.push_single."""
    key = _canonical_key(record)
    if not key:
        return False

    known_item = sync_state.get_known_items(CATEGORY).get(key)
    rating = record["userrating"]

    if rating > 0:
        item = _movie_item(record) if record["dbtype"] == "movie" else _episode_item(record)
        if known_item and known_item.get("rating") == rating:
            return {}
        _push_add([item])
        return {"pushed_add": 1}

    if not known_item:
        return {}
    if added:
        sync_state.merge_known_items(CATEGORY, {}, [key])
        return {}
    _push_remove([known_item])
    return {"pushed_remove": 1}


# --- pull: MDBList -> Kodi ---------------------------------------------------
# No local "rated at" timestamp exists in Kodi, so unlike watched status this
# is not true last-write-wins. Instead a pull never writes over a Kodi rating
# that differs from the one last synced (known items): that is a change not
# sent yet -- the activity check and the pulls after a scan or at start pull
# without pushing first -- and the next push sends it. Local wins.

def _read_rating(record):
    """The item's current rating in Kodi, or None if Kodi no longer has it.
    Raises JSONRPCError if the query itself fails."""
    if record["dbtype"] == "movie":
        details = jsonrpc_request(
            "VideoLibrary.GetMovieDetails", {"movieid": record["dbid"], "properties": ["userrating"]},
        ).get("moviedetails")
    else:
        details = jsonrpc_request(
            "VideoLibrary.GetEpisodeDetails", {"episodeid": record["dbid"], "properties": ["userrating"]},
        ).get("episodedetails")
    if not details:
        return None
    return details.get("userrating") or 0


def _set_rating(record, rating):
    """Returns whether Kodi saved it -- one item Kodi refuses is logged and
    skipped, not left to fail the whole sync."""
    params = {"userrating": rating}
    try:
        if record["dbtype"] == "movie":
            jsonrpc_request("VideoLibrary.SetMovieDetails", dict(params, movieid=record["dbid"]))
        else:
            jsonrpc_request("VideoLibrary.SetEpisodeDetails", dict(params, episodeid=record["dbid"]))
    except JSONRPCError as exception:
        xbmc.log(
            "MDBList Sync: Kodi couldn't save rating for {} '{}' (dbid {}), skipped - {}".format(
                record["dbtype"], record.get("title"), record["dbid"], exception),
            level=xbmc.LOGWARNING,
        )
        return False
    return True


def _new_pull_changes(known=None):
    """Known-items changes from one pull run: what it rated (upserts) and
    unrated (removed) in Kodi -- see _record_pulled -- and the items Kodi
    refused a rating for (retry, by key), for the next pull to retry alone.
    known: the known items at the start of the run (see _changed_locally)."""
    return {"upserts": {}, "removed": set(), "retry": {}, "known": known or {}}


def _changed_locally(match, changes):
    """Whether Kodi's rating differs from the one last synced: a change not
    sent yet, which a pull mustn't overwrite."""
    if changes is None:
        return False
    key = _canonical_key(match)
    if not key:
        return False
    if key in changes["upserts"]:
        synced = changes["upserts"][key].get("rating") or 0
    elif key in changes["removed"]:
        synced = 0
    else:
        synced = (changes["known"].get(key) or {}).get("rating") or 0
    return match["userrating"] != synced


def _record_pulled(changes, record, rating):
    """Records what an applied pull change makes MDBList and Kodi agree on, in
    the known-items state. Without it the next push diffs a pulled rating as a
    new local one and pushes it back -- undoing a later remote change."""
    if changes is None:
        return
    key = _canonical_key(record)
    if not key:
        return
    if rating > 0:
        updated = dict(record, userrating=rating)
        changes["upserts"][key] = _movie_item(updated) if record["dbtype"] == "movie" else _episode_item(updated)
        changes["removed"].discard(key)
    else:
        changes["removed"].add(key)
        changes["upserts"].pop(key, None)


def _persist_pull_changes(changes):
    """Saves and clears the collected changes -- called before the watermark
    advances, and again (a no-op then) from a finally, so an error on a later
    item doesn't lose what earlier items already changed in Kodi."""
    if changes["upserts"] or changes["removed"]:
        sync_state.merge_known_items(CATEGORY, changes["upserts"], list(changes["removed"]))
        changes["upserts"].clear()
        changes["removed"].clear()


def _apply_rating(match, rating, changes):
    if not match:
        return False
    if match["userrating"] == rating:
        # Already matches (e.g. applied by an earlier, interrupted pull): still
        # record it as synced
        _record_pulled(changes, match, rating)
        return False
    if _changed_locally(match, changes):
        xbmc.log(
            "MDBList Sync: ratings pull skipped {} '{}' - rated in Kodi since the last sync, sent on the next one".format(
                match["dbtype"], match.get("title")),
            level=xbmc.LOGDEBUG,
        )
        return False
    try:
        current = _read_rating(match)
    except JSONRPCError:
        # Same as a refused write: retried alone by the next pull
        current = match["userrating"]
    if current is None:
        xbmc.log(
            "MDBList Sync: ratings pull skipped {} '{}' - no longer in the library".format(match["dbtype"], match.get("title")),
            level=xbmc.LOGDEBUG,
        )
        return False
    if current != match["userrating"]:
        # Rated in Kodi after the snapshot, during this sync: newer, so it
        # wins, and the next push sends it. Narrows the window to this read
        # and the write below; doesn't close it.
        xbmc.log(
            "MDBList Sync: ratings pull skipped {} '{}' - rated in Kodi during this sync, sent on the next one".format(
                match["dbtype"], match.get("title")),
            level=xbmc.LOGDEBUG,
        )
        return False
    if not _set_rating(match, rating):
        # Not recorded as synced, so nothing is pushed back; the next pull
        # retries this item alone (an incremental one has moved past it)
        key = _canonical_key(match)
        if changes is not None and key:
            changes["retry"][key] = {"rating": rating, "kodi_rating": match["userrating"]}
        return False
    # Keep the snapshot current, so a later entry for this item in the same
    # batch (rated, then un-rated) compares against this state
    match["userrating"] = rating
    _record_pulled(changes, match, rating)
    return True


def _apply_movie_rating(snapshot, ids, rating, changes=None):
    return _apply_rating(library_snapshot.find_movie_match(snapshot, ids), rating, changes)


def _apply_episode_rating(snapshot, show_ids, season, episode, rating, episode_ids=None, changes=None):
    match = library_snapshot.find_episode_match(snapshot, show_ids, season, episode, episode_ids)
    return _apply_rating(match, rating, changes)


def _pull_full(snapshot, server_time):
    changes = _new_pull_changes(sync_state.get_known_items(CATEGORY))
    try:
        return _pull_full_apply(snapshot, server_time, changes)
    finally:
        _persist_pull_changes(changes)


def _pull_full_apply(snapshot, server_time, changes):
    # extended=None (full, not ids_only) -- MDBList's ids_only ratings response
    # only carries the episode's own tmdb id, not season/episode/show, so it
    # can't be matched against the Kodi library the way ids_only works for /sync/watched.
    data = mdblist_api.fetch_sync_items("/sync/ratings", extended=None)
    xbmc.log(
        "MDBList Sync: ratings full pull fetched {} movies, {} episodes from MDBList".format(
            len(data.get("movies", [])), len(data.get("episodes", []))
        ),
        level=xbmc.LOGDEBUG,
    )

    applied = 0

    for entry in data.get("movies", []):
        ids = (entry.get("movie") or {}).get("ids") or {}
        if ids and _apply_movie_rating(snapshot, ids, entry.get("rating") or 0, changes):
            applied += 1

    for entry in data.get("episodes", []):
        episode = entry.get("episode") or {}
        show_ids = (episode.get("show") or {}).get("ids") or {}
        if show_ids and _apply_episode_rating(
            snapshot, show_ids, episode.get("season"), episode.get("number"), entry.get("rating") or 0,
            episode.get("ids"), changes,
        ):
            applied += 1

    _persist_pull_changes(changes)
    # Stored before the cursor moves, so an interrupted run can't move it
    # without them
    sync_state.add_retry_items(CATEGORY, changes["retry"])
    sync_state.set_synced_at(CATEGORY, server_time or _now_iso())
    return {"pulled_applied": applied, "mode": "full"}


def _pull_incremental(snapshot, entries, server_time):
    changes = _new_pull_changes(sync_state.get_known_items(CATEGORY))
    try:
        return _pull_incremental_apply(snapshot, entries, server_time, changes)
    finally:
        _persist_pull_changes(changes)


def _pull_incremental_apply(snapshot, entries, server_time, changes):
    applied = 0
    skipped_type = 0
    for entry in entries:
        if entry.get("category") != JOURNAL_CATEGORY:
            continue

        ids = entry.get("ids") or {}
        rating = entry.get("rating") or 0 if entry.get("status") != "removed" else 0

        if entry.get("item_type") == "movie":
            if _apply_movie_rating(snapshot, ids, rating, changes):
                applied += 1
        elif entry.get("item_type") == "episode":
            episode_ids = library_snapshot.journal_episode_ids(entry)
            if _apply_episode_rating(snapshot, ids, entry.get("season"), entry.get("episode"), rating, episode_ids, changes):
                applied += 1
        else:
            skipped_type += 1

    if skipped_type:
        xbmc.log(
            "MDBList Sync: ratings incremental pull skipped {} journal entries with unhandled item type".format(
                skipped_type
            ),
            level=xbmc.LOGDEBUG,
        )

    _persist_pull_changes(changes)
    # The cursor moves past a rating Kodi refused to save: the next pull
    # retries that item alone. Stored first, so an interrupted run can't move
    # the cursor without it.
    sync_state.add_retry_items(CATEGORY, changes["retry"])
    sync_state.set_synced_at(CATEGORY, server_time or _now_iso())
    return {"pulled_applied": applied, "mode": "incremental"}


def _records_by_key(snapshot):
    records = {}
    for record in list(library_snapshot.iter_movies(snapshot)) + list(library_snapshot.iter_episodes(snapshot)):
        key = _canonical_key(record)
        if key:
            records[key] = record
    return records


def _pull_retry(snapshot, retry):
    """Retries the ratings Kodi refused in an earlier pull, and only them:
    reads MDBList's ratings and applies the entry for each stored item whose
    Kodi rating is still the one it had then (anything else is a change made
    in Kodi since, which the push sends), or the un-rate for one the list no
    longer has. No other rating is touched. A second refusal isn't kept: one
    rating Kodi always refuses would otherwise be fetched for on every pull.
    Returns how many it applied."""
    data = mdblist_api.fetch_sync_items("/sync/ratings", extended=None)
    remote = {}
    for entry in data.get("movies", []):
        ids = (entry.get("movie") or {}).get("ids") or {}
        match = library_snapshot.find_movie_match(snapshot, ids) if ids else None
        if match:
            remote[_canonical_key(match)] = entry.get("rating") or 0
    for entry in data.get("episodes", []):
        episode = entry.get("episode") or {}
        show_ids = (episode.get("show") or {}).get("ids") or {}
        match = library_snapshot.find_episode_match(
            snapshot, show_ids, episode.get("season"), episode.get("number"), episode.get("ids"),
        ) if show_ids else None
        if match:
            remote[_canonical_key(match)] = entry.get("rating") or 0

    changes = _new_pull_changes(sync_state.get_known_items(CATEGORY))
    applied = 0
    records = _records_by_key(snapshot)
    try:
        for key, item in retry.items():
            record = records.get(key)
            if not record or record["userrating"] != item.get("kodi_rating"):
                continue
            if _apply_rating(record, remote.get(key, 0), changes):
                applied += 1
    finally:
        _persist_pull_changes(changes)
    sync_state.remove_retry_items(CATEGORY, retry.keys())
    xbmc.log("MDBList Sync: ratings pull retried {} items, applied {}".format(len(retry), applied), level=xbmc.LOGDEBUG)
    return applied


def pull(snapshot, server_time):
    """server_time: see watched_sync.pull -- a server-provided watermark,
    not the client's own clock."""
    since = sync_state.get_synced_at(CATEGORY)
    if not since:
        xbmc.log("MDBList Sync: ratings pull has no cursor - running full pull", level=xbmc.LOGDEBUG)
        return _pull_full(snapshot, server_time)

    # 1.3.18 asked for a full pull to retry a refused rating; the item is
    # retried alone now, and a full pull isn't needed for it
    if sync_state.get_full_reconcile_pending(CATEGORY):
        sync_state.set_full_reconcile_pending(CATEGORY, False)

    retried = 0
    retry = sync_state.get_retry_items(CATEGORY)
    if retry:
        retried = _pull_retry(snapshot, retry)

    journal = mdblist_api.fetch_journal(since=since)
    if journal.get("requires_full_sync"):
        xbmc.log(
            "MDBList Sync: ratings pull cursor {} is outside journal retention - running full pull".format(since),
            level=xbmc.LOGDEBUG,
        )
        result = _pull_full(snapshot, server_time)
    else:
        entries = journal.get("entries", [])
        xbmc.log(
            "MDBList Sync: ratings pull cursor {} - running incremental pull ({} journal entries)".format(
                since, len(entries)
            ),
            level=xbmc.LOGDEBUG,
        )
        result = _pull_incremental(snapshot, entries, server_time)
    if retried:
        result["pulled_applied"] = result.get("pulled_applied", 0) + retried
    return result
