from collections import OrderedDict

import xbmc

from resources.lib import library_snapshot, mdblist_api, sync_core, sync_state
from resources.lib.sync_core import chunked


def build_shows_payload(episode_entries):
    """Group flat (show_ids, season, episode, extra_fields) tuples into the
    nested {"ids", "seasons": [{"number", "episodes": [{"number", **extra}]}]}
    shape every /sync/* endpoint (watched, ratings, collection) expects for
    episodes -- confirmed against api.mdblist's resolve_show_payload, which
    every one of those POST handlers routes through."""
    shows_by_key = OrderedDict()

    for show_ids, season, episode, extra in episode_entries:
        key = tuple(sorted(show_ids.items()))
        show = shows_by_key.setdefault(key, {"ids": show_ids, "seasons": OrderedDict()})
        entries = show["seasons"].setdefault(season, [])
        entry = {"number": episode}
        entry.update(extra)
        entries.append(entry)

    return [
        {
            "ids": show["ids"],
            "seasons": [
                {"number": season_number, "episodes": episodes}
                for season_number, episodes in show["seasons"].items()
            ],
        }
        for show in shows_by_key.values()
    ]


def _episode_extra(item, extra):
    """Adds the episode's own ids (TVDB/TMDb episode id), when known, so MDBList
    resolves the exact episode by id even when the library numbers it
    differently from TMDb (TVDB-ordered anime); numbers stay as fallback."""
    if item.get("episode_ids"):
        extra = dict(extra, ids=item["episode_ids"])
    return extra


def _canonical_key_of(item):
    if item.get("type") == "movie":
        return library_snapshot.canonical_movie_key(item.get("ids") or {})
    return library_snapshot.canonical_episode_key(item.get("show_ids") or {}, item.get("season"), item.get("episode"))


def _persist_pushed_chunk(category, chunk):
    upserts = {}
    for item in chunk:
        key = _canonical_key_of(item)
        if key:
            upserts[key] = item
    if upserts:
        sync_state.merge_known_items(category, upserts)


def _persist_removed_chunk(category, chunk):
    removed_keys = [key for key in (_canonical_key_of(item) for item in chunk) if key]
    if removed_keys:
        sync_state.merge_known_items(category, {}, removed_keys)


# Additions MDBList rejected. Not sent again after every library scan, only by a
# run that may remove (daily or "Sync now"). A restart tries them once more.
_rejected = set()


def rejected_items(reply, batch):
    """Match both API error shapes. Unidentifiable errors leave the batch uncertain."""
    if not isinstance(reply, dict):
        raise mdblist_api.MDBListApiError("Invalid sync write response")
    errors, missing = reply.get("errors", []), reply.get("not_found", {})
    if reply.get("error") or not isinstance(errors, list) or not isinstance(missing, dict):
        return batch
    rows = [(row.get("type"), row) for row in errors if isinstance(row, dict)]
    if len(rows) != len(errors):
        return batch
    for group, entries in missing.items():
        if not entries:
            continue
        if not isinstance(entries, list):
            return batch
        rows.extend((group.rstrip("s"), row) for row in entries)

    failed = set()
    for kind, row in rows:
        if not isinstance(row, dict):
            return batch
        source = row.get("show") or row
        if not isinstance(source, dict) or not isinstance(source.get("ids"), dict):
            return batch
        ids = source["ids"]
        season = row.get("season_number", row.get("number" if kind == "season" else "season"))
        episode = row.get("episode_number", row.get("number") if kind == "episode" else None)
        matches = []
        for index, item in enumerate(batch):
            if season is not None and str(item.get("season")) != str(season):
                continue
            if episode is not None and str(item.get("episode")) != str(episode):
                continue
            local = item.get("show_ids") or item.get("ids")
            if kind == "episode" and season is None:
                local = item.get("episode_ids")
            if any(value is not None and str((local or {}).get(key)) == str(value) for key, value in ids.items()):
                matches.append(index)
        if not matches:
            return batch
        failed.update(matches)
    return [batch[index] for index in sorted(failed)]


def _write_collection(category, endpoint, payload, batch, persist):
    """Returns the items MDBList rejected."""
    reply = mdblist_api.push_sync_items(endpoint, payload)
    if isinstance(reply, dict) and isinstance(reply.get("errors"), list):
        # Bad optional media fields don't reject the membership itself.
        errors = []
        for error in reply["errors"]:
            if isinstance(error, dict) and error.get("field"):
                xbmc.log("MDBList rejected collection media field {}".format(error["field"]), level=xbmc.LOGWARNING)
            else:
                errors.append(error)
        reply = dict(reply, errors=errors)
    failed = rejected_items(reply, batch)
    persist(category, [item for item in batch if item not in failed])
    for item in failed:
        xbmc.log("MDBList {} rejected {}".format(endpoint, _canonical_key_of(item)), level=xbmc.LOGWARNING)
    return failed


def _push_chunk(category, endpoint, payload, batch):
    failed = _write_collection(category, endpoint, payload, batch, _persist_pushed_chunk)
    _rejected.update((category, _canonical_key_of(item)) for item in failed)
    return len(failed)


def push_items(category, endpoint, field_name, items, extra_fields=None):
    """collection_sync's push body: split by type, set `field_name` on each,
    chunk, POST to `endpoint`.
    `extra_fields(item)` -- optional -- returns more fields for an item's
    entry (collection_sync's media info).
    Persists each chunk's known-items state immediately after it pushes
    successfully, so a later chunk's failure (e.g. hitting the write rate
    limit) doesn't undo already-pushed progress."""
    def fields(item):
        entry = {field_name: item[field_name]}
        if extra_fields:
            entry.update(extra_fields(item))
        return entry

    skipped = 0
    movie_items = [item for item in items if item["type"] == "movie"]
    for batch in chunked(movie_items):
        payload = [dict({"ids": item["ids"]}, **fields(item)) for item in batch]
        skipped += _push_chunk(category, endpoint, {"movies": payload}, batch)

    episode_items = [item for item in items if item["type"] == "episode"]
    for batch in chunked(episode_items):
        entries = [(item["show_ids"], item["season"], item["episode"], _episode_extra(item, fields(item))) for item in batch]
        skipped += _push_chunk(category, endpoint, {"shows": build_shows_payload(entries)}, batch)
    return skipped


def push_items_remove(category, endpoint, items):
    """collection_sync's removal body -- identity only, no value field.
    Persists each chunk's removal immediately after it pushes successfully --
    see push_items."""
    skipped = 0
    movie_items = [item for item in items if item["type"] == "movie"]
    for batch in chunked(movie_items):
        payload = [{"ids": item["ids"]} for item in batch]
        skipped += len(_write_collection(category, endpoint, {"movies": payload}, batch, _persist_removed_chunk))

    episode_items = [item for item in items if item["type"] == "episode"]
    for batch in chunked(episode_items):
        entries = [(item["show_ids"], item["season"], item["episode"], _episode_extra(item, {})) for item in batch]
        skipped += len(_write_collection(category, endpoint, {"shows": build_shows_payload(entries)}, batch, _persist_removed_chunk))
    return skipped


def _library_key_of(record):
    if record["dbtype"] == "movie":
        return library_snapshot.canonical_movie_key(record["ids"])
    return library_snapshot.canonical_episode_key(record["show_ids"], record["season"], record["episode"])


def _same_title(item, record):
    if record["dbtype"] == "movie":
        return sync_core.same_ids(item.get("ids") or {}, record["ids"])
    return sync_core.same_ids(item.get("show_ids") or {}, record["show_ids"])


def diff_and_reconcile(category, current_items, push_add, push_remove, value_changed=None, allow_remove=False,
                       find_in_library=None):
    """Makes MDBList's collection match the library: diffs `current_items`
    (key -> item) against sync_state's known_items, and calls push_add(items) /
    push_remove(items) for the differences. Unlike a watch or rating, which stay
    when a file is deleted (see title_sync), an item gone from the library is a
    removal here.

    `value_changed(known_item, item)` -- optional -- adds an item that's
    already known if it differs: a file's media info can (an upgrade in place).

    `allow_remove` gates whether this call may push removals at all --
    defaults to False so a call site that forgets to think about it stays
    safe; only the periodic timer and manual "Sync now" pass True (see
    main_monitor.py). Even then, more removals than sync_core.removal_limit are
    held: an offline drive or a library that briefly read back near-empty once
    wiped a user's whole remote collection. Held items are simply diffed again
    by the next run.

    `find_in_library(known_item)` -- optional -- returns the item's library
    record, matched by any of its ids, or None. A title still current under
    another key (e.g. its metadata gained a TMDb id) is never removed: only
    its old key is forgotten.

    push_add/push_remove are expected to persist each pushed chunk's
    known-items state as they go (see push_items/push_items_remove above),
    not just report success at the end -- so a chunk that fails partway
    through only leaves the unpushed remainder to retry next time."""
    known = sync_state.get_known_items(category)
    if allow_remove:
        _rejected.difference_update([entry for entry in _rejected if entry[0] == category])
    waiting = {key for key in current_items if (category, key) in _rejected}
    to_add = [
        item for key, item in current_items.items()
        if key not in waiting and (key not in known or (value_changed and value_changed(known[key], item)))
    ]
    to_remove, rekeyed = [], []
    for key, item in known.items():
        if key in current_items:
            continue
        record = find_in_library(item) if find_in_library else None
        if record and _same_title(item, record) and _library_key_of(record) in current_items:
            rekeyed.append(key)
        else:
            to_remove.append(item)

    rejected = (push_add(to_add) or 0) if to_add else 0
    if rekeyed and not rejected and not waiting:
        # Only now that the new keys are recorded: a failed push must leave
        # one of them known, or a later removal would be lost
        sync_state.merge_known_items(category, {}, rekeyed)

    limit = sync_core.removal_limit(len(known))
    result = {"pushed_add": len(to_add) - rejected, "pushed_remove": 0, "skipped_remove": 0}
    if rejected:
        result["rejected"] = rejected
    if not to_remove:
        return result
    if not allow_remove or len(to_remove) > limit:
        xbmc.log(
            "MDBList Sync: {} removal held ({} of {} items, limit {}) - {}".format(
                category, len(to_remove), len(known), limit,
                "the library may be incomplete" if allow_remove else "this trigger doesn't allow removals"),
            level=xbmc.LOGWARNING if allow_remove else xbmc.LOGDEBUG,
        )
        result["skipped_remove"] = len(to_remove)
        return result
    result["skipped_remove"] = push_remove(to_remove) or 0
    result["pushed_remove"] = len(to_remove) - result["skipped_remove"]
    return result
