import datetime

import xbmc

from resources.lib import library_snapshot, mdblist_api, sync_payload, sync_state
from resources.lib.utils import JSONRPCError, jsonrpc_request, local_time_to_utc_iso, parse_datetime, utc_iso_to_local_time

CATEGORY = "watched"


def _now_iso():
    return datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_api_datetime(value):
    # Kodi's lastplayed is naive local time; MDBList expects UTC.
    return local_time_to_utc_iso(value)


def _remote_ts_normalized(value):
    if not value:
        return None
    return value.replace(" ", "T")[:19]


# --- push: Kodi -> MDBList -----------------------------------------------

def _movie_item(movie):
    return {"type": "movie", "ids": movie["ids"], "watched_at": _to_api_datetime(movie["lastplayed"])}


def _episode_item(episode):
    return {
        "type": "episode", "show_ids": episode["show_ids"],
        "episode_ids": episode.get("episode_ids") or {},
        "season": episode["season"], "episode": episode["episode"],
        "watched_at": _to_api_datetime(episode["lastplayed"]),
    }


def _describe(record):
    if record["dbtype"] == "movie":
        return "movie '{}' ({})".format(record.get("title"), _canonical_key(record))
    return "episode '{}' ({})".format(record.get("title"), _canonical_key(record))


def _canonical_key(record):
    if record["dbtype"] == "movie":
        return library_snapshot.canonical_movie_key(record["ids"])
    return library_snapshot.canonical_episode_key(record["show_ids"], record["season"], record["episode"])


def _rewatch_in_progress(record, item, known_item):
    """Whether a title MDBList has as watched was started again and stopped
    partway: still watched (playcount > 0), with a resume point, and a
    lastplayed after the synced watch. Kodi moves lastplayed when a play
    stops partway and leaves playcount as it was, so the push would send
    that stop as a new watch. The synced watch stands until the play
    finishes (which clears the resume point) or the item is unwatched."""
    if not known_item or record["playcount"] <= 0 or (record.get("resume_position") or 0) <= 0:
        return False
    known, current = known_item.get("watched_at"), item.get("watched_at")
    if not current:
        return False
    return not known or (current[:19] > known[:19] and _watched_at_changed(known_item, item))


def _current_watched_items(snapshot, known=None):
    """The items to have as watched on MDBList: each one with a playcount, at
    its lastplayed -- or, started again and stopped partway, at the watch last
    synced for it (see _rewatch_in_progress). known: the synced items."""
    known = known or {}
    items = {}
    for record in list(library_snapshot.iter_movies(snapshot)) + list(library_snapshot.iter_episodes(snapshot)):
        if record["playcount"] <= 0:
            continue
        key = _canonical_key(record)
        if not key:
            continue
        item = _movie_item(record) if record["dbtype"] == "movie" else _episode_item(record)
        items[key] = known[key] if _rewatch_in_progress(record, item, known.get(key)) else item
    return items


def _push_add(items):
    # Tracks what MDBList couldn't identify: a full pull mustn't take its
    # absence from MDBList's list for an unwatch
    sync_payload.push_items(CATEGORY, "/sync/watched", "watched_at", items, track_unmatched=True)


def _push_remove(items):
    sync_payload.push_items_remove(CATEGORY, "/sync/watched/remove", items)


# A rewatch moves lastplayed by far more than this. Smaller differences are
# drift, not a new watch -- e.g. up to 1.3.10 a pulled date could be written
# back a second early, and <1.3.8 didn't record it, so the saved state of an
# upgraded install still differs from Kodi by a few seconds per item.
WATCHED_AT_TOLERANCE_SECONDS = 60

# Up to 1.3.16 lastplayed was converted to UTC with today's offset, so a
# watch from the other side of DST was saved an hour off what it converts
# to now. A difference of exactly an hour is that, not a rewatch.
DST_SHIFT_SECONDS = 3600


def _watched_at_changed(known_item, item):
    known, current = known_item.get("watched_at"), item.get("watched_at")
    if known == current:
        return False
    try:
        delta = parse_datetime(known[:19], "%Y-%m-%dT%H:%M:%S") - parse_datetime(current[:19], "%Y-%m-%dT%H:%M:%S")
    except (TypeError, ValueError):
        return True
    seconds = abs(delta.total_seconds())
    return seconds > WATCHED_AT_TOLERANCE_SECONDS and abs(seconds - DST_SHIFT_SECONDS) > WATCHED_AT_TOLERANCE_SECONDS


def push(snapshot, allow_remove=False):
    """Membership diff, plus a value-changed check on watched_at so a rewatch
    that only updates lastplayed (membership unchanged) is still re-pushed by
    the full diff, not just by the live push from /scrobble/stop.

    allow_remove: see sync_payload.diff_and_reconcile."""
    current = _current_watched_items(snapshot, sync_state.get_known_items(CATEGORY))
    return sync_payload.diff_and_reconcile(
        CATEGORY, current, _push_add, _push_remove, value_changed=_watched_at_changed, allow_remove=allow_remove,
        find_in_library=lambda item: library_snapshot.find_known_item(snapshot, item), keep_deleted=True,
    )


def push_single(record, added=False):
    """Immediate push for one item, triggered by a live VideoLibrary.OnUpdate
    notification (Kodi's native "mark as watched"/"mark as unwatched", not
    just our own scrobble flow). _push_add/_push_remove persist sync_state
    for this one item as part of pushing it -- see
    sync_payload.push_items/push_items_remove.

    Returns False only when the item genuinely couldn't be pushed (no id this
    addon can map to a provider). Returns {} for "nothing to do, already in
    sync" and a populated dict when something was actually pushed -- see
    ratings_sync.push_single, same contract, fixed for the same reason.

    added: the item was just added to the library, e.g. a replaced file. Kodi
    starts it unwatched, which isn't the user unwatching it: the synced watch
    is dropped from sync state and MDBList keeps it."""
    key = _canonical_key(record)
    if not key:
        return False

    known_item = sync_state.get_known_items(CATEGORY).get(key)
    is_watched = record["playcount"] > 0

    if is_watched:
        item = _movie_item(record) if record["dbtype"] == "movie" else _episode_item(record)
        if known_item and not _watched_at_changed(known_item, item):
            return {}
        if _rewatch_in_progress(record, item, known_item):
            # Started again and stopped partway: still the watch MDBList has
            return {}
        _push_add([item])
        xbmc.log("MDBList Sync: live push marked {} watched".format(_describe(record)), level=xbmc.LOGDEBUG)
        return {"pushed_add": 1}

    if not known_item:
        return {}
    if added:
        sync_state.merge_known_items(CATEGORY, {}, [key])
        return {}
    _push_remove([known_item])
    xbmc.log("MDBList Sync: live push marked {} unwatched".format(_describe(record)), level=xbmc.LOGDEBUG)
    return {"pushed_remove": 1}


# --- pull: MDBList -> Kodi -------------------------------------------------

def _same_second(a, b):
    """Kodi's lastplayed strings ("YYYY-MM-DD HH:MM:SS", naive local time --
    compared as Kodi returns them, no timezone conversion) to the second;
    empty and missing are the same."""
    return (a or "")[:19] == (b or "")[:19]


def _changed_since(expected, current):
    """Whether an item's watched state in Kodi, as (playcount, lastplayed),
    differs from what a pull decided on -- e.g. re-watched, or marked
    unwatched, after the snapshot."""
    return (expected[0] or 0) != (current[0] or 0) or not _same_second(expected[1], current[1])


def _read_watch_state(record):
    """The item's current (playcount, lastplayed) in Kodi, or None if Kodi no
    longer has it. Raises JSONRPCError if the query itself fails."""
    if record["dbtype"] == "movie":
        details = jsonrpc_request(
            "VideoLibrary.GetMovieDetails",
            {"movieid": record["dbid"], "properties": ["playcount", "lastplayed"]},
        ).get("moviedetails")
    else:
        details = jsonrpc_request(
            "VideoLibrary.GetEpisodeDetails",
            {"episodeid": record["dbid"], "properties": ["playcount", "lastplayed"]},
        ).get("episodedetails")
    if not details:
        return None
    return details.get("playcount") or 0, details.get("lastplayed") or None


def _set_watched(record, playcount, lastplayed=None, changes=None):
    # Only send lastplayed when we have a real value -- e.g. on removal this
    # leaves it untouched, matching Kodi's own "mark unwatched" behavior
    # rather than forcing an empty/invalid date onto the library row.
    params = {"playcount": playcount}
    if lastplayed:
        params["lastplayed"] = lastplayed
    # Returns whether Kodi saved it. One item Kodi refuses (e.g. removed from
    # the library since the snapshot) is logged and skipped, not left to
    # fail the whole sync.
    current = None
    try:
        # The decision was made against the snapshot (or this pull's own
        # earlier write, kept in record); a change in Kodi since then is
        # newer, so it wins over the remote one. Its live push was skipped
        # while this sync held the lock; skipping here leaves the item out of
        # the synced state too, so the next sync's push diff sends it -- a
        # watch or a new lastplayed (the diff compares dates), or an unwatch.
        # The one change no push carries is a remote watch skipped for an item
        # still unwatched here, whose lastplayed only moved: that item is noted
        # in changes, and the next trusted run retries it alone (see
        # _pull_retry), where a playcount of 0 lets the remote watch apply.
        # Retrying would get the others wrong -- a remote unwatch comes back
        # dated by the server, newer than the local play -- and so would
        # deciding again on the fresh state here: an older remote watch would
        # undo an unwatch, which carries no timestamp to win with.
        # Narrows the window to this read and the write below; doesn't close it.
        current = _read_watch_state(record)
        if current is None:
            xbmc.log("MDBList Sync: watched pull skipped {} - no longer in the library".format(_describe(record)), level=xbmc.LOGDEBUG)
            return False
        if _changed_since((record["playcount"], record.get("lastplayed")), current):
            xbmc.log(
                "MDBList Sync: watched pull skipped {} - changed in Kodi since the library snapshot".format(_describe(record)),
                level=xbmc.LOGDEBUG,
            )
            still_unwatched = playcount > 0 and not record["playcount"] and not current[0]
            if still_unwatched:
                _note_retry(changes, record, unwatch=False, reason="skipped", state=current)
            return False
        if record["dbtype"] == "movie":
            jsonrpc_request("VideoLibrary.SetMovieDetails", dict(params, movieid=record["dbid"]))
        else:
            jsonrpc_request("VideoLibrary.SetEpisodeDetails", dict(params, episodeid=record["dbid"]))
    except JSONRPCError as exception:
        xbmc.log(
            "MDBList Sync: Kodi couldn't save watched state for {} (dbid {}), skipped - {}".format(
                _describe(record), record["dbid"], exception),
            level=xbmc.LOGWARNING,
        )
        # The cursor moves on: the next trusted run retries this item alone
        state = current or (record["playcount"], record.get("lastplayed"))
        _note_retry(changes, record, unwatch=playcount == 0, reason="refused", state=state)
        return False
    return True


def _note_retry(changes, record, unwatch, reason, state):
    """Notes an item this pull couldn't apply, for the next trusted run to
    retry on its own (see _pull_retry). unwatch: the change was an unwatch,
    which the retry applies when MDBList's list no longer has the item.
    state: Kodi's (playcount, lastplayed) for the item then, which the retry
    applies against (see _retry_still_applies)."""
    if changes is None:
        return
    key = _canonical_key(record)
    if key:
        changes["retry"][key] = {
            "unwatch": unwatch, "reason": reason, "playcount": state[0] or 0, "lastplayed": state[1] or None,
        }


def _retry_still_applies(record, item):
    """Whether Kodi still has the item as it was when the pulled change was
    stored for a retry. A change since -- a rewatch, an unwatch -- is newer
    than the stored one, and the push sends it. Without this check, a
    retried unwatch, dated by the server at the retry, would clear a rewatch
    MDBList's list doesn't show (not sent, or listed under ids the library
    doesn't match). An entry stored before the state was recorded can't be
    checked: its watch is retried as before (the remote date still loses to
    a newer local play), its unwatch is dropped."""
    if "playcount" not in item:
        return not item.get("unwatch")
    return not _changed_since((item["playcount"], item.get("lastplayed")), (record["playcount"], record.get("lastplayed")))


def _lastplayed_after_write(record):
    """The item's lastplayed as Kodi stored it, read back after a write; the
    record's own value if that read fails."""
    try:
        current = _read_watch_state(record)
    except JSONRPCError:
        current = None
    return current[1] if current else record.get("lastplayed")


def _new_pull_changes():
    """Known-items changes from one pull run: what it made watched (upserts)
    and unwatched (removed) in Kodi -- see _record_pulled -- and the items it
    left for the next trusted run to retry (retry, by key): a write Kodi
    refused, or a remote watch skipped for an item still unwatched (see
    _set_watched)."""
    return {"upserts": {}, "removed": set(), "retry": {}}


def _record_pulled(changes, record, watched, lastplayed=None):
    """Records what an applied pull change makes MDBList and Kodi agree on, in
    the known-items state. Without it the next push diffs a pulled watch as a
    new local one and pushes it back -- undoing a later remote unwatch."""
    if changes is None:
        return
    key = _canonical_key(record)
    if not key:
        return
    if watched:
        # Built the way the next push reads the library, so it sees nothing new
        updated = dict(record, lastplayed=lastplayed)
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


def _apply_watched(record, status, remote_at, changes=None):
    """Last-write-wins using Kodi's lastplayed vs the remote timestamp -- the
    one sync category where Kodi actually tracks a comparable local
    timestamp, so real conflict resolution (not just remote-wins) applies.
    Both sides are normalized to UTC before comparing -- Kodi's lastplayed is
    naive local time, MDBList's timestamps are UTC, so comparing the raw
    strings would be off by the device's UTC offset.

    An exact tie (same second on both sides) is resolved the same way in
    both branches below -- remote wins -- for one consistent tie-break rule
    rather than local winning on removal but losing on activation."""
    local_ts = local_time_to_utc_iso(record.get("lastplayed"))
    remote_ts = _remote_ts_normalized(remote_at)

    if status == "removed":
        if record["playcount"] <= 0:
            # Already unwatched here (e.g. applied by an earlier, interrupted
            # pull): still record it as synced
            _record_pulled(changes, record, watched=False)
            return False
        if local_ts and remote_ts and local_ts > remote_ts:
            return False
        # A write Kodi refused (logged) leaves both sides as they were: not
        # recorded as synced, so nothing is pushed back; the next trusted run
        # retries it (an incremental pull has moved past it)
        if not _set_watched(record, playcount=0, changes=changes):
            return False
        # Keep the snapshot current, so a later entry for this item in the
        # same batch (watched, then unwatched) compares against this state
        record["playcount"] = 0
        # Kodi may keep or clear lastplayed on unwatch: take what it kept, so
        # a later entry for this item compares against Kodi's actual state
        record["lastplayed"] = _lastplayed_after_write(record)
        _record_pulled(changes, record, watched=False)
        return True

    if record["playcount"] > 0 and local_ts and remote_ts and local_ts > remote_ts:
        return False

    new_lastplayed = utc_iso_to_local_time(remote_at) or record.get("lastplayed")
    if record["playcount"] > 0 and (record.get("lastplayed") or "")[:19] == new_lastplayed:
        # Already exactly this in Kodi: skip the write, or every full pull
        # rewrites the whole library (thousands of rows in a shared MySQL DB)
        _record_pulled(changes, record, watched=True, lastplayed=new_lastplayed)
        return False
    if not _set_watched(record, playcount=max(record["playcount"], 1), lastplayed=new_lastplayed, changes=changes):
        return False
    record["playcount"] = max(record["playcount"], 1)
    record["lastplayed"] = new_lastplayed
    _record_pulled(changes, record, watched=True, lastplayed=new_lastplayed)
    return True


def _apply_movie_entry(snapshot, ids, status, remote_at, changes=None):
    """Returns (applied, canonical_key) -- the key (None if no local match)
    lets _pull_full track which locally-watched items the remote list
    actually mentioned, to reconcile removals for the rest."""
    match = library_snapshot.find_movie_match(snapshot, ids)
    if not match:
        return False, None
    return _apply_watched(match, status, remote_at, changes), library_snapshot.canonical_movie_key(match["ids"])


def _apply_episode_entry(snapshot, show_ids, season, episode, status, remote_at, episode_ids=None, changes=None):
    match = library_snapshot.find_episode_match(snapshot, show_ids, season, episode, episode_ids)
    if not match:
        xbmc.log(
            "MDBList Sync: watched pull found no local match for show tmdb={} imdb={} tvdb={} S{}E{} "
            "episodeTmdb={} episodeTvdb={}".format(
                show_ids.get("tmdb"), show_ids.get("imdb"), show_ids.get("tvdb"), season, episode,
                (episode_ids or {}).get("tmdb"), (episode_ids or {}).get("tvdb"),
            ),
            level=xbmc.LOGDEBUG,
        )
        return False, None
    key = library_snapshot.canonical_episode_key(match["show_ids"], match["season"], match["episode"])
    applied = _apply_watched(match, status, remote_at, changes)
    if applied:
        _copy_to_file_siblings(snapshot, match)
    return applied, key


def _copy_to_file_siblings(snapshot, record):
    """Kodi keeps playcount and lastplayed per file, so a write to one episode
    of a multi-episode file (e.g. "S10E17-18") changes the others too. Copies
    the written state onto their snapshot records, or a later entry for E18
    in this pull sees Kodi differ from its record, takes that for a local
    change and is skipped -- and the next push sends E18 again with E17's
    date."""
    file = record.get("file")
    if not file:
        return
    by_file = snapshot.get("_episodes_by_file")
    if by_file is None:
        by_file = {}
        for episode in snapshot.get("episode_records") or ():
            if episode.get("file"):
                by_file.setdefault(episode["file"], []).append(episode)
        snapshot["_episodes_by_file"] = by_file
    for sibling in by_file.get(file, ()):
        if sibling is not record:
            sibling["playcount"] = record["playcount"]
            sibling["lastplayed"] = record.get("lastplayed")


def _pull_full(snapshot, server_time, trusted=False, seed=False):
    changes = _new_pull_changes()
    try:
        return _pull_full_apply(snapshot, server_time, trusted, seed, changes)
    finally:
        _persist_pull_changes(changes)


def _pull_full_apply(snapshot, server_time, trusted, seed, changes):
    # extended=None (full, not ids_only): ids_only only exposes a movie's
    # tmdb id (and an episode's parent show's tmdb id). A local item
    # identified only by imdb/tvdb/trakt/mdblist couldn't be matched or ruled
    # out below with that alone, and the removal-reconciliation loop needs to
    # tell "not remotely watched" apart from "couldn't check" -- full mode
    # gives every provider id.
    data = mdblist_api.fetch_sync_items("/sync/watched", extended=None)
    xbmc.log(
        "MDBList Sync: watched full pull fetched {} movies, {} episodes from MDBList".format(
            len(data.get("movies", [])), len(data.get("episodes", []))
        ),
        level=xbmc.LOGDEBUG,
    )

    applied = 0
    matched_keys = set()
    remote_ids = set()

    for entry in data.get("movies", []):
        ids = (entry.get("movie") or {}).get("ids") or {}
        if not ids:
            continue
        remote_ids.update(_movie_id_keys(ids))
        applied_ok, key = _apply_movie_entry(snapshot, ids, "active", entry.get("last_watched_at"), changes)
        if key:
            matched_keys.add(key)
        if applied_ok:
            applied += 1

    for entry in data.get("episodes", []):
        episode = entry.get("episode") or {}
        show_ids = (episode.get("show") or {}).get("ids") or {}
        if not show_ids:
            continue
        remote_ids.update(_episode_id_keys(show_ids, episode.get("season"), episode.get("number"), episode.get("ids")))
        applied_ok, key = _apply_episode_entry(
            snapshot, show_ids, episode.get("season"), episode.get("number"),
            "active", entry.get("last_watched_at"), episode.get("ids"), changes,
        )
        if key:
            matched_keys.add(key)
        if applied_ok:
            applied += 1

    # The full list above is authoritative: anything locally watched but not
    # in it was unwatched remotely -- this is the fallback for when the
    # journal's 30-day retention window has lapsed, so there's no incremental
    # removal feed to rely on instead.
    #
    # This is the same "known minus current-read = remove" shape
    # diff_and_reconcile guards against on push, just mirrored to the
    # opposite direction: a successful-but-degraded /sync/watched response
    # would otherwise read as "everything was unwatched remotely" and wipe
    # local state. Same three guards (trust, empty-vs-threshold, magnitude),
    # same constants -- see removal_safety_pattern.md.
    locally_watched = []
    for movie in library_snapshot.iter_movies(snapshot):
        if movie["playcount"] > 0:
            key = library_snapshot.canonical_movie_key(movie["ids"])
            if key:
                locally_watched.append((movie, key))
    for episode in library_snapshot.iter_episodes(snapshot):
        if episode["playcount"] > 0:
            key = library_snapshot.canonical_episode_key(episode["show_ids"], episode["season"], episode["episode"])
            if key:
                locally_watched.append((episode, key))

    # A seed pull runs before this device's first push, so anything watched
    # only locally simply hasn't been pushed yet -- not unwatched remotely.
    if seed:
        locally_watched = []
    # A multi-episode file (e.g. "S10E17-18") is often one episode on TMDB, or
    # numbered differently there, so its Kodi episodes may never come back as
    # watched. Kodi keeps the playcount per file, so unwatching one would also
    # unwatch the rest -- leave them out. A real remote unwatch of them still
    # arrives through the incremental journal.
    episodes_per_file = {}
    for episode in library_snapshot.iter_episodes(snapshot):
        if episode.get("file"):
            episodes_per_file[episode["file"]] = episodes_per_file.get(episode["file"], 0) + 1
    # A title in the library twice (e.g. one entry with only a TMDb id, one
    # with only an IMDb id) is matched to just one of them above: any of its
    # ids on the list counts it as listed, so the other isn't unwatched.
    # A title MDBList answered not_found for when it was pushed isn't on the
    # list because MDBList can't list it, not because it was unwatched.
    unmatched = sync_state.get_unmatched(CATEGORY)
    candidate_removals = [
        (record, key) for record, key in locally_watched
        if key not in matched_keys and not _listed_remotely(record, remote_ids)
        and key not in unmatched and episodes_per_file.get(record.get("file"), 0) <= 1
    ]
    remote_count = len(data.get("movies", [])) + len(data.get("episodes", []))
    hold_removals = bool(candidate_removals) and _should_hold_pull_removals(
        remote_count, len(candidate_removals), len(locally_watched), trusted
    )

    if hold_removals:
        for record, _key in candidate_removals:
            xbmc.log(
                "MDBList Sync: watched pull held removal of {} - watched in Kodi, not on MDBList".format(
                    _describe(record)
                ),
                level=xbmc.LOGDEBUG,
            )

    if candidate_removals and not hold_removals:
        # The removal timestamp is the server-provided watermark, not "now":
        # if the item was genuinely rewatched between when the server
        # generated this snapshot and now, its local timestamp needs to be
        # newer than server_time (not a later client-side "now") to
        # correctly win the conflict-resolution check in _apply_watched.
        removal_at = server_time or _now_iso()
        for record, _key in candidate_removals:
            if _apply_watched(record, "removed", removal_at, changes):
                applied += 1

    _persist_pull_changes(changes)

    # The watermark advances even when removals are held: the adds above are
    # applied, and later untrusted runs can follow the journal incrementally.
    # Leaving it unset made every activity poll re-run this full pull (and
    # hold again) until a trusted run came along. The held removals aren't
    # dropped -- the pending flag makes the next trusted run (see pull())
    # redo this full reconcile.
    #
    # Set before the cursor moves, so an interrupted run can't leave the
    # cursor past what still needs deciding. Only held removals need another
    # full pull; an item this pull couldn't apply is retried alone.
    sync_state.add_retry_items(CATEGORY, changes["retry"])
    sync_state.set_full_reconcile_pending(CATEGORY, hold_removals)
    sync_state.set_synced_at(CATEGORY, server_time or _now_iso())

    if hold_removals:
        return {"pulled_applied": applied, "mode": "full", "skipped_remove": len(candidate_removals)}
    return {"pulled_applied": applied, "mode": "full"}


def _movie_id_keys(ids):
    return {"movie:{}:{}".format(provider, value) for provider, value in ids.items() if value not in (None, "")}


def _episode_id_keys(show_ids, season, episode, episode_ids=None):
    keys = {
        "episode:{}:{}:{}:{}".format(provider, value, season, episode)
        for provider, value in show_ids.items() if value not in (None, "")
    }
    keys.update(
        "episode-id:{}:{}".format(provider, value)
        for provider, value in (episode_ids or {}).items() if value not in (None, "")
    )
    return keys


def _listed_remotely(record, remote_ids):
    """Whether any of the record's ids is on MDBList's list -- not just the
    one the list was matched to the library by."""
    if record["dbtype"] == "movie":
        keys = _movie_id_keys(record["ids"])
    else:
        keys = _episode_id_keys(record["show_ids"], record["season"], record["episode"], record.get("episode_ids"))
    return not keys.isdisjoint(remote_ids)


def _should_hold_pull_removals(remote_count, candidate_count, known_count, trusted):
    """Same shape as sync_payload.diff_and_reconcile's removal guard, applied
    to the pull-direction full reconcile: held when the trigger isn't trusted
    for removals, when a totally-empty remote read sits next to a known-watched
    baseline bigger than the threshold, or when the removal batch itself is
    larger than max(REMOVAL_MIN_BATCH, known_count * REMOVAL_MAX_FRACTION).
    The empty-read check is tied to the threshold rather than an absolute
    veto, same reasoning as diff_and_reconcile -- a user whose whole watched
    library is smaller than the threshold must still be able to clear it
    completely on a trusted run."""
    threshold = max(sync_payload.REMOVAL_MIN_BATCH, int(known_count * sync_payload.REMOVAL_MAX_FRACTION))

    if not trusted:
        xbmc.log(
            "MDBList Sync: watched pull removal held ({} items) - this trigger doesn't allow removals".format(
                candidate_count
            ),
            level=xbmc.LOGDEBUG,
        )
        return True

    if remote_count == 0 and known_count > threshold:
        xbmc.log(
            "MDBList Sync: watched pull removal held - remote full list came back empty while {} items are "
            "locally watched (threshold {}); treating as an unreliable read rather than a real removal".format(
                known_count, threshold
            ),
            level=xbmc.LOGWARNING,
        )
        return True

    if candidate_count > threshold:
        xbmc.log(
            "MDBList Sync: watched pull removal held - {} of {} locally watched items would be unwatched "
            "(threshold {}); remote read may be incomplete".format(candidate_count, known_count, threshold),
            level=xbmc.LOGWARNING,
        )
        return True

    return False


def _pull_incremental(snapshot, entries, server_time):
    changes = _new_pull_changes()
    try:
        return _pull_incremental_apply(snapshot, entries, server_time, changes)
    finally:
        _persist_pull_changes(changes)


def _pull_incremental_apply(snapshot, entries, server_time, changes):
    applied = 0
    skipped_type = 0
    for entry in entries:
        if entry.get("category") != "watched":
            continue

        ids = entry.get("ids") or {}
        status = entry.get("status")
        # value_at is the actual watched timestamp and is what conflict
        # resolution must compare against -- but it's only ever set on
        # add/active rows; a removal row has no "value" to speak of and
        # only carries action_at (confirmed against api.mdblist's
        # _remove_movies/_remove_shows/etc., which write the journal row
        # with action_at but no value_at at all). Falling back to action_at
        # there keeps last-write-wins working for removals instead of
        # silently skipping the conflict check.
        remote_at = entry.get("value_at") or entry.get("action_at")

        if entry.get("item_type") == "movie":
            applied_ok, _key = _apply_movie_entry(snapshot, ids, status, remote_at, changes)
            if applied_ok:
                applied += 1
        elif entry.get("item_type") == "episode":
            episode_ids = library_snapshot.journal_episode_ids(entry)
            applied_ok, _key = _apply_episode_entry(
                snapshot, ids, entry.get("season"), entry.get("episode"), status, remote_at, episode_ids, changes,
            )
            if applied_ok:
                applied += 1
        else:
            # show/season-level rows have no directly writable Kodi field; skipped
            skipped_type += 1

    if skipped_type:
        xbmc.log(
            "MDBList Sync: watched incremental pull skipped {} journal entries with unhandled item type".format(
                skipped_type
            ),
            level=xbmc.LOGDEBUG,
        )

    _persist_pull_changes(changes)
    # The cursor moves past entries left unapplied (a refused write, or a
    # remote watch no push makes up for): the next trusted run retries just
    # those items. Stored first, so an interrupted run can't move the cursor
    # without them.
    sync_state.add_retry_items(CATEGORY, changes["retry"])
    sync_state.set_synced_at(CATEGORY, server_time or _now_iso())
    return {"pulled_applied": applied, "mode": "incremental"}


def _records_by_key(snapshot):
    records = {}
    for record in library_snapshot.iter_movies(snapshot):
        key = _canonical_key(record)
        if key:
            records[key] = record
    for record in library_snapshot.iter_episodes(snapshot):
        key = _canonical_key(record)
        if key:
            records[key] = record
    return records


def _pull_retry(snapshot, server_time, retry):
    """Retries the items an earlier pull couldn't apply, and only them: reads
    MDBList's watched list and applies the entries that match one, plus an
    unwatch for an item whose unwatch was refused and that the list no longer
    has. No other item is touched, nor one changed in Kodi since it was
    stored (see _retry_still_applies). A second refusal isn't kept: one item Kodi
    always refuses would otherwise be fetched for on every trusted run.
    Returns how many changes it applied."""
    data = mdblist_api.fetch_sync_items("/sync/watched", extended=None)
    changes = _new_pull_changes()
    applied = 0
    listed = set()
    try:
        for entry in data.get("movies", []):
            ids = (entry.get("movie") or {}).get("ids") or {}
            match = library_snapshot.find_movie_match(snapshot, ids) if ids else None
            key = _canonical_key(match) if match else None
            if key in retry:
                listed.add(key)
                if _retry_still_applies(match, retry[key]) and \
                        _apply_watched(match, "active", entry.get("last_watched_at"), changes):
                    applied += 1

        for entry in data.get("episodes", []):
            episode = entry.get("episode") or {}
            show_ids = (episode.get("show") or {}).get("ids") or {}
            match = library_snapshot.find_episode_match(
                snapshot, show_ids, episode.get("season"), episode.get("number"), episode.get("ids"),
            ) if show_ids else None
            key = _canonical_key(match) if match else None
            if key in retry:
                listed.add(key)
                if _retry_still_applies(match, retry[key]) and \
                        _apply_watched(match, "active", entry.get("last_watched_at"), changes):
                    _copy_to_file_siblings(snapshot, match)
                    applied += 1

        records = _records_by_key(snapshot)
        for key, item in retry.items():
            record = records.get(key)
            if not item.get("unwatch") or key in listed or not record or not _retry_still_applies(record, item):
                continue
            if _apply_watched(record, "removed", server_time or _now_iso(), changes):
                if record["dbtype"] == "episode":
                    _copy_to_file_siblings(snapshot, record)
                applied += 1
    finally:
        _persist_pull_changes(changes)
    sync_state.remove_retry_items(CATEGORY, retry.keys())
    xbmc.log("MDBList Sync: watched pull retried {} items, applied {}".format(len(retry), applied), level=xbmc.LOGDEBUG)
    return applied


def pull(snapshot, server_time, trusted=False, seed=False):
    """server_time: /sync/last_activities' own server_time -- a
    safety-margined timestamp meant to be persisted as the next watermark,
    rather than the device's own clock, which can drift and under-cover the
    next incremental window.

    trusted: forwarded to _pull_full's removal reconcile -- see
    _should_hold_pull_removals and removal_safety_pattern.md's Trusted Runs
    section. Defaults to False so a call site that forgets to think about it
    stays safe; only run()'s allow_remove (24h backstop, manual "Sync now")
    should pass True. _pull_incremental doesn't need this: it applies
    explicit per-item journal events, not a "known minus current-read"
    diff, so it isn't the failure mode this pattern guards against.

    seed: first sync on this device (no cursor yet) -- always a full
    pull, with no removal reconcile, run before push() so it records what
    MDBList already has. Without it the first push re-sends the whole local
    history, and every Kodi lastplayed that differs from MDBList's stored
    timestamp rewrites it as a fresh watch (which e.g. un-drops shows)."""
    if seed:
        xbmc.log("MDBList Sync: watched pull seeding first sync - running full pull", level=xbmc.LOGDEBUG)
        return _pull_full(snapshot, server_time, seed=True)

    since = sync_state.get_synced_at(CATEGORY)
    if not since:
        # Never synced: anything watched only locally just hasn't been pushed
        # yet, so this is a seed pull too -- no removal reconcile.
        xbmc.log("MDBList Sync: watched pull has no cursor - running full pull", level=xbmc.LOGDEBUG)
        return _pull_full(snapshot, server_time, seed=True)

    retried = 0
    retry = sync_state.get_retry_items(CATEGORY) if trusted else {}
    if retry:
        retried = _pull_retry(snapshot, server_time, retry)

    if trusted and sync_state.get_full_reconcile_pending(CATEGORY):
        xbmc.log(
            "MDBList Sync: watched pull has held removals from an earlier run - running full pull",
            level=xbmc.LOGDEBUG,
        )
        result = _pull_full(snapshot, server_time, trusted)
    else:
        journal = mdblist_api.fetch_journal(since=since)
        if journal.get("requires_full_sync"):
            xbmc.log(
                "MDBList Sync: watched pull cursor {} is outside journal retention - running full pull".format(since),
                level=xbmc.LOGDEBUG,
            )
            result = _pull_full(snapshot, server_time, trusted)
        else:
            entries = journal.get("entries", [])
            xbmc.log(
                "MDBList Sync: watched pull cursor {} - running incremental pull ({} journal entries)".format(
                    since, len(entries)
                ),
                level=xbmc.LOGDEBUG,
            )
            result = _pull_incremental(snapshot, entries, server_time)
    if retried:
        result["pulled_applied"] = result.get("pulled_applied", 0) + retried
    return result
