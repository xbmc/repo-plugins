import datetime
from collections import OrderedDict

import xbmc

from resources.lib import library_snapshot, mdblist_api, sync_state

BATCH_SIZE = 100

# Magnitude circuit-breaker on removals -- see diff_and_reconcile. Fixed, not
# user-configurable: there's a single correct answer here, not a per-user
# preference.
REMOVAL_MAX_FRACTION = 0.30
REMOVAL_MIN_BATCH = 15  # trip threshold = max(this, known_count * REMOVAL_MAX_FRACTION)

# How long items gone from the library count as possibly an offline drive;
# after that they're taken as deleted, so they don't hold back removals for good.
RECENTLY_GONE_WINDOW = datetime.timedelta(days=3)

# The order MDBList looks a movie or show up in
SERVER_ID_PRIORITY = ("mdblist", "imdb", "tmdb", "trakt", "tvdb")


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


def chunked(items, size=100):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _canonical_key_of(item):
    if item.get("type") == "movie":
        return library_snapshot.canonical_movie_key(item.get("ids") or {})
    return library_snapshot.canonical_episode_key(item.get("show_ids") or {}, item.get("season"), item.get("episode"))


def _persist_pushed_chunk(category, chunk, response=None):
    """response: MDBList's reply, when the category tracks the items it
    couldn't identify (see push_items' track_unmatched); None otherwise."""
    upserts = {}
    for item in chunk:
        key = _canonical_key_of(item)
        if key:
            upserts[key] = item
    if upserts:
        sync_state.merge_known_items(category, upserts)
    if response is not None and upserts:
        # Recorded as pushed either way, so it isn't re-sent every sync
        unmatched = _not_found_keys(response, chunk)
        sync_state.update_unmatched(category, added=unmatched, removed=set(upserts) - unmatched)


def _persist_removed_chunk(category, chunk):
    removed_keys = [key for key in (_canonical_key_of(item) for item in chunk) if key]
    if removed_keys:
        sync_state.merge_known_items(category, {}, removed_keys)


def _ids_overlap(ids, other):
    other = other or {}
    return any(
        value not in (None, "") and provider in other and str(value) == str(other[provider])
        for provider, value in (ids or {}).items()
    )


def _not_found_keys(response, batch):
    """Keys of the batch's items MDBList's reply lists as not_found."""
    not_found = response.get("not_found") if isinstance(response, dict) else None
    if not isinstance(not_found, dict):
        return set()
    keys = set()
    for item in batch:
        if item["type"] == "movie":
            hit = any(_ids_overlap(item["ids"], entry.get("ids")) for entry in not_found.get("movies") or ())
        else:
            show_ids, season, episode = item["show_ids"], str(item["season"]), str(item["episode"])
            hit = (
                any(_ids_overlap(show_ids, entry.get("ids")) for entry in not_found.get("shows") or ())
                or any(
                    _ids_overlap(show_ids, (entry.get("show") or {}).get("ids")) and str(entry.get("number")) == season
                    for entry in not_found.get("seasons") or ()
                )
                or any(
                    _ids_overlap(show_ids, (entry.get("show") or {}).get("ids"))
                    and str(entry.get("season")) == season and str(entry.get("number")) == episode
                    for entry in not_found.get("episodes") or ()
                )
            )
        if hit:
            key = _canonical_key_of(item)
            if key:
                keys.add(key)
    return keys


def push_items(category, endpoint, field_name, items, extra_fields=None, track_unmatched=False):
    """Shared push body for watched_sync/ratings_sync/collection_sync's
    _push_add: split by type, set `field_name` (watched_at/rating/
    collected_at) on each, chunk, POST to `endpoint`. The three call sites
    were previously identical modulo that field name and endpoint string.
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

    movie_items = [item for item in items if item["type"] == "movie"]
    for batch in chunked(movie_items, BATCH_SIZE):
        payload = [dict({"ids": item["ids"]}, **fields(item)) for item in batch]
        response = mdblist_api.push_sync_items(endpoint, {"movies": payload})
        _persist_pushed_chunk(category, batch, response if track_unmatched else None)

    episode_items = [item for item in items if item["type"] == "episode"]
    for batch in chunked(episode_items, BATCH_SIZE):
        entries = [(item["show_ids"], item["season"], item["episode"], _episode_extra(item, fields(item))) for item in batch]
        response = mdblist_api.push_sync_items(endpoint, {"shows": build_shows_payload(entries)})
        _persist_pushed_chunk(category, batch, response if track_unmatched else None)


def push_items_remove(category, endpoint, items):
    """Shared push body for the three modules' _push_remove -- identity only,
    no value field. Persists each chunk's removal immediately after it
    pushes successfully -- see push_items."""
    movie_items = [item for item in items if item["type"] == "movie"]
    for batch in chunked(movie_items, BATCH_SIZE):
        payload = [{"ids": item["ids"]} for item in batch]
        mdblist_api.push_sync_items(endpoint, {"movies": payload})
        _persist_removed_chunk(category, batch)

    episode_items = [item for item in items if item["type"] == "episode"]
    for batch in chunked(episode_items, BATCH_SIZE):
        entries = [(item["show_ids"], item["season"], item["episode"], _episode_extra(item, {})) for item in batch]
        mdblist_api.push_sync_items(endpoint, {"shows": build_shows_payload(entries)})
        _persist_removed_chunk(category, batch)


def _library_key_of(record):
    if record["dbtype"] == "movie":
        return library_snapshot.canonical_movie_key(record["ids"])
    return library_snapshot.canonical_episode_key(record["show_ids"], record["season"], record["episode"])


def _same_title(item, record):
    """Whether MDBList took the remembered item for the title the library has
    now. It identifies an episode by its own ids first, and a movie or show by
    the first of SERVER_ID_PRIORITY it was sent, so only a different value
    there (a wrong match corrected since) means another title."""
    if _ids_overlap(item.get("episode_ids"), record.get("episode_ids")):
        return True
    if record["dbtype"] == "movie":
        sent, now = item.get("ids") or {}, record["ids"]
    else:
        sent, now = item.get("show_ids") or {}, record["show_ids"]
    for provider in SERVER_ID_PRIORITY:
        if sent.get(provider) not in (None, ""):
            return now.get(provider) in (None, "") or str(sent[provider]) == str(now[provider])
    return True


def _with_marks(item, missing_since=None, removal_pending=False):
    """A copy of a known item with other library marks:
    missing_since -- when it was first found gone from the library (UTC);
    removal_pending -- it was seen in the library unwatched/unrated, and its
    removal from MDBList is still to be sent, also if its file is deleted
    first."""
    item = {k: v for k, v in item.items() if k not in ("missing_since", "removal_pending")}
    if missing_since:
        item["missing_since"] = missing_since
    if removal_pending:
        item["removal_pending"] = True
    return item


def _split_missing(known, current_items, find_in_library, keep_deleted, now):
    """Sorts out the remembered items missing from the current state:
    to_remove -- items to remove from MDBList
    rekeyed -- old keys of titles still current under another key, to forget
        once the new key is recorded
    forget -- keys to forget now, without a removal
    marked -- {key: item} whose marks changed, to store
    newly_gone / recently_gone / long_gone -- how many are gone from the
        library: for the first time, lately (which may still be an offline
        drive), and for longer"""
    result = {"to_remove": [], "rekeyed": [], "forget": [], "marked": {},
              "newly_gone": 0, "recently_gone": 0, "long_gone": 0}
    # Fixed format, so timestamps compare as text
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_from = (now - RECENTLY_GONE_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, item in known.items():
        missing_since = item.get("missing_since")
        if key in current_items:
            if missing_since or item.get("removal_pending"):
                result["marked"][key] = _with_marks(item)
            continue
        record = find_in_library(item) if find_in_library else None
        if record and _same_title(item, record) and _library_key_of(record) in current_items:
            result["rekeyed"].append(key)
        elif not keep_deleted or item.get("removal_pending"):
            result["to_remove"].append(item)
        elif not record:
            if not missing_since:
                result["marked"][key] = _with_marks(item, missing_since=timestamp)
                result["newly_gone"] += 1
            if not missing_since or missing_since >= recent_from:
                result["recently_gone"] += 1
            else:
                result["long_gone"] += 1
        elif missing_since:
            # Deleted, and back as a new copy that was never watched
            result["forget"].append(key)
        else:
            result["marked"][key] = _with_marks(item, removal_pending=True)
            result["to_remove"].append(item)
    return result


def diff_and_reconcile(category, current_items, push_add, push_remove, value_changed=None, allow_remove=False,
                       find_in_library=None, keep_deleted=False):
    """Shared push+reconcile skeleton used by watched_sync/ratings_sync/
    collection_sync's push(): diff `current_items` (key -> item) against
    sync_state's known_items for `category`, call push_add(items)/
    push_remove(items) for the deltas, and return a summary dict.

    `value_changed(known_item, item)` -- optional -- adds an item to to_add
    even when its key is already known, if the value differs. ratings_sync
    uses it because a rating can change without membership changing, and
    collection_sync because a file's media info can (an upgrade in place);
    watched is membership-only (a rewatch with the same value doesn't need a
    fresh push).

    `allow_remove` gates whether this call may push removals at all --
    defaults to False so a call site that forgets to think about it stays
    safe; only the deliberate periodic timer and manual "Sync now" pass True
    (see main_monitor.py). Even when True, a removal batch larger than
    max(REMOVAL_MIN_BATCH, known_count * REMOVAL_MAX_FRACTION) is skipped
    and logged rather than pushed -- and, ahead of that check, a totally-empty
    current_items next to a known baseline bigger than that same threshold is
    always skipped regardless of batch size. Tied to the threshold rather
    than an absolute veto so a user with a small category can still clear it
    completely on a trusted run -- see removal_safety_pattern.md's "Core
    Rule". This exists because a diff-based "clean" reconcile with no floor
    once wiped a real user's entire remote collection when their local Kodi
    library briefly (and wrongly) read back near-empty. A skipped batch isn't
    persisted anywhere -- it's simply re-diffed from scratch next run, so
    once the local library reads back correctly the very next qualifying run
    pushes it normally.

    `find_in_library(known_item)` -- optional -- returns the item's library
    record, matched by any of its ids, or None. A title still current under
    another key (e.g. its metadata gained a TMDb id) is never removed: only
    its old key is forgotten.

    `keep_deleted` -- for watched and ratings: an item that's gone from the
    library is never removed from MDBList, as deleting a file doesn't undo
    having watched or rated it. It stays in sync state marked as missing: if
    it returns unchanged (an offline drive) nothing is sent, and if it returns
    unwatched (a new copy) that isn't taken for an unwatch. False
    (collection), an item gone from the library is a removal.

    push_add/push_remove are expected to persist each pushed chunk's
    known-items state as they go (see push_items/push_items_remove above),
    not just report success at the end -- so a chunk that fails partway
    through only leaves the unpushed remainder to retry next time."""
    known = sync_state.get_known_items(category)

    if value_changed:
        to_add = [item for key, item in current_items.items() if key not in known or value_changed(known[key], item)]
    else:
        to_add = [item for key, item in current_items.items() if key not in known]

    missing = _split_missing(known, current_items, find_in_library, keep_deleted, datetime.datetime.utcnow())
    to_remove = missing["to_remove"]
    known_count = len(known) - missing["long_gone"]
    threshold = max(REMOVAL_MIN_BATCH, int(known_count * REMOVAL_MAX_FRACTION))

    if missing["recently_gone"] > threshold:
        # Part of the library may be offline: an item that only matches
        # another, unwatched copy wasn't cleared (see below)
        missing["marked"] = {k: v for k, v in missing["marked"].items() if not v.get("removal_pending")}

    if missing["marked"] or missing["forget"]:
        sync_state.merge_known_items(category, missing["marked"], missing["forget"])
    if missing["newly_gone"]:
        xbmc.log(
            "MDBList Sync: {} - {} items are no longer in the library; MDBList keeps them".format(
                category, missing["newly_gone"]
            ),
            level=xbmc.LOGINFO,
        )

    if to_add:
        push_add(to_add)

    if missing["rekeyed"]:
        # Only now that the new keys are recorded: a failed push must leave
        # one of them known, or a later unwatch would be lost
        sync_state.merge_known_items(category, {}, missing["rekeyed"])

    pushed_remove = 0
    skipped_remove = 0
    if to_remove:
        if not allow_remove:
            # Routine, not suspicious -- this call site's trigger (scan/clean
            # finished, service start) simply never removes, by policy.
            skipped_remove = len(to_remove)
            xbmc.log(
                "MDBList Sync: {} removal skipped ({} items) - this trigger doesn't allow removals".format(
                    category, len(to_remove)
                ),
                level=xbmc.LOGDEBUG,
            )
        elif missing["recently_gone"] > threshold:
            # Part of the library may be offline, so what's left of it isn't
            # trusted either: an item can match another, unwatched copy of
            # the title.
            skipped_remove = len(to_remove)
            xbmc.log(
                "MDBList Sync: {} removal skipped ({} items) - {} of {} known items went missing from the library "
                "lately (threshold {}); it may be incomplete".format(
                    category, len(to_remove), missing["recently_gone"], known_count, threshold
                ),
                level=xbmc.LOGWARNING,
            )
        elif not current_items and known_count > threshold:
            # Extra guard ahead of the magnitude check below, tied to the
            # same threshold rather than an absolute veto: a totally-empty
            # current read next to a known baseline bigger than the
            # threshold is never a real mass unwatch/unrate/uncollect, but a
            # user whose whole category is smaller than the threshold must
            # still be able to clear it completely on a trusted run -- see
            # removal_safety_pattern.md. Same handling as an RPC failure:
            # hold every known item and re-diff fresh next run.
            skipped_remove = len(to_remove)
            xbmc.log(
                "MDBList Sync: {} removal skipped - current_items read is empty while {} known items are on "
                "file (threshold {}); treating as an unreliable read rather than a real removal".format(
                    category, known_count, threshold
                ),
                level=xbmc.LOGWARNING,
            )
        elif len(to_remove) > threshold:
            # The circuit breaker actually tripped -- this is the
            # notable case, worth a louder log level.
            skipped_remove = len(to_remove)
            xbmc.log(
                "MDBList Sync: {} removal skipped - {} of {} known items would be removed (threshold {}); "
                "local Kodi library may be incomplete".format(category, len(to_remove), known_count, threshold),
                level=xbmc.LOGWARNING,
            )
        else:
            push_remove(to_remove)
            pushed_remove = len(to_remove)

    return {"pushed_add": len(to_add), "pushed_remove": pushed_remove, "skipped_remove": skipped_remove}
