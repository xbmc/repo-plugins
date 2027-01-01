import contextlib
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib import collection_sync, library_snapshot, mdblist_api, resume_sync, sync_state, title_sync
from resources.lib.mdblist_api import MDBListApiError, fetch_last_activities
from resources.lib.utils import JSONRPCError

_lock = threading.Lock()

# Something can add titles one by one, with a scan for each: those within this
# time are synced together
SCAN_SYNC_INTERVAL_SECONDS = 600
FULL_SYNC_INTERVAL_SECONDS = 24 * 3600
_scanned = False  # whether the library was scanned since the last full run
_next_scan_sync = 0.0

CATEGORIES = ("watched", "ratings", "collection")

# /sync/last_activities buckets that matter for our pull direction -- see
# check_activity(). collected_at exists too but collection sync is push-only,
# so there's nothing for us to pull in reaction to it changing.
WATCHED_ACTIVITY_KEYS = ("watched_at", "season_watched_at", "episode_watched_at")
RATING_ACTIVITY_KEYS = ("rated_at",)
# Removals (unwatch, unrate) do NOT bump the per-bucket timestamps above --
# confirmed against api.mdblist's SyncWatchedRemove/SyncRatingsRemove, which
# only clear the per-item state and separately bump journal_at via
# _bulk_write_journal. Without checking journal_at too, an unwatch/unrate
# never trips this gate and pull() never runs for it.
JOURNAL_ACTIVITY_KEYS = ("journal_at",)
RESUME_ACTIVITY_KEYS = ("paused_at", "episode_paused_at")


@contextlib.contextmanager
def try_lock():
    """Non-blocking acquire held for the duration of the `with` block, for a
    caller that can leave its work to the sync in progress."""
    acquired = _lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _lock.release()


def wait_lock():
    """For the `with` block: held once the sync in progress, if any, is done."""
    return _lock


def _addon():
    return xbmcaddon.Addon()


def _bool_setting(setting_id, default=False):
    try:
        return _addon().getSettings().getBool(setting_id)
    except Exception:
        return default


def _notify(message, error=False):
    icon = xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification("MDBList Sync", message, icon, 4000)


def _set_setting(setting_id, value):
    try:
        _addon().setSettingString(setting_id, value)
    except Exception:
        pass


def _record_summary(summary):
    try:
        sync_state.set_last_sync_summary(summary)
    except sync_state.SyncStateError as exception:
        # The sync itself worked
        xbmc.log("MDBList Sync: run summary not saved - {}".format(exception), level=xbmc.LOGWARNING)
    xbmc.log("MDBList Sync: run complete - {}".format(summary), level=xbmc.LOGDEBUG)
    try:
        _addon().setSettingString("sync_last_run", _summary_text(summary))
    except Exception:
        pass


def _sync_titles(category, snapshot, server_time, reads, summary):
    """Returns False when there was no library to sync."""
    counts = title_sync.sync(category, snapshot, server_time, reads)
    if counts is None:
        return False
    summary["{}_push".format(category)], summary["{}_pull".format(category)] = counts
    return True


def run(notify=False, allow_remove=False, after_scan=False):
    """Full run: watched and ratings both ways (see title_sync), collection
    push-only. Rebuilds the local library snapshot unconditionally, so this is
    the expensive path. Safe to call from multiple trigger points (library
    scan, periodic timer, manual action) -- overlapping calls are skipped
    rather than queued or run concurrently.

    allow_remove: whether items gone from the library may be removed from the
    collection -- see sync_payload.diff_and_reconcile. Defaults to False; only
    the daily full sync and manual "Sync now" pass True. Watched and
    ratings don't need it: nothing gone from the library changes those.

    after_scan: only when the library was scanned and that isn't synced yet, and
    not too soon after the last such run -- see library_scanned."""
    global _next_scan_sync
    if not _lock.acquire(blocking=False):
        xbmc.log("MDBList Sync: run already in progress, skipping", level=xbmc.LOGDEBUG)
        if notify:
            _notify("A sync is already running")
        return None

    try:
        if after_scan:
            if not _scanned or time.monotonic() < _next_scan_sync:
                return None
            _next_scan_sync = time.monotonic() + SCAN_SYNC_INTERVAL_SECONDS
        return _run_locked(notify, allow_remove)
    finally:
        _lock.release()


def _run_locked(notify, allow_remove):
    """run(), for a caller that holds _lock."""
    global _scanned
    _scanned = False

    watched_enabled = _bool_setting("sync.watched.enabled")
    ratings_enabled = _bool_setting("sync.ratings.enabled")
    collection_enabled = _bool_setting("sync.collection.enabled")
    resume_enabled = _bool_setting("sync.resume.enabled")

    if not (watched_enabled or ratings_enabled or collection_enabled or resume_enabled):
        xbmc.log("MDBList Sync: nothing enabled, skipping run", level=xbmc.LOGDEBUG)
        if notify:
            _notify("Nothing to sync - enable Sync settings first")
        return None

    summary = {}
    if notify:
        mdblist_api.forget_limit()

    try:
        # snapshot/server_time fetch live inside this try: a failed Kodi
        # library query must abort the whole run rather than let
        # diff-based reconciliation treat an incomplete snapshot as "the
        # library is empty" and push bulk removals.
        # Reading every file's streamdetails is slow on a big library (and
        # holds _lock meanwhile), so media info is opt-in
        snapshot = library_snapshot.build_snapshot(
            include_media=collection_enabled and _bool_setting("sync.collection.media")
        )

        # A successful-but-empty JSON-RPC response (library not yet loaded,
        # video DB just reset) isn't a JSONRPCError, but next to a
        # remembered collection it's never a real user action: treated as
        # an RPC failure, or a small collection would be removed whole.
        has_local_media = any(True for _ in library_snapshot.iter_movies(snapshot)) or \
            any(True for _ in library_snapshot.iter_episodes(snapshot))
        if not has_local_media and sync_state.get_known_items("collection"):
            xbmc.log(
                "MDBList Sync: run aborted - Kodi library snapshot is empty but remote state is not; "
                "treating as an unreliable read rather than a real removal", level=xbmc.LOGERROR
            )
            # Surfaced unconditionally, not gated on `notify` -- a run
            # that silently did nothing at all is the one outcome the
            # user must be able to notice even from a background timer
            # run, same reasoning as the skipped-removal note in
            # _summary_text below.
            _set_setting(
                "sync_last_run",
                "sync skipped - local library looks empty ({})".format(xbmc.getInfoLabel("System.Time")),
            )
            if notify:
                _notify("Sync skipped: local library looks empty", error=True)
            return None

        # A server-provided watermark rather than the device's own clock,
        # which can drift and under-cover the next incremental window.
        # Fetched once per run and reused for both pulls below.
        server_time, reads = fetch_last_activities().get("server_time"), title_sync.Reads()

        for category, enabled in ((title_sync.WATCHED, watched_enabled), (title_sync.RATINGS, ratings_enabled)):
            if enabled:
                _sync_titles(category, snapshot, server_time, reads, summary)

        if collection_enabled:
            summary["collection_push"] = collection_sync.push(snapshot, allow_remove=allow_remove)
        if resume_enabled:
            summary["resume_points"] = resume_sync.pull(snapshot)
        if allow_remove:
            sync_state.set_full_sync_at(time.time())
    except (MDBListApiError, JSONRPCError, sync_state.SyncStateError) as exception:
        xbmc.log("MDBList Sync: run failed - {}".format(exception), level=xbmc.LOGERROR)
        if notify:
            _notify("Sync failed: {}".format(str(exception)[:60]), error=True)
        return None

    _record_summary(summary)
    if notify:
        _notify("Sync complete")

    return summary


def _is_full_sync_due():
    # Either way: a device without a clock of its own can start in the past
    return abs(time.time() - sync_state.get_full_sync_at()) >= FULL_SYNC_INTERVAL_SECONDS


def library_scanned():
    """Syncs a scanned library: now, or by a later check_local when a run is in
    progress or the last scan was synced only just now."""
    global _scanned
    _scanned = True
    run_async(after_scan=True)


def check_local():
    """The frequent check of what changed in Kodi without it saying so."""
    run(after_scan=True)
    check_ratings_local()


def _bucket_advanced(seen, current, keys):
    return any(current.get(key) and current.get(key) != seen.get(key) for key in keys)


def _without(activities, keys):
    return {key: value for key, value in activities.items() if key not in keys}


def check_activity(notify=False):
    """Cheap poll for the fast timer: check /sync/last_activities (a single
    lightweight GET -- its own docstring recommends calling it first to
    decide which buckets changed) and only pay for the expensive library
    snapshot rebuild + pull when a relevant bucket actually advanced since
    our last check.

    Once a day it does a full run instead, as a safety net for anything this
    misses, and to remove deleted titles from the collection. It goes by when
    the last one finished, so also when Kodi is never on for a whole day; one
    that fails or can't start is tried again by the next check."""
    if not _lock.acquire(blocking=False):
        xbmc.log("MDBList Sync: activity check skipped, a run is already in progress", level=xbmc.LOGDEBUG)
        return None

    try:
        watched_enabled = _bool_setting("sync.watched.enabled")
        ratings_enabled = _bool_setting("sync.ratings.enabled")
        resume_enabled = _bool_setting("sync.resume.enabled")
        if not (watched_enabled or ratings_enabled or resume_enabled or _bool_setting("sync.collection.enabled")):
            return None

        try:
            activities = fetch_last_activities()
        except MDBListApiError as exception:
            xbmc.log("MDBList Sync: activity check failed - {}".format(exception), level=xbmc.LOGDEBUG)
            return None

        if _is_full_sync_due() and not mdblist_api.is_limited():
            return _run_locked(notify, allow_remove=True)

        seen = sync_state.get_last_activities_seen()
        if not resume_enabled:
            # Not seen, so that turning it on pulls them
            activities = _without(activities, RESUME_ACTIVITY_KEYS)
        resume_changed = resume_enabled and _bucket_advanced(seen, activities, RESUME_ACTIVITY_KEYS)
        # journal_at covers removals for both categories (it doesn't say which),
        # so an advance there is checked as a possible change for whichever
        # categories are enabled, same as an advance in their own bucket.
        journal_advanced = _bucket_advanced(seen, activities, JOURNAL_ACTIVITY_KEYS)
        watched_changed = watched_enabled and (_bucket_advanced(seen, activities, WATCHED_ACTIVITY_KEYS) or journal_advanced)
        ratings_changed = ratings_enabled and (_bucket_advanced(seen, activities, RATING_ACTIVITY_KEYS) or journal_advanced)
        # Also when a change made in Kodi couldn't be sent
        watched_changed = watched_changed or (watched_enabled and title_sync.has_queued(title_sync.WATCHED))
        ratings_changed = ratings_changed or (ratings_enabled and title_sync.has_queued(title_sync.RATINGS))

        if not (watched_changed or ratings_changed or resume_changed):
            # Advance the watermark only when there's nothing to follow up
            # on. If a pull below fails, the watermark must stay put so this
            # gets retried on the next check instead of silently marked
            # "seen" -- see the matching comment further down.
            sync_state.set_last_activities_seen(activities)
            xbmc.log("MDBList Sync: activity check found nothing new", level=xbmc.LOGDEBUG)
            return None

        if mdblist_api.is_limited():
            xbmc.log("MDBList Sync: daily limit reached, a later check does this", level=xbmc.LOGDEBUG)
            return None

        snapshot = library_snapshot.build_snapshot()
        summary = {}
        server_time, reads = activities.get("server_time"), title_sync.Reads()

        try:
            for category, changed in ((title_sync.WATCHED, watched_changed), (title_sync.RATINGS, ratings_changed)):
                if changed and not _sync_titles(category, snapshot, server_time, reads, summary):
                    return None  # the next check looks at the same news again
        except (MDBListApiError, JSONRPCError, sync_state.SyncStateError) as exception:
            xbmc.log("MDBList Sync: activity-triggered pull failed - {}".format(exception), level=xbmc.LOGERROR)
            if notify:
                _notify("Sync failed: {}".format(str(exception)[:60]), error=True)
            return None

        if resume_changed:
            summary["resume_points"] = resume_sync.pull(snapshot)
            if summary["resume_points"] is None:
                # The next check tries these again, and only these
                activities = _without(activities, RESUME_ACTIVITY_KEYS)

        # Only reached on success, so a failed pull above leaves the
        # watermark where it was and gets retried on the next check.
        sync_state.set_last_activities_seen(activities)

        _record_summary(summary)
        if notify:
            _notify("Sync complete")

        return summary
    except sync_state.SyncStateError as exception:
        # The watermark couldn't be read or saved: the next check tries again
        xbmc.log("MDBList Sync: activity check failed - {}".format(exception), level=xbmc.LOGWARNING)
        return None
    finally:
        _lock.release()


def check_ratings_local(notify=False):
    """Frequent local ratings-only poll. Kodi's native "Rate" UI (video info
    dialog) does not reliably announce VideoLibrary.OnUpdate the way marking
    watched does -- confirmed by log inspection, no notification arrives for
    a rating made that way -- so the live listener alone can't catch it.
    Uses library_snapshot.build_ratings_snapshot(), a much lighter query than
    the full snapshot, and only asks MDBList for anything when a rating did
    change here, so polling this frequently is cheap."""
    if not _lock.acquire(blocking=False):
        xbmc.log("MDBList Sync: ratings check skipped, a run is already in progress", level=xbmc.LOGDEBUG)
        return None

    try:
        if not _bool_setting("sync.ratings.enabled"):
            return None

        try:
            snapshot = library_snapshot.build_ratings_snapshot()
            if not title_sync.has_rating_changes(snapshot):
                return None
            if mdblist_api.is_limited():
                return None  # a later check does it
            summary = {}
            _sync_titles(title_sync.RATINGS, snapshot, fetch_last_activities().get("server_time"), title_sync.Reads(), summary)
        except (MDBListApiError, JSONRPCError, sync_state.SyncStateError) as exception:
            xbmc.log("MDBList Sync: local ratings sync failed - {}".format(exception), level=xbmc.LOGERROR)
            if notify:
                _notify("Sync failed: {}".format(str(exception)[:60]), error=True)
            return None

        _record_summary(summary)
        if notify:
            _notify("Sync complete")

        return summary
    finally:
        _lock.release()


def _summary_text(summary):
    import datetime
    parts = []
    for category in CATEGORIES:
        push = summary.get("{}_push".format(category))
        if push and (push.get("pushed_add") or push.get("pushed_remove") or push.get("skipped_remove") or push.get("rejected")):
            text = "{} push +{}/-{}".format(category, push.get("pushed_add", 0), push.get("pushed_remove", 0))
            if push.get("rejected"):
                text += " ({} rejected, see log)".format(push["rejected"])
            if push.get("skipped_remove"):
                # .get with a default everywhere -- an old last_run blob
                # persisted by a prior version of this add-on won't have
                # this key at all.
                text += " ({} skipped, see log)".format(push.get("skipped_remove", 0))
            parts.append(text)
        pull = summary.get("{}_pull".format(category))
        if pull and pull.get("pulled_applied"):
            parts.append("{} pull {}".format(category, pull["pulled_applied"]))
    if summary.get("resume_points", 0) is None:
        parts.append("resume points failed, see log")
    elif summary.get("resume_points"):
        parts.append("resume points {}".format(summary["resume_points"]))
    return "{} ({})".format(", ".join(parts) or "no changes", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))


def run_async(notify=False, allow_remove=False, after_scan=False):
    thread = threading.Thread(target=run, kwargs={"notify": notify, "allow_remove": allow_remove, "after_scan": after_scan})
    thread.daemon = True
    thread.start()


def check_activity_async(notify=False):
    thread = threading.Thread(target=check_activity, kwargs={"notify": notify})
    thread.daemon = True
    thread.start()


def check_local_async():
    thread = threading.Thread(target=check_local)
    thread.daemon = True
    thread.start()
