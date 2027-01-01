import threading
import time
import urllib.parse

import requests
import xbmc
import xbmcaddon
import xbmcgui

from resources.lib import oauth, sync_core, sync_orchestrator, title_sync
from resources.lib.mdblist_api import MDBListApiError, is_connected, parse_retry_after
from resources.lib.timer import Timer
from resources.lib.utils import jsonrpc_request, fix_unique_ids, request_error


REQUEST_TIMEOUT_SECONDS = 5
REQUEST_RETRY_ATTEMPTS = 2
REQUEST_RETRY_BACKOFF_SECONDS = 1
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
# How long interval scrobbles pause after a 429 that carries no Retry-After
INTERVAL_RATE_LIMIT_PAUSE_SECONDS = 600
# Default and floor for the user's interval setting. A start already carries
# the progress and the server runs the session on from it, so ticks only
# matter when Kodi dies without sending a stop
DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 5
# How often the cached playback position is refreshed while playing -- local
# only, no request. Kodi can't report the position once playback has stopped
# or ended, so a stop, an end and the rating prompt all go by this cache; at
# the interval scrobble's 15 minutes it could be that far behind
POSITION_REFRESH_SECONDS = 5
# An end within this many refreshes of the last position read counts as
# played to the end (timer ticks can run late on a busy device)...
END_MARGIN_REFRESHES = 6
# ...or within this share of the runtime, whichever is larger: Kodi can
# overstate the runtime of a recording or stream without an index
END_MARGIN_FRACTION = 0.05
# Skipping through a video is one seek, sent once there's no other for this long
SEEK_QUIET_SECONDS = 3
DEFAULT_BASE_URL = "https://api.mdblist.com"
# Scrobble v2: a start or pause never marks watched; a stop at or past the
# watched mark records the play at the stop time
START_ENDPOINT = "/v2/scrobble/start"
PAUSE_ENDPOINT = "/v2/scrobble/pause"
STOP_ENDPOINT = "/v2/scrobble/stop"
# The player name MDBList shows for this add-on's sessions ("Scrobbling from
# ..."), sent on every call: a start then pauses only what this add-on left
# playing. Names the add-on too, not just Kodi, so its sessions are told apart
# from any other Kodi add-on reporting to MDBList
APP_NAME = "Kodi (MDBList add-on)"


class PlayerMonitor(xbmc.Player):
    def __init__(self):
        super().__init__()

        self.settings = None
        self.interval_timer = None
        self.position_timer = None
        self.seek_timer = None
        self.interval_paused_until = 0.0
        self.interval_skip_title = False

        self.playing_file = None
        self.total_time = None
        self.current_time = None
        # Bumped when an item opens or the state is reset: a position read
        # begun before (e.g. a timer tick still running after its timer was
        # stopped) is then dropped, not written over the new item's state
        self.playback_generation = 0
        self.position_lock = threading.Lock()

        self.video_info = {}
        self.rating_prompt_shown = False
        self.rating_save_error = None
        self.rating_sent_later = False

        self.load_settings()

    def show_message(self, message: str, error: bool = False):
        params = {"title": "MDBList Scrobbler", "message": message}
        if error:
            params["image"] = "error"
        jsonrpc_request("GUI.ShowNotification", params)

    def load_settings(self):
        self.settings = xbmcaddon.Addon().getSettings()

    def get_string_setting(self, setting_id: str, default: str = ""):
        try:
            return self.settings.getString(setting_id) or default
        except Exception as exception:
            xbmc.log(
                "MDBList Scrobbler: String setting '{}' unavailable, using default - {}".format(
                    setting_id, exception
                ),
                level=xbmc.LOGDEBUG,
            )
            return default

    def get_bool_setting(self, setting_id: str, default: bool = False):
        try:
            return self.settings.getBool(setting_id)
        except Exception as exception:
            xbmc.log(
                "MDBList Scrobbler: Boolean setting '{}' unavailable, using default={} - {}".format(
                    setting_id, default, exception
                ),
                level=xbmc.LOGDEBUG,
            )
            return default

    def get_int_setting(self, setting_id: str, default: int = 0):
        try:
            return self.settings.getInt(setting_id)
        except Exception as exception:
            xbmc.log(
                "MDBList Scrobbler: Integer setting '{}' unavailable, using default={} - {}".format(
                    setting_id, default, exception
                ),
                level=xbmc.LOGDEBUG,
            )
            return default

    def build_payload(self, event: str):
        if not self.video_info:
            return None

        media_type = self.video_info.get("type")

        if media_type not in ("movie", "episode"):
            xbmc.log(
                "MDBList Scrobbler: Skipping item with unsupported media type '{}' title='{}' uniqueid={}".format(
                    media_type, self.display_title(), self.video_info.get("uniqueid", {})
                ),
                level=xbmc.LOGDEBUG,
            )
            return None

        if not self.get_bool_setting("mediatype.{}".format(media_type), True):
            xbmc.log("MDBList Scrobbler: Scrobbling disabled for media type '{}'".format(media_type), level=xbmc.LOGDEBUG)
            return None

        # The cached position, which every event refreshes before sending
        # (update_time): it is checked to be this item's. Kodi's own may be
        # the next playlist item's already, when it opens as this one ends.
        total_time = self.total_time
        current_time = self.current_time

        if total_time is not None:
            if total_time < 0:
                total_time = 0
            else:
                total_time = int(total_time)

        if current_time is not None:
            if current_time < 0:
                current_time = 0
            else:
                current_time = int(current_time)

        if total_time and current_time is not None:
            progress_percent = round((current_time / total_time) * 100, 2)
        else:
            xbmc.log(
                "MDBList Scrobbler: Skipping {} event due to missing/invalid playback time (total={}, current={})".format(
                    event, total_time, current_time
                ),
                level=xbmc.LOGDEBUG,
            )
            return None

        if media_type == "episode":
            show_ids = fix_unique_ids(self.video_info.get("tvshow", {}).get("uniqueid", {}), media_type)
            # The episode's own ids (TVDB/TMDb episode id) let MDBList resolve the
            # exact episode even when the library numbers it differently from TMDb
            # (TVDB-ordered anime). Not when they had to stand in for the show ids.
            episode_ids = self.mdblist_episode_ids()
            if not show_ids:
                show_ids = fix_unique_ids(self.video_info.get("uniqueid", {}), media_type)
            if not show_ids:
                xbmc.log("MDBList Scrobbler: Skipping episode scrobble, no supported show IDs found", level=xbmc.LOGWARNING)
                return None

            episode_ref = {"number": self.video_info.get("episode")}
            if episode_ids:
                episode_ref["ids"] = episode_ids
            return {
                "show": {
                    "ids": show_ids,
                    "season": {
                        "number": self.video_info.get("season"),
                        "episode": episode_ref,
                    }
                },
                "progress": progress_percent,
                "app_name": APP_NAME,
                "app_version": xbmcaddon.Addon().getAddonInfo("version")
            }

        if media_type == "movie":
            movie_ids = fix_unique_ids(self.video_info.get("uniqueid", {}), media_type)
            # Unlike the sync, MDBList's scrobbling doesn't know movies by TVDB id
            movie_ids.pop("tvdb", None)
            if not movie_ids:
                xbmc.log("MDBList Scrobbler: Skipping movie scrobble, no supported movie IDs found", level=xbmc.LOGWARNING)
                return None

            return {
                "movie": {
                    "ids": movie_ids
                },
                "progress": progress_percent,
                "app_name": APP_NAME,
                "app_version": xbmcaddon.Addon().getAddonInfo("version")
            }

        return None

    def send_request(self, event: str):
        if not self.get_bool_setting("event.{}".format(event), True):
            xbmc.log("MDBList Scrobbler: Event '{}' disabled in settings, skipping".format(event), level=xbmc.LOGDEBUG)
            return

        if event == "interval" and (self.interval_skip_title or time.monotonic() < self.interval_paused_until):
            xbmc.log("MDBList Scrobbler: Interval scrobbles paused, skipping", level=xbmc.LOGDEBUG)
            return

        video_info = self.video_info
        json_data = self.build_payload(event)
        if not json_data:
            return

        access_token = oauth.ensure_valid_token()
        apikey = "" if access_token else self.get_string_setting("apikey")

        if not access_token and not apikey:
            xbmc.log("MDBList Scrobbler: Not authenticated (no OAuth token or API key configured)", level=xbmc.LOGERROR)
            self.show_message("Not authenticated. Open addon settings to connect.")
            return

        endpoint = self.event_to_endpoint(event)
        if not endpoint:
            return

        if access_token:
            url = "{}{}".format(DEFAULT_BASE_URL, endpoint)
            headers = {"Authorization": "Bearer {}".format(access_token)}
        else:
            url = "{}{}?apikey={}".format(DEFAULT_BASE_URL, endpoint, apikey)
            headers = None

        response = self.post_scrobble_request(event, endpoint, url, json_data, headers)
        if response is None:
            return

        if response.status_code == 409:
            # Already recorded within 24 hours (e.g. a rewatch, or a second stop
            # of the same play): nothing was saved, and nothing is wrong
            xbmc.log("MDBList Scrobbler: '{}' to {} already recorded recently (409)".format(event, endpoint), level=xbmc.LOGDEBUG)
            return

        if response.status_code >= 400:
            if response.status_code == 429:
                # Daily quota or short-window throttle: every further tick
                # would only spend more of it
                retry_after = parse_retry_after(response)
                self.interval_paused_until = time.monotonic() + (
                    retry_after if retry_after is not None else INTERVAL_RATE_LIMIT_PAUSE_SECONDS
                )
            elif response.status_code == 404 and endpoint == START_ENDPOINT and self.video_info is video_info:
                # MDBList doesn't know this title; re-sending it every tick
                # won't change that before the playback ends (unless a newer
                # playback started while this request was in flight)
                self.interval_skip_title = True

            response_snippet = response.text[:200]
            xbmc.log(
                "MDBList Scrobbler: API error {} on {} payload={} response={}".format(
                    response.status_code, endpoint, json_data, response_snippet
                ),
                level=xbmc.LOGERROR,
            )
            return

        xbmc.log("MDBList Scrobbler: Scrobbled '{}' to {} ({})".format(event, endpoint, response.status_code), level=xbmc.LOGDEBUG)

    def post_scrobble_request(self, event: str, endpoint: str, url: str, json_data: dict, headers):
        for attempt in range(1, REQUEST_RETRY_ATTEMPTS + 1):
            try:
                response = requests.post(url, json=json_data, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            except requests.exceptions.RequestException as exception:
                if attempt < REQUEST_RETRY_ATTEMPTS:
                    xbmc.log(
                        "MDBList Scrobbler: Request failed on attempt {}/{} for '{}' - {}".format(
                            attempt, REQUEST_RETRY_ATTEMPTS, event, request_error(exception)
                        ),
                        level=xbmc.LOGWARNING,
                    )
                    time.sleep(REQUEST_RETRY_BACKOFF_SECONDS * attempt)
                    continue

                xbmc.log(
                    "MDBList Scrobbler: Request failed after {} attempts for '{}' - {}".format(
                        REQUEST_RETRY_ATTEMPTS, event, request_error(exception)
                    ),
                    level=xbmc.LOGWARNING,
                )
                return None
            except Exception as exception:
                xbmc.log(
                    "MDBList Scrobbler: Unexpected failure for '{}' - {}".format(event, request_error(exception)),
                    level=xbmc.LOGERROR,
                )
                return None

            # Only a stop is worth retrying a 429 for (it can be what marks
            # the title watched); anything else would land stale
            rate_limited = response.status_code == 429 and event not in ("stop", "end")
            if response.status_code in RETRYABLE_STATUS_CODES and not rate_limited and attempt < REQUEST_RETRY_ATTEMPTS:
                xbmc.log(
                    "MDBList Scrobbler: Retryable API error {} on {} attempt {}/{}".format(
                        response.status_code, endpoint, attempt, REQUEST_RETRY_ATTEMPTS
                    ),
                    level=xbmc.LOGWARNING,
                )
                time.sleep(REQUEST_RETRY_BACKOFF_SECONDS * attempt)
                continue

            return response

        return None

    def event_to_endpoint(self, event: str):
        if event in ["start", "resume", "seek", "interval"]:
            return START_ENDPOINT
        if event == "pause":
            return PAUSE_ENDPOINT
        if event in ["stop", "end"]:
            return STOP_ENDPOINT
        return None

    def infer_media_type(self, item: dict):
        media_type = item.get("type")
        if media_type in ("movie", "episode"):
            return media_type

        # Live TV: the EPG programme's title plus the PVR's own uniqueid would
        # otherwise read as a movie below
        if media_type == "channel" or (item.get("file") or "").startswith("pvr://channels/"):
            return media_type

        season = item.get("season")
        episode = item.get("episode")
        if season not in (None, -1, "") or episode not in (None, -1, ""):
            return "episode"

        if item.get("showtitle") or item.get("firstaired") or item.get("tvshowid") not in (None, -1, ""):
            return "episode"

        if item.get("title") and (item.get("premiered") or item.get("year") or item.get("uniqueid")):
            return "movie"

        return media_type

    def apply_tmdb_helper_fallback(self):
        if not self.video_info:
            return

        file_path = self.video_info.get("file") or ""
        if not file_path.startswith("plugin://plugin.video.themoviedb.helper/"):
            return

        query = urllib.parse.urlsplit(file_path).query
        params = {key: values[-1] for key, values in urllib.parse.parse_qs(query).items() if values}

        tmdb_type = params.get("tmdb_type")
        tmdb_id = params.get("tmdb_id")
        if not tmdb_id:
            return

        if tmdb_type == "movie":
            self.video_info["type"] = "movie"
            self.video_info["uniqueid"] = {"tmdb": tmdb_id}
            return

        if tmdb_type != "tv":
            return

        season = params.get("season")
        episode = params.get("episode")
        if not season or not episode:
            return

        self.video_info["type"] = "episode"
        self.video_info["season"] = int(season) if season.isdigit() else season
        self.video_info["episode"] = int(episode) if episode.isdigit() else episode
        self.video_info["tvshow"] = {"uniqueid": {"tmdb": tmdb_id}}

    def display_title(self):
        if not self.video_info:
            return ""

        return (
            self.video_info.get("title")
            or self.video_info.get("showtitle")
            or self.video_info.get("label")
            or ""
        )

    def fetch_video_info(self):
        try:
            self.video_info = jsonrpc_request(
                "Player.GetItem",
                {
                    "playerid": 1,
                    "properties": [
                        "title",
                        "tvshowid",
                        "showtitle",
                        "season",
                        "episode",
                        "firstaired",
                        "premiered",
                        "year",
                        "uniqueid",
                        "file",
                    ],
                },
            ).get("item")
        except Exception as e:
            xbmc.log("MDBList Scrobbler: fetch_video_info failed - {}".format(e), level=xbmc.LOGERROR)
            self.video_info = None

        if not self.video_info:
            xbmc.log("MDBList Scrobbler: No video info available, scrobbling disabled for this item", level=xbmc.LOGDEBUG)
            return

        self.apply_tmdb_helper_fallback()

        # A PVR item's "unknown" uniqueid is the backend's own id (channel,
        # broadcast, recording) -- fix_unique_ids would coerce a numeric one
        # to a TMDb id and scrobble/rate an unrelated movie
        uniqueid = self.video_info.get("uniqueid")
        if (self.video_info.get("file") or "").startswith("pvr://") and isinstance(uniqueid, dict) and "unknown" in uniqueid:
            self.video_info["uniqueid"] = {key: value for key, value in uniqueid.items() if key != "unknown"}

        media_type = self.video_info.get("type")
        inferred_media_type = self.infer_media_type(self.video_info)
        if inferred_media_type != media_type:
            xbmc.log(
                "MDBList Scrobbler: Inferred item type '{}' from Kodi type '{}'".format(
                    inferred_media_type, media_type
                ),
                level=xbmc.LOGDEBUG,
            )
            self.video_info["type"] = inferred_media_type
            media_type = inferred_media_type
            # Kodi's id belongs to its own type's table (a channel, a plugin
            # item), never a library movie/episode -- rating it as one would
            # overwrite an unrelated library item's rating
            self.video_info["id"] = -1

        item_id = self.video_info.get("id")
        uniqueid = self.video_info.get("uniqueid", {})
        xbmc.log(
            "MDBList Scrobbler: Detected item type={} id={} uniqueid={} title={}".format(
                media_type, item_id, uniqueid, self.display_title()
            ),
            level=xbmc.LOGDEBUG,
        )

        if media_type == "episode":
            tvshowid = self.video_info.get("tvshowid")
            if tvshowid and tvshowid != -1:
                try:
                    tvshow = jsonrpc_request("VideoLibrary.GetTVShowDetails", {"tvshowid": tvshowid, "properties": ["uniqueid"]}).get("tvshowdetails")
                    self.video_info["tvshow"] = tvshow or {}
                    xbmc.log("MDBList Scrobbler: tvshow uniqueid={}".format(self.video_info["tvshow"].get("uniqueid", {})), level=xbmc.LOGDEBUG)
                except Exception as e:
                    xbmc.log("MDBList Scrobbler: Failed to fetch tvshow details - {}".format(e), level=xbmc.LOGWARNING)
                    self.video_info["tvshow"] = {}
            else:
                xbmc.log("MDBList Scrobbler: tvshowid={}, skipping library lookup, will use existing IDs".format(tvshowid), level=xbmc.LOGDEBUG)
                if not self.video_info.get("tvshow"):
                    self.video_info["tvshow"] = {}

    def start_interval_timer(self):
        # Stop the one already held first: overwriting it left an orphaned
        # thread that kept scrobbling every tick until Kodi restarted
        self.stop_interval_timer()
        # Floored in case the setting is edited by hand: 0 would make the
        # timer's wait return at once and scrobble in a tight loop
        interval_minutes = max(self.get_int_setting("interval_minutes", DEFAULT_INTERVAL_MINUTES), MIN_INTERVAL_MINUTES)
        timer = Timer(interval_minutes * 60, lambda: self.onInterval(timer))
        self.interval_timer = timer
        timer.start()

        # Started and stopped with the interval timer, so pause, resume, a new
        # title and shutdown all handle it too
        position_timer = Timer(POSITION_REFRESH_SECONDS, lambda: self.update_time(from_timer=True))
        self.position_timer = position_timer
        position_timer.start()

    def stop_interval_timer(self):
        # What comes instead of a seek still held has the position too
        if self.seek_timer:
            self.seek_timer.stop()
            self.seek_timer = None

        if self.position_timer:
            self.position_timer.stop()
            self.position_timer = None

        if not self.interval_timer:
            return

        self.interval_timer.stop()
        self.interval_timer = None

    def update_time(self, from_timer=False, seek_to=None):
        """Caches the position. from_timer: a periodic read, not one for a
        player event, which may come before onPlayBackStarted when Kodi
        restarts the same file (repeat-one, or listed twice in a playlist):
        a jump from the end back to the start is then the next play, and
        isn't taken for this one's position. A real seek back is read by
        onPlayBackSeek.

        seek_to: where a seek goes, in seconds. Kodi says so before its own
        position has moved."""
        with self.position_lock:
            generation = self.playback_generation
        # Playback can end between the check and the reads (Kodi then raises):
        # keep the last position read rather than fail
        try:
            if not self.isPlaying():
                return
            playing_file = self.getPlayingFile()
            total_time = self.getTotalTime()
            current_time = self.getTime() if seek_to is None else seek_to
        except RuntimeError:
            return
        with self.position_lock:
            if generation != self.playback_generation or self.is_another_item(playing_file):
                return
            if from_timer and self.is_restart(total_time, current_time):
                return
            self.playing_file = playing_file
            self.total_time, self.current_time = total_time, current_time

    def new_playback_generation(self):
        """Drops any position read already under way: Timer.stop() doesn't
        wait for a tick in progress, which would otherwise finish after the
        reset and pin playing_file to the previous item."""
        with self.position_lock:
            self.playback_generation += 1

    def is_another_item(self, playing_file):
        """Whether a position read is from a different item than the one
        tracked: Kodi already moved to the next in a playlist, before
        onAVStarted finalizes this one with its cached position. Told by the
        file, not the runtime or position: a seek back in a recording whose
        runtime still grows is the same item."""
        return bool(self.playing_file) and playing_file != self.playing_file

    def is_restart(self, total_time, current_time):
        """Whether a read jumps from within the end margin of the cached
        position back out of it, as a restart of the same file does."""
        if not self.total_time or self.current_time is None:
            return False
        was_at_end = self.total_time - self.current_time <= self.end_margin(self.total_time)
        return was_at_end and total_time - current_time > self.end_margin(total_time)

    @staticmethod
    def end_margin(total_time):
        """How close to the end a position counts as played to the end."""
        return max(END_MARGIN_REFRESHES * POSITION_REFRESH_SECONDS, total_time * END_MARGIN_FRACTION)

    def mark_played_to_end(self):
        """Playback reached the end: the position is the whole runtime. Kodi
        can't be asked any more, and the cached one may be from up to
        POSITION_REFRESH_SECONDS before the end. Only when it was that close,
        though: a stream that drops or a file cut short also ends playback,
        far from the end, and that isn't a watch."""
        if not self.total_time or self.current_time is None:
            return
        if self.total_time - self.current_time <= self.end_margin(self.total_time):
            self.current_time = self.total_time

    def reset_playback_state(self):
        with self.position_lock:
            self.playback_generation += 1
            self.playing_file = None
            self.total_time = None
            self.current_time = None
        self.video_info = {}
        self.interval_skip_title = False
        self.rating_prompt_shown = False
        self.rating_save_error = None
        self.rating_sent_later = False

    def get_progress_percent(self):
        if not self.total_time or self.current_time is None:
            return None

        if self.total_time <= 0:
            return None

        current_time = min(max(int(self.current_time), 0), int(self.total_time))

        return round((current_time / int(self.total_time)) * 100, 2)

    def finalize_previous_playback_on_transition(self):
        self.stop_interval_timer()
        if not self.video_info:
            return

        progress_percent = self.get_progress_percent()
        if progress_percent is None or progress_percent <= 0:
            xbmc.log(
                "MDBList Scrobbler: Previous playback state found before new playback, but cached progress is unavailable or zero",
                level=xbmc.LOGDEBUG,
            )
            return

        xbmc.log(
            "MDBList Scrobbler: Finalizing previous playback before new playback starts (progress={})".format(
                progress_percent
            ),
            level=xbmc.LOGDEBUG,
        )
        self.send_request("stop")
        self.prompt_for_rating("stop")
        self.video_info = {}

    def should_prompt_for_rating(self, playback_event: str):
        if self.rating_prompt_shown or not self.video_info:
            return False

        if not self.get_bool_setting("rating.prompt.enabled", False):
            return False

        if playback_event == "end":
            if not self.get_bool_setting("rating.prompt.on_end", True):
                return False
        elif playback_event == "stop":
            if not self.get_bool_setting("rating.prompt.on_stop", True):
                return False
        else:
            return False

        media_type = self.video_info.get("type")
        if media_type == "movie":
            if not self.get_bool_setting("rating.prompt.movie", True):
                return False
            library_id = self.video_info.get("id")
        elif media_type == "episode":
            if not self.get_bool_setting("rating.prompt.episode", True):
                return False
            library_id = self.video_info.get("id")
        else:
            return False

        if library_id in (None, -1):
            if not self.get_bool_setting("rating.save.mdblist", True):
                xbmc.log("MDBList Scrobbler: Skipping rating prompt, item is not in Kodi library and saving to MDBList is disabled", level=xbmc.LOGDEBUG)
                return False
            if not self.mdblist_rating_ids():
                xbmc.log("MDBList Scrobbler: Skipping rating prompt, item is not in Kodi library and has no IDs MDBList supports", level=xbmc.LOGDEBUG)
                return False
            xbmc.log("MDBList Scrobbler: Item not in Kodi library, Kodi rating will be skipped but MDBList rating can proceed", level=xbmc.LOGDEBUG)

        if library_id not in (None, -1) and self.get_bool_setting("rating.prompt.unrated_only", True):
            media_type = self.video_info.get("type")
            try:
                if media_type == "movie":
                    details = jsonrpc_request("VideoLibrary.GetMovieDetails", {"movieid": library_id, "properties": ["userrating"]}).get("moviedetails", {})
                elif media_type == "episode":
                    details = jsonrpc_request("VideoLibrary.GetEpisodeDetails", {"episodeid": library_id, "properties": ["userrating"]}).get("episodedetails", {})
                else:
                    details = {}
                if int(details.get("userrating", 0) or 0) > 0:
                    return False
            except Exception as e:
                xbmc.log("MDBList Scrobbler: Failed to fetch userrating - {}".format(e), level=xbmc.LOGWARNING)

        progress_percent = self.get_progress_percent()
        if progress_percent is None:
            progress_percent = 100.0

        return progress_percent >= float(self.get_int_setting("rating.prompt.progress", 90))

    def mdblist_rating_ids(self):
        """The ids save_mdblist_rating would rate this item by: the movie's,
        or the show's (falling back to the episode's own) -- empty when
        MDBList couldn't identify it."""
        media_type = self.video_info.get("type")
        if media_type == "movie":
            return fix_unique_ids(self.video_info.get("uniqueid", {}), "movie")
        if media_type == "episode":
            return (
                fix_unique_ids(self.video_info.get("tvshow", {}).get("uniqueid", {}), "episode")
                or fix_unique_ids(self.video_info.get("uniqueid", {}), "episode")
            )
        return {}

    def mdblist_episode_ids(self):
        """The episode's own ids, when they aren't standing in for the show's."""
        show_ids = fix_unique_ids(self.video_info.get("tvshow", {}).get("uniqueid", {}), "episode")
        return fix_unique_ids(self.video_info.get("uniqueid", {}), "episode") if show_ids else {}

    def save_kodi_rating(self, rating: int):
        if not self.get_bool_setting("rating.save.kodi", True):
            return False

        media_type = self.video_info.get("type")
        library_id = self.video_info.get("id")

        if library_id in (None, -1):
            xbmc.log("MDBList Scrobbler: Skipping Kodi rating save, item is not in Kodi library", level=xbmc.LOGDEBUG)
            return False

        if media_type == "movie":
            method = "VideoLibrary.SetMovieDetails"
            params = {"movieid": library_id, "userrating": rating}
        elif media_type == "episode":
            method = "VideoLibrary.SetEpisodeDetails"
            params = {"episodeid": library_id, "userrating": rating}
        else:
            return False

        try:
            jsonrpc_request(method, params)
            self.video_info["userrating"] = rating
            return True
        except Exception as exception:
            xbmc.log("MDBList Scrobbler: Failed to save Kodi rating - {}".format(str(exception)), level=xbmc.LOGERROR)
            self.rating_save_error = "Kodi save failed"
            return False

    def save_mdblist_rating(self, rating: int):
        if not self.get_bool_setting("rating.save.mdblist", True):
            return False

        media_type = self.video_info.get("type")
        if media_type not in ("movie", "episode"):
            return False
        title = {
            "type": media_type, "ids": self.mdblist_rating_ids(), "season": self.video_info.get("season"), "episode": self.video_info.get("episode"),
            "episode_ids": self.mdblist_episode_ids() if media_type == "episode" else {},
        }
        if not sync_core.title_key(title):
            xbmc.log("MDBList Scrobbler: Cannot rate on MDBList, no supported IDs", level=xbmc.LOGWARNING)
            self.rating_save_error = "no supported IDs for MDBList"
            return False

        # With ratings synced, one that can't be sent now is by the next sync
        keep = self.get_bool_setting("sync.ratings.enabled", False) and is_connected()
        try:
            with sync_orchestrator.try_lock() as acquired:
                self.rating_sent_later = not title_sync.rate(title, rating, keep, send=acquired)
            return True
        except MDBListApiError as exception:
            xbmc.log("MDBList Scrobbler: MDBList rating request failed - {}".format(str(exception)), level=xbmc.LOGERROR)
            self.rating_save_error = "MDBList request failed"
            return False

    def prompt_for_rating(self, playback_event: str):
        if not self.should_prompt_for_rating(playback_event):
            return

        heading = "Rate {}".format(self.video_info.get("title") or self.video_info.get("showtitle") or "item")
        xbmc.log(
            "MDBList Scrobbler: Showing rating prompt for type={} id={} uniqueid={} tvshow_uniqueid={} season={} episode={}".format(
                self.video_info.get("type"), self.video_info.get("id"), self.video_info.get("uniqueid", {}),
                self.video_info.get("tvshow", {}).get("uniqueid", {}), self.video_info.get("season"),
                self.video_info.get("episode"),
            ),
            level=xbmc.LOGDEBUG,
        )
        choices = ["Skip"] + ["{}".format(value) for value in range(1, 11)]
        selection = xbmcgui.Dialog().select(heading, choices)

        self.rating_prompt_shown = True

        if selection <= 0:
            xbmc.log("MDBList Scrobbler: Rating prompt skipped by user", level=xbmc.LOGDEBUG)
            return

        rating = selection
        self.rating_save_error = None
        self.rating_sent_later = False
        saved = []
        if self.save_kodi_rating(rating):
            saved.append("Kodi")
        if self.save_mdblist_rating(rating):
            saved.append("MDBList" + (" (with the next sync)" if self.rating_sent_later else ""))

        xbmc.log(
            "MDBList Scrobbler: Rating prompt result rating={} saved={} error={}".format(
                rating, saved, self.rating_save_error
            ),
            level=xbmc.LOGDEBUG,
        )

        if saved and self.rating_save_error:
            # Saved to one side only (e.g. Kodi, but the MDBList request
            # failed): say so, since nothing retries it later
            self.show_message(
                "Saved {}/10 to {}, but {}".format(rating, " & ".join(saved), self.rating_save_error), error=True
            )
        elif saved:
            self.show_message("Saved {}/10 to {}".format(rating, " & ".join(saved)))
        elif self.rating_save_error:
            self.show_message("Could not save rating ({})".format(self.rating_save_error), error=True)

    def onPlayBackStarted(self):
        # A new item is opening (e.g. the next in a playlist): stop reading
        # the position, so the previous item keeps its own until onAVStarted
        # finalizes it
        self.stop_interval_timer()
        self.new_playback_generation()

    def onAVStarted(self):
        xbmc.log("MDBList Scrobbler: onAVStarted", level=xbmc.LOGDEBUG)
        self.load_settings()
        self.finalize_previous_playback_on_transition()
        self.reset_playback_state()
        self.fetch_video_info()
        self.update_time()

        self.send_request("start")
        self.start_interval_timer()

    def onPlayBackPaused(self):
        # Stopped first, so a tick during the pause request can't send a start after it
        self.stop_interval_timer()
        if not self.video_info:
            return

        self.update_time()
        self.send_request("pause")

    def onPlayBackResumed(self):
        if not self.video_info:
            return

        self.update_time()
        self.send_request("resume")
        self.start_interval_timer()

    def onPlayBackStopped(self):
        xbmc.log("MDBList Scrobbler: onPlayBackStopped (video_info present={})".format(bool(self.video_info)), level=xbmc.LOGDEBUG)
        self.stop_interval_timer()
        if not self.video_info:
            return

        self.update_time()
        self.send_request("stop")
        self.prompt_for_rating("stop")
        self.video_info = {}

    def onPlayBackEnded(self):
        xbmc.log("MDBList Scrobbler: onPlayBackEnded (video_info present={})".format(bool(self.video_info)), level=xbmc.LOGDEBUG)
        self.stop_interval_timer()
        if not self.video_info:
            return

        self.update_time()
        self.mark_played_to_end()
        self.send_request("end")
        self.prompt_for_rating("end")
        self.video_info = {}

    def onPlayBackSeek(self, time: int, seekOffset: int):
        self.hold_seek(time / 1000)

    def onPlayBackSeekChapter(self, chapter: int):
        self.hold_seek()

    def hold_seek(self, seek_to=None):
        if not self.video_info:
            return

        self.update_time(seek_to=seek_to)
        if self.seek_timer:
            self.seek_timer.stop()
            self.seek_timer = None
        if not self.interval_timer:
            # Paused: resuming sends the position
            return

        timer = Timer(SEEK_QUIET_SECONDS, lambda: self.onSeekDone(timer))
        self.seek_timer = timer
        timer.start()

    def onSeekDone(self, timer):
        timer.stop()
        if timer is not self.seek_timer or not self.video_info:
            return

        self.seek_timer = None
        self.update_time(from_timer=True)
        self.send_request("seek")

    def onInterval(self, timer=None):
        if timer is not None and timer is not self.interval_timer:
            # A timer that's no longer the current one ends itself
            timer.stop()
            return

        if not self.video_info:
            return

        self.update_time(from_timer=True)
        self.send_request("interval")
