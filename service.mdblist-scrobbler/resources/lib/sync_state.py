import json
import os
import threading
import time

import xbmcaddon
import xbmcvfs


_lock = threading.Lock()


def _addon():
    return xbmcaddon.Addon()


def _state_path():
    profile = xbmcvfs.translatePath(_addon().getAddonInfo("profile"))
    return os.path.join(profile, "sync_state.json")


# How many times a read that fails (not for a missing file) is tried
_READ_ATTEMPTS = 3
_READ_RETRY_SECONDS = 0.2


class SyncStateError(Exception):
    """The state file couldn't be read or written. Callers catch this one."""


class SyncStateUnreadable(SyncStateError):
    """The state file is there but couldn't be read. Starting over from an
    empty state instead would be written over the real one by the next
    change, losing what was synced: an unwatch or un-rate not sent yet would
    then come back from MDBList."""


def _load():
    path = _state_path()
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            # No file yet: the first sync
            return {}
        except ValueError:
            # Not state at all (json's decode error is a ValueError): kept
            # aside for a look, and the next sync starts over from MDBList
            _move_aside(path)
            return {}
        except OSError as exception:
            # E.g. briefly locked by a backup or virus scan: tried again
            if attempt == _READ_ATTEMPTS:
                raise SyncStateUnreadable("Couldn't read {}: {}".format(path, exception)) from exception
            time.sleep(_READ_RETRY_SECONDS)
            continue
        if isinstance(data, dict):
            return data
        _move_aside(path)
        return {}
    return {}


def _move_aside(path):
    try:
        os.replace(path, "{}.corrupt-{}".format(path, time.strftime("%Y%m%d%H%M%S", time.gmtime())))
    except OSError:
        # Best effort: it holds nothing usable either way
        pass


def _write(data):
    path = _state_path()
    # Write to a temp file then atomically replace -- a reader never sees a
    # partially-written file, even one that doesn't hold _lock (this module's
    # own lock only protects callers within this process; NotifyAll-based
    # "Sync now" keeps every writer in this same process -- see script.py).
    tmp_path = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, path)
    except OSError as exception:
        # E.g. disk full, or on Windows a file another program holds open
        raise SyncStateError("Couldn't write {}: {}".format(path, exception)) from exception


def _update(mutate):
    """Load, apply mutate(data) in place, write -- the whole cycle under one
    lock. Every setter below used to do load-mutate-write independently,
    which let concurrent callers (the periodic timers, the live
    VideoLibrary.OnUpdate listener, and the rating-prompt flow) clobber each
    other's known_items patches -- confirmed bug, fixed by making this the
    only place that touches the file."""
    with _lock:
        data = _load()
        mutate(data)
        _write(data)


def get_synced_at(category: str):
    with _lock:
        return _load().get(category, {}).get("synced_at")


def set_synced_at(category: str, timestamp: str):
    def mutate(data):
        data.setdefault(category, {})["synced_at"] = timestamp
    _update(mutate)


def get_full_reconcile_pending(category: str):
    with _lock:
        return bool(_load().get(category, {}).get("full_reconcile_pending"))


def set_full_reconcile_pending(category: str, pending: bool):
    def mutate(data):
        bucket = data.setdefault(category, {})
        if pending:
            bucket["full_reconcile_pending"] = True
        else:
            bucket.pop("full_reconcile_pending", None)
    _update(mutate)


def get_retry_items(category: str):
    """Returns {key: details} for items a pull couldn't apply (Kodi refused
    the write, or it was skipped for a local change) and that the next pull
    retries on their own -- not a full pull, which would touch every item."""
    with _lock:
        items = _load().get(category, {}).get("retry_items")
        return items if isinstance(items, dict) else {}


def add_retry_items(category: str, items: dict):
    if not items:
        return

    def mutate(data):
        data.setdefault(category, {}).setdefault("retry_items", {}).update(items)
    _update(mutate)


def remove_retry_items(category: str, keys):
    """Removes just the keys a retry handled, so an item added meanwhile stays."""
    keys = list(keys)
    if not keys:
        return

    def mutate(data):
        bucket = data.get(category, {}).get("retry_items")
        if isinstance(bucket, dict):
            for key in keys:
                bucket.pop(key, None)
            if not bucket:
                data[category].pop("retry_items", None)
    _update(mutate)


def get_unmatched(category: str):
    """Keys of items MDBList answered not_found for when they were pushed: it
    can't list them, so their absence from its list says nothing."""
    with _lock:
        keys = _load().get(category, {}).get("unmatched")
        return set(keys) if isinstance(keys, list) else set()


def update_unmatched(category: str, added=(), removed=()):
    added, removed = set(added), set(removed)
    if not added and not removed:
        return

    def mutate(data):
        bucket = data.setdefault(category, {})
        keys = (set(bucket.get("unmatched") or []) | added) - removed
        if keys:
            bucket["unmatched"] = sorted(keys)
        else:
            bucket.pop("unmatched", None)
    _update(mutate)


def get_known_items(category: str):
    """Returns {key: identity_dict} for the last-pushed state of a category.
    Storing the identity (not just the key) means a removal payload can still
    be built even after the item has left the Kodi library snapshot entirely
    (e.g. the file was deleted, not just marked unwatched)."""
    with _lock:
        items = _load().get(category, {}).get("known_items")
        return items if isinstance(items, dict) else {}


def merge_known_items(category: str, upserts: dict, removed_keys=None):
    """Merges a batch of upserts and removals into a category's known_items
    map in one disk round trip -- used to persist push progress
    chunk-by-chunk rather than only once at the very end of a whole
    category's diff. That way, if a later chunk aborts the run (e.g. a rate
    limit that survives its retry budget), the chunks that already pushed
    successfully are not forgotten and re-pushed from scratch on the next
    attempt. A single-item live push (see push_single in watched_sync.py /
    ratings_sync.py) is just the one-item case of the same call."""
    def mutate(data):
        bucket = data.setdefault(category, {}).setdefault("known_items", {})
        for key, value in (upserts or {}).items():
            bucket[key] = value
        for key in (removed_keys or []):
            bucket.pop(key, None)
    _update(mutate)


def get_last_activities_seen():
    with _lock:
        activities = _load().get("last_activities_seen")
        return activities if isinstance(activities, dict) else {}


def set_last_activities_seen(activities: dict):
    def mutate(data):
        data["last_activities_seen"] = activities
    _update(mutate)


def get_last_sync_summary():
    with _lock:
        return _load().get("last_run")


def set_last_sync_summary(summary: dict):
    def mutate(data):
        data["last_run"] = summary
    _update(mutate)


def reset_all():
    """Wipes all persisted sync state (cursors, known_items, the
    last_activities_seen watermark, and the last-run summary) -- port of
    jellyfin-plugin-mdblist's SyncStateStore.ResetUserAsync, adapted: Kodi
    is single-profile/single-account, so there's no per-user scoping to
    remove here, just the whole file's sync state. Migration markers are
    left alone -- they're one-time-setup completion flags, unrelated to
    which MDBList account is linked. Called on disconnect so a later
    reconnect (same or a different MDBList account) starts from a clean
    full resync instead of diffing/pulling against the previous account's
    leftover baseline.

    Unlike every other change, this one starts from an empty state if the
    file can't be read: it's a wipe anyway, and keeping the old account's
    state would keep titles already synced from the next account."""
    with _lock:
        try:
            data = _load()
        except SyncStateUnreadable:
            data = {}
        for category in ("watched", "ratings", "collection"):
            data.pop(category, None)
        data.pop("last_activities_seen", None)
        data.pop("last_run", None)
        _write(data)


def get_migration_done(name: str):
    with _lock:
        done = _load().get("migrations")
        return isinstance(done, list) and name in done


def set_migration_done(name: str):
    def mutate(data):
        migrations = data.setdefault("migrations", [])
        if name not in migrations:
            migrations.append(name)
    _update(mutate)
