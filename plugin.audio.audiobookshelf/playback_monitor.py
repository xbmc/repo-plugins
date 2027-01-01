import sys
import xbmc
import xbmcaddon
import xbmcgui
import time
import threading

ACTIVE_MONITOR_PROPERTY = 'audiobookshelf.active_monitor'


def selftest_playing():
    """Whether this run of the add-on is Test connection's play
    (selftest.check_playback marks its address). The play routes then start
    at 0 without asking or looking up progress, and nothing is synced to the
    server or saved as local progress (default.py; and below, as a last guard,
    no PlaybackMonitor runs). The mark is in the address, not in a window
    property the test clears: an item that starts only after the test gave up
    must not be synced either."""
    return '&test=1' in ''.join(sys.argv[2:3])


_kodi_monitor = None


def kodi_closing(seconds):
    """Wait up to `seconds`; True if Kodi asked add-ons to stop (unlike xbmc.sleep,
    this wakes as soon as it does)."""
    global _kodi_monitor
    if _kodi_monitor is None:
        _kodi_monitor = xbmc.Monitor()
    return _kodi_monitor.waitForAbort(seconds) is True


def chapter_title(chapters, position):
    """Label for the chapter playing at `position` (seconds into the book), or None."""
    for i, ch in enumerate(sorted(chapters or [], key=lambda c: c.get('start', 0))):
        if ch.get('start', 0) <= position < (ch.get('end') or float('inf')):
            title = str(ch.get('title') or '').strip()
            if not title:
                return f'Chapter {i + 1}'
            return f'Chapter {title}' if title.isdigit() else title
    return None

from library_service import redact
# Import from sync_manager for all progress operations
from sync_manager import (
    get_sync_manager, 
    get_local_progress, 
    save_local_progress, 
    get_best_resume_position,
    sync_all_to_server,
    mark_synced,
    reached_finish
)


class PlaybackMonitor:
    """Monitor playback and sync progress - works for both streamed and downloaded content"""
    
    def __init__(self, library_service, item_id, duration, episode_id=None,
                 sync_enabled=True, sync_on_stop=True, sync_interval=15,
                 finished_threshold=0.95, file_offset=0, expected_file=None,
                 chapters=None, now_playing=None):
        """
        Initialize playback monitor.
        
        Args:
            library_service: Service for server communication
            item_id: Library item ID
            duration: Total duration of the OVERALL audiobook (not just this file)
            episode_id: Episode ID (for podcasts)
            sync_enabled: Whether to sync progress
            sync_on_stop: Whether to sync when playback stops
            sync_interval: Interval between syncs in seconds
            finished_threshold: Progress percentage to mark as finished
            file_offset: For multi-file audiobooks, where this file starts in the 
                        overall timeline. Added to player position for sync.
            expected_file: Path or URL this monitor is for, so it doesn't attach
                        to the previous playlist item while Kodi switches over.
            chapters: The book's chapters, to show the current one as the title.
            now_playing: {'path', 'book', 'artist', 'duration'} of the playing item.
        """
        self.library_service = library_service
        self.item_id = item_id
        self.episode_id = episode_id
        self.duration = duration if duration and duration > 1 else 0  # 0 = unknown
        self.player = xbmc.Player()
        self.session_id = None
        self.is_monitoring = False
        self.monitor_thread = None
        self.sync_enabled = sync_enabled
        self.sync_on_stop = sync_on_stop
        self.sync_interval = sync_interval
        self.finished_threshold = finished_threshold
        self.file_offset = file_offset  # Offset for multi-file audiobooks
        self.start_position = 0
        self.last_position = 0
        self.last_synced_position = 0
        self.is_finished = False
        # File this monitor tracks; stop when the playlist moves on.
        self.playing_file = None
        self.expected_file = expected_file
        self.chapters = chapters or []
        self.now_playing = now_playing or {}
        self._shown_chapter = None
        try:
            self.previous_file = self.player.getPlayingFile() if self.player.isPlaying() else None
        except Exception:
            self.previous_file = None

        # Initialize sync manager with library service
        self.sync_mgr = get_sync_manager()
        self.sync_mgr.set_library_service(library_service)
        
        key = f"{item_id}_{episode_id}" if episode_id else item_id
        xbmc.log(f"[MONITOR] Created for {key}, duration={duration:.1f}s, file_offset={file_offset:.1f}s, "
                f"sync_enabled={sync_enabled}, library_service={'YES' if library_service else 'NO'}", xbmc.LOGINFO)
    
    def start_monitoring_async(self, start_position=0):
        """Start monitoring in background"""
        if selftest_playing():
            xbmc.log("[MONITOR] Test connection's play: not monitored, nothing synced", xbmc.LOGINFO)
            return
        self.start_position = start_position
        self.is_monitoring = True
        self.superseded = False
        # Only the newest monitor runs; older ones (previous item, or the same book
        # started again) stop instead of saving the new playback's position.
        self.token = f"{time.time()}-{id(self)}"
        xbmcgui.Window(10000).setProperty(ACTIVE_MONITOR_PROPERTY, self.token)
        
        self.monitor_thread = threading.Thread(target=self._monitor_worker, daemon=True)
        self.monitor_thread.start()
        
        xbmc.log(f"[MONITOR] Started for {self.item_id} at {start_position:.1f}s", xbmc.LOGINFO)
    
    def _monitor_worker(self):
        """Background monitoring worker"""
        try:
            if not self._wait_for_our_file():
                xbmc.log("[MONITOR] Our file never started playing", xbmc.LOGWARNING)
                return

            if kodi_closing(0.5):
                return
            
            # Try to get duration from player if we don't have a valid one
            if self.duration <= 1:
                try:
                    player_duration = self.player.getTotalTime()
                    if player_duration > 1:
                        self.duration = player_duration
                        xbmc.log(f"[MONITOR] Got duration from player: {self.duration:.1f}s", xbmc.LOGINFO)
                except:
                    pass
            
            # Seek to the start position. If Kodi ignores the seek, the player is at
            # the wrong place, so nothing it reports may be saved over real progress.
            self.position_trusted = True
            if self.start_position > 0 and not self._seek_to_start():
                self.position_trusted = False
                xbmc.log(f"[MONITOR] Could not seek to {self.start_position:.1f}s; "
                         f"not saving progress for this playback", xbmc.LOGWARNING)
                xbmcgui.Dialog().notification('Audiobookshelf', 'Could not jump to the saved position; '
                                              'progress will not be saved', xbmcgui.NOTIFICATION_WARNING, 6000)
            
            # Start session if we have library service
            if self.library_service and self.sync_enabled:
                try:
                    session = self.library_service.start_playback_session(self.item_id, self.episode_id)
                    if session:
                        self.session_id = session.get('id')
                        xbmc.log(f"[MONITOR] Started session: {self.session_id}", xbmc.LOGINFO)
                except Exception as e:
                    xbmc.log(f"[MONITOR] Session start error: {redact(e)}", xbmc.LOGDEBUG)
            
            # Bind this monitor to the file that is now playing.
            try:
                self.playing_file = self.player.getPlayingFile()
            except Exception:
                self.playing_file = None

            self._shown_chapter = chapter_title(self.chapters, self.start_position + self.file_offset)
            xbmc.log(f"[MONITOR] {len(self.chapters)} chapters; starting in: {self._shown_chapter}", xbmc.LOGINFO)
            last_sync_time = time.time()
            self.last_position = self.start_position
            self.last_synced_position = self.start_position
            # For time_listened since the last session sync.
            self._session_clock = time.time()
            self._session_position = self.start_position + self.file_offset

            # Main monitoring loop
            while self.is_monitoring:
                try:
                    if not self.player.isPlayingAudio():
                        xbmc.log("[MONITOR] Audio playback stopped", xbmc.LOGINFO)
                        break

                    # Playlist advanced: stop before saving the next item's time here.
                    # Checked before the takeover below so a finished episode still gets
                    # its final save (and is marked finished) when the queue moves on.
                    if self.playing_file:
                        try:
                            current_file = self.player.getPlayingFile()
                        except Exception:
                            current_file = self.playing_file
                        # A chapter title update makes Kodi report our plugin path as the
                        # playing file (Python can't set the update's dynamic path).
                        if current_file and current_file not in (self.playing_file,
                                                                 self.now_playing.get('path')):
                            xbmc.log("[MONITOR] Playing file changed (playlist advanced); stopping monitor", xbmc.LOGINFO)
                            break

                    # Same file started again elsewhere: the new monitor owns it now.
                    if xbmcgui.Window(10000).getProperty(ACTIVE_MONITOR_PROPERTY) != self.token:
                        xbmc.log("[MONITOR] A newer playback took over; stopping", xbmc.LOGINFO)
                        self.superseded = True
                        break

                    current_time = self.player.getTime()
                    self.last_position = current_time
                    self._update_chapter(current_time + self.file_offset)
                    
                    # Update duration from player if still not set properly
                    if self.duration <= 1:
                        try:
                            player_duration = self.player.getTotalTime()
                            if player_duration > 1:
                                self.duration = player_duration
                                xbmc.log(f"[MONITOR] Updated duration from player: {self.duration:.1f}s", xbmc.LOGINFO)
                        except:
                            pass
                    
                    # Periodic sync
                    elapsed = time.time() - last_sync_time
                    if self.sync_enabled and self.position_trusted and elapsed >= self.sync_interval:
                        # Only sync if position changed significantly (more than 5 seconds)
                        if abs(current_time - self.last_synced_position) > 5:
                            xbmc.log(f"[MONITOR] Periodic sync at {current_time:.1f}s", xbmc.LOGINFO)
                            self._save_progress(current_time, is_final=False)
                            self._sync_session(current_time)
                            self.last_synced_position = current_time
                        last_sync_time = time.time()
                    
                except Exception as e:
                    xbmc.log(f"[MONITOR] Loop error: {redact(e)}", xbmc.LOGERROR)
                
                if kodi_closing(0.5):  # Short, so the stop position is saved before lists refresh
                    break

            if self.superseded:
                # The newer monitor owns this playback, and the server already closed
                # this session when the new one started on this device.
                xbmc.log("[MONITOR] Stopped", xbmc.LOGINFO)
                return

            # Final sync when playback stops
            if self.sync_on_stop and self.position_trusted and self.last_position > 0:
                xbmc.log(f"[MONITOR] Final sync at {self.last_position:.1f}s", xbmc.LOGINFO)
                self._save_progress(self.last_position, is_final=True)
            
            # Close session. The server saves a position sent here as progress,
            # so only send it when "Sync when playback stops" is on. If the next item
            # has started, the server already closed ours when it opened a new one.
            next_started = xbmcgui.Window(10000).getProperty(ACTIVE_MONITOR_PROPERTY) != self.token
            if self.session_id and self.library_service and not next_started:
                try:
                    if self.sync_on_stop and self.position_trusted:
                        self.library_service.close_playback_session(
                            self.session_id,
                            current_time=self.last_position + self.file_offset,
                            duration=self.duration,
                            time_listened=self._listened_since_last_sync(self.last_position)
                        )
                    else:
                        self.library_service.close_playback_session(self.session_id)
                    xbmc.log(f"[MONITOR] Closed session: {self.session_id}", xbmc.LOGINFO)
                except:
                    pass
            
            self._refresh_listing()
            xbmc.log("[MONITOR] Stopped", xbmc.LOGINFO)
            
        except Exception as e:
            xbmc.log(f"[MONITOR] Worker error: {redact(e)}", xbmc.LOGERROR)
    
    def _seek_to_start(self, attempts=3):
        """Seek to start_position and confirm the player got there, retrying if not."""
        target = self.start_position
        # Kodi is normally told the start position up front; then no seek is needed.
        # The first time it reports shows whether it did, so wait for that (opening a
        # long local file can take several seconds) but no longer.
        for _ in range(40):
            try:
                now = self.player.getTime()
            except Exception:
                now = 0
            if abs(now - target) < 30:
                xbmc.log(f"[MONITOR] Started at {target:.1f}s (no seek needed)", xbmc.LOGINFO)
                return True
            if now > 0:
                break
            if kodi_closing(0.25):
                return False
        for attempt in range(1, attempts + 1):
            for _ in range(10):  # Wait (up to 5s) until the stream reports its length
                try:
                    if self.player.getTotalTime() > 0:
                        break
                except Exception:
                    pass
                if kodi_closing(0.5):
                    return False
            try:
                self.player.seekTime(target)
            except Exception as e:
                xbmc.log(f"[MONITOR] Seek error: {redact(e)}", xbmc.LOGWARNING)
            for _ in range(10):  # Up to 5s for the seek to land
                if kodi_closing(0.5):
                    return False
                try:
                    if abs(self.player.getTime() - target) < 30:
                        xbmc.log(f"[MONITOR] Seeked to {target:.1f}s (attempt {attempt})", xbmc.LOGINFO)
                        return True
                except Exception:
                    pass
            try:
                now = self.player.getTime()
            except Exception:
                now = -1
            xbmc.log(f"[MONITOR] Seek to {target:.1f}s didn't land (player at {now:.1f}s), "
                     f"attempt {attempt}/{attempts}", xbmc.LOGWARNING)
        return False

    def _update_chapter(self, overall_time):
        """Show the current chapter as the now-playing title when it changes."""
        label = chapter_title(self.chapters, overall_time)
        if not label or label == self._shown_chapter or not self.now_playing.get('path'):
            return
        self._shown_chapter = label
        try:
            # Kodi matches the update to the playing item by its plugin path. It also
            # copies that path onto the playing item as its file, which the loop allows for.
            li = xbmcgui.ListItem(label=label, path=self.now_playing['path'])
            tag = li.getMusicInfoTag()
            tag.setTitle(label)
            tag.setAlbum(self.now_playing.get('book', ''))
            if self.now_playing.get('artist'):
                tag.setArtist(self.now_playing['artist'])
            if self.now_playing.get('duration'):
                tag.setDuration(int(self.now_playing['duration']))
            self.player.updateInfoTag(li)
            xbmc.log(f"[MONITOR] Now playing: {label}", xbmc.LOGINFO)
        except Exception as e:
            xbmc.log(f"[MONITOR] Chapter title update failed ({label}): {redact(e)}", xbmc.LOGWARNING)

    def _refresh_listing(self):
        """Kodi refreshes the folder as playback stops, before the final position is
        saved, so refresh it again if one of our folders is showing. Two reloads at
        once can leave the list doubled, so let Kodi's start and finish first."""
        def ours_showing():
            # A condition rather than getInfoLabel: reading the folder path from this
            # thread while Kodi reloads the folder could crash Kodi.
            return not self.player.isPlaying() and xbmc.getCondVisibility(
                'String.StartsWith(Container.FolderPath,plugin://plugin.audio.audiobookshelf)')
        try:
            if not ours_showing():
                return
            for _ in range(20):  # Up to 2s for Kodi's own reload to start
                if xbmc.getCondVisibility('Container.IsUpdating'):
                    break
                if kodi_closing(0.1):
                    return
            for _ in range(100):  # ...and up to 10s for it to finish
                if not xbmc.getCondVisibility('Container.IsUpdating'):
                    break
                if kodi_closing(0.1):
                    return
            if ours_showing():
                xbmc.executebuiltin('Container.Refresh')
        except Exception:
            pass

    def _current_file(self):
        try:
            return (self.player.getPlayingFile() or '').split('|')[0] if self.player.isPlaying() else None
        except Exception:
            return None

    def _wait_for_our_file(self, timeout=30):
        """Wait until the player is on this monitor's file, not the item before it."""
        expected = (self.expected_file or '').split('|')[0]
        for _ in range(timeout * 2):
            current = self._current_file()
            if current and (current == expected or (not expected and current != self.previous_file)):
                return True
            if kodi_closing(0.5):
                return False
        # Path didn't match exactly (e.g. Kodi rewrote the URL): accept a new file.
        current = self._current_file()
        return bool(current) and current != self.previous_file

    def _listened_since_last_sync(self, current_time):
        """Seconds listened since the last sync: min(position delta, wall-clock time)."""
        overall_time = current_time + self.file_offset
        wall_elapsed = time.time() - getattr(self, '_session_clock', time.time())
        position_delta = overall_time - getattr(self, '_session_position', overall_time)
        return max(0, min(position_delta, wall_elapsed))

    def _sync_session(self, current_time):
        """Push the current position to the open server-side playback session."""
        if not self.session_id or not self.library_service:
            return
        try:
            overall_time = current_time + self.file_offset
            listened = self._listened_since_last_sync(current_time)
            result = self.library_service.sync_playback_session(
                self.session_id, overall_time, self.duration, time_listened=listened)
            if result is None:
                # Keep the counters so the next sync includes this stretch.
                xbmc.log("[MONITOR] Session sync failed; will retry with the next sync", xbmc.LOGDEBUG)
                return
            self._session_clock = time.time()
            self._session_position = overall_time
            xbmc.log(f"[MONITOR] Session synced at {overall_time:.1f}s "
                     f"(+{listened:.0f}s listened)", xbmc.LOGDEBUG)
        except Exception as e:
            xbmc.log(f"[MONITOR] Session sync error: {redact(e)}", xbmc.LOGDEBUG)

    def _save_progress(self, current_time, is_final=False):
        """Save progress using sync_manager"""
        try:
            # Add file_offset to get the overall audiobook position
            # current_time is the position within this file
            # file_offset is where this file starts in the overall audiobook
            overall_time = current_time + self.file_offset
            
            progress_pct = overall_time / self.duration if self.duration > 0 else 0

            # Only the final save can mark finished, and only with a known duration
            finished = is_final and reached_finish(overall_time, self.duration, self.finished_threshold)
            if finished:
                xbmc.log(f"[MONITOR] Marking as finished at {overall_time:.1f}s of {self.duration:.1f}s "
                         f"(threshold {self.finished_threshold})", xbmc.LOGINFO)
            
            if finished:
                self.is_finished = True
            
            xbmc.log(f"[MONITOR] Saving: file_time={current_time:.1f}s + offset={self.file_offset:.1f}s = "
                    f"overall={overall_time:.1f}s / {self.duration:.1f}s ({progress_pct*100:.1f}%) "
                    f"finished={finished} is_final={is_final}", xbmc.LOGINFO)
            
            # Use sync_manager for all progress operations - pass OVERALL time
            if is_final:
                # Final sync - use on_playback_stop for full sync handling
                self.sync_mgr.on_playback_stop(
                    self.item_id, 
                    self.episode_id, 
                    overall_time,  # Use overall time, not file time
                    self.duration, 
                    is_finished=finished
                )
            else:
                # Periodic sync
                self.sync_mgr.on_playback_progress(
                    self.item_id, 
                    self.episode_id, 
                    overall_time,  # Use overall time, not file time
                    self.duration, 
                    is_finished=finished
                )
            
        except Exception as e:
            xbmc.log(f"[MONITOR] Save progress error: {redact(e)}", xbmc.LOGERROR)
    
    def stop_monitoring(self):
        """Stop monitoring"""
        self.is_monitoring = False
        
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=5)


# Re-export the functions from sync_manager for backward compatibility
# These are already imported at the top and can be used directly:
# - get_local_progress
# - save_local_progress  
# - get_best_resume_position
# - sync_all_to_server
# - mark_synced

# For explicit backward compatibility exports
__all__ = [
    'PlaybackMonitor',
    'get_local_progress',
    'save_local_progress',
    'get_best_resume_position',
    'sync_all_to_server',
    'mark_synced'
]
