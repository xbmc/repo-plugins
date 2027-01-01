import json
import os
import threading
import time
import uuid

import xbmcaddon
import xbmcvfs

from resources.lib import sync_core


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
            return _migrate(data)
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


def get_titles_state(category: str):
    """Returns what sync_core remembers of watched or ratings -- see there --
    and which account it's for: (seen, queue, synced_at, link)."""
    with _lock:
        data = _load()
    bucket = data.get(category) or {}
    return bucket.get("seen") or {}, bucket.get("queue") or {}, bucket.get("synced_at"), data.get("link", "")


def save_titles_state(category: str, update, link: str):
    """Applies a sync_core.StateUpdate, unless another account was linked since
    the state was read."""
    def mutate(data):
        if data.get("link", "") != link:
            raise SyncStateError("The account was disconnected")
        bucket = data.setdefault(category, {})
        update.apply(bucket.setdefault("seen", {}), bucket.setdefault("queue", {}))
        if update.synced_at:
            bucket["synced_at"] = update.synced_at
    _update(mutate)


def _migrate(data):
    """Up to 1.3.21 watched and ratings were kept as known_items: what was last
    sent or pulled, without which library entry had it. As no entry has their
    keys, the next sync asks MDBList about all. Removals still to be sent are
    queued, but not very many: the older version was holding those back."""
    for category, field in ((sync_core.WATCHED, "watched_at"), (sync_core.RATINGS, "rating")):
        bucket = data.get(category)
        if not isinstance(bucket, dict) or "known_items" not in bucket:
            continue
        known = bucket["known_items"] or {}
        synced_at = bucket.get("synced_at")
        retry = bucket.get("retry_items") or {}
        removals = sum(1 for item in known.values() if item.get("removal_pending")) <= sync_core.removal_limit(len(known))
        update = sync_core.StateUpdate()
        for name, item in known.items():
            title = {
                "type": item.get("type"), "ids": item.get("ids") or item.get("show_ids") or {},
                "season": item.get("season"), "episode": item.get("episode"), "episode_ids": item.get("episode_ids") or {},
            }
            key, value = sync_core.title_key(title), item.get(field)
            if key is None:
                continue
            # One Kodi refused to remove still has to be
            removed = bool((retry.get(name) or {}).get("unwatch"))
            update.seen[key] = sync_core.seen_copy(
                key, (value or "")[:19] if category == sync_core.WATCHED else value, removed=removed)
            if removals and item.get("removal_pending"):
                update.queued.append(sync_core.queued_change(title, None, (synced_at or "")[:19]))
        bucket.clear()
        bucket.update(seen={}, queue={})
        if synced_at:
            bucket["synced_at"] = synced_at
        update.apply(bucket["seen"], bucket["queue"])
    return data


def get_known_items(category: str):
    """Returns {key: identity_dict} for the last-pushed state of the collection.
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
    attempt."""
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


def get_full_sync_at():
    """When the last full sync that also removes from the collection finished, 0
    if never."""
    with _lock:
        at = _load().get("full_sync_at")
        return at if isinstance(at, (int, float)) else 0


def set_full_sync_at(at):
    def mutate(data):
        data["full_sync_at"] = at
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
        data.pop("full_sync_at", None)
        # A sync still running doesn't save what it read for the old account
        data["link"] = uuid.uuid4().hex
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
