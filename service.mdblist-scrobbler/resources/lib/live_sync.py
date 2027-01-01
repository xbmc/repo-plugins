"""Sends what's marked, unmarked or watched in Kodi to MDBList right away. It's
queued first: should sending fail, the next sync does it."""
import threading

import xbmc

from resources.lib import library_snapshot, mdblist_api, sync_orchestrator, title_sync
from resources.lib.utils import JSONRPCError

# Marking a whole show is one notification for each episode: those that come
# together are sent together
GATHER_SECONDS = 1
# Kodi reports a change before it's saved, which takes a while for a big show.
# It's tried again for this many seconds, also when the change can't be queued.
ATTEMPTS = 120

# {(dbtype, dbid): (playcount, when, attempts)} still to be queued, the last of
# each entry
_pending = {}
_lock = threading.Lock()
_running = False


def handle_playcount(dbtype, dbid, playcount):
    """Called for each VideoLibrary.OnUpdate with a playcount: Kodi gives one
    only when an item was marked watched or unwatched, or played to the end,
    whatever did that. Our own changes too, but those are what the sync
    remembers the item has. Returns at once, as it's on the thread that also
    gets the player's callbacks."""
    global _running
    with _lock:
        _pending.pop((dbtype, dbid), None)  # so it's in order of the last change
        _pending[(dbtype, dbid)] = (playcount, title_sync.now(), 0)
        if _running:
            return
        _running = True
    thread = threading.Thread(target=_work)
    thread.daemon = True
    thread.start()


def _work():
    global _running
    monitor = xbmc.Monitor()
    while True:
        closing = monitor.waitForAbort(GATHER_SECONDS)
        with _lock:
            changes = dict(_pending)
            _pending.clear()
            if not changes:
                _running = False
                return
        if closing:
            # Once more, for what Kodi has saved: the next sync wouldn't know
            # that something was unmarked
            changes = {key: (playcount, at, ATTEMPTS) for key, (playcount, at, _) in changes.items()}
        try:
            again = push(changes)
        except Exception as exception:
            # The library or the sync state couldn't be read or saved. This
            # thread has to go on, or nothing would be sent live again.
            again = {key: change for key, change in changes.items() if change[2] < ATTEMPTS}
            if any(not attempts for _, _, attempts in changes.values()):
                xbmc.log("MDBList Sync: live push failed, trying again - {}".format(exception), level=xbmc.LOGWARNING)
        with _lock:
            newer = dict(_pending)
            _pending.clear()
            for key, (playcount, at, attempts) in again.items():
                if key not in newer:
                    _pending[key] = (playcount, at, attempts + 1)
            _pending.update(newer)


def push(changes):
    """changes: as _pending. Returns those to be tried again: all, while Kodi
    hasn't saved one, as they're sent in the order they were made."""
    if not mdblist_api.is_connected():
        # The account connected later isn't the one they were made for
        return {}
    # Not while a sync runs: what it changes in Kodi would look like the
    # user's until it's remembered
    with sync_orchestrator.wait_lock():
        records = _read(changes)
        unsaved = [key for key, own in records.items() if any(record["playcount"] != changes[key][0] for record in own)]
        if any(changes[key][2] < ATTEMPTS for key in unsaved):
            return changes
        try:
            title_sync.push(title_sync.WATCHED, [
                (record, changes[key][1]) for key, own in records.items() if key not in unsaved for record in own])
        except mdblist_api.MDBListApiError as exception:
            xbmc.log("MDBList Sync: live push failed, the next sync sends it - {}".format(exception), level=xbmc.LOGDEBUG)
    return {}


def _read(changes):
    """The records of the items, with the other episodes in their files: Kodi
    reports only one of them."""
    records, shows = {}, {}
    for dbtype, dbid in changes:
        try:
            if dbtype == "movie":
                movie = library_snapshot.read_movie(dbid)
                records[(dbtype, dbid)] = [movie] if movie else []
                continue
            show = library_snapshot.read_show_of(dbid)
            if show not in shows:
                shows[show] = library_snapshot.read_episodes(show)
        except JSONRPCError:
            continue  # deleted since
        file = next((episode["file"] for episode in shows[show] if episode["dbid"] == dbid), None)
        records[(dbtype, dbid)] = [
            episode for episode in shows[show] if episode["dbid"] == dbid or (file and episode["file"] == file)]
    return records
