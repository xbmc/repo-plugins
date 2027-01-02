"""Background service: the licence proxy, the heartbeat, and position reports.

Three jobs that have to outlive a plugin invocation. The plugin process exits
as soon as it resolves a URL, but ISA keeps fetching licences for as long as
the stream plays, YouTube expects a heartbeat every 30 seconds while it does,
and the account's watch position only moves if something keeps reporting it.
"""

import json
import threading
import time
from urllib.parse import urlencode

import xbmc
import xbmcgui

from lib import api, auth, kodiutils, license_proxy, stats

try:
    # script.module.skipbuttons, from the same repository: the Next episode
    # button with its countdown and Watch credits, as the Starz add-on uses.
    from skipbuttons import SkipController
except ImportError:
    SkipController = None

HEARTBEAT_DEFAULT_MS = 30000


class Monitor(xbmc.Monitor):
    def __init__(self):
        super(Monitor, self).__init__()
        self.settings_changed = False

    def onSettingsChanged(self):
        self.settings_changed = True


class Heartbeat(object):
    """Polls player/heartbeat for as long as something is playing.

    YouTube's heartbeat carries HEARTBEAT_CHECK_TYPE_YPC, the entitlement
    check, and the player response says how long a client may go quiet:
    ``intervalMilliseconds`` 30000 with ``maxRetries`` 3. Ninety seconds.

    This used to run only for live, on the assumption that on-demand had
    nothing to keep alive. The 2026-08-28 03:10 capture says otherwise -- two
    minutes of *on-demand* playback in the web player carries a heartbeat POST
    every thirty seconds, sequence numbers 0 and 1, each echoing the previous
    response's heartbeatServerData. So it runs for everything now.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.video_id = None
        self.cpn = None
        self.sequence = 0
        self.token = None
        self.server_data = None
        self.next_due = 0
        self.interval = HEARTBEAT_DEFAULT_MS
        self._client = None

    def adopt(self, context):
        """Pick up the playback the plugin just armed.

        The token and the first server data come from the player response's
        heartbeatParams and are not optional: the web player quotes both on its
        very first call. Sending neither is how a session goes unrecognised.
        """
        if not context.get("video_id"):
            return
        # The same title picked again is a new session: a new cpn and a
        # heartbeat token of its own.
        if (context.get("video_id"), context.get("cpn")) == (
                self.video_id, self.cpn):
            return
        self.reset()
        params = context.get("heartbeat") or {}
        self.video_id = context.get("video_id")
        self.cpn = context.get("cpn")
        self.token = params.get("heartbeatToken")
        self.server_data = params.get("heartbeatServerData")
        try:
            self.interval = max(int(params.get("intervalMilliseconds") or
                                    HEARTBEAT_DEFAULT_MS), 5000)
        except (TypeError, ValueError):
            self.interval = HEARTBEAT_DEFAULT_MS
        self.next_due = time.time() + self.interval / 1000.0
        kodiutils.log("heartbeat: following %s every %ds, token %s"
                      % (self.video_id, self.interval / 1000,
                         "yes" if self.token else "MISSING"))

    def tick(self):
        if not self.video_id or time.time() < self.next_due:
            return
        if self._client is None:
            try:
                self._client = api.Api()
            except auth.AuthError:
                self.reset()
                return
        try:
            response = self._client.heartbeat(self.video_id, self.cpn,
                                              self.sequence, self.token,
                                              self.server_data)
        except (auth.AuthError, api.ApiError) as exc:
            kodiutils.log_error("heartbeat failed: %s" % exc)
            license_proxy.report_test(license_proxy.TEST_HEARTBEAT, False,
                                      license_proxy.test_detail(exc))
            self.next_due = time.time() + self.interval / 1000.0
            return

        self.sequence += 1
        self.server_data = response.get("heartbeatServerData") or self.server_data
        status = (response.get("playabilityStatus") or {}).get("status")
        license_proxy.report_test(license_proxy.TEST_HEARTBEAT,
                                  status in (None, "OK"),
                                  status or "no status")
        if status and status != "OK":
            reason = (response.get("playabilityStatus") or {}).get("reason")
            kodiutils.log_error("heartbeat says %s: %s" % (status, reason))
            kodiutils.notify(reason or status, "Stream stopped")

        try:
            delay = int(response.get("pollDelayMs") or self.interval)
        except (TypeError, ValueError):
            delay = self.interval
        self.next_due = time.time() + max(delay, 5000) / 1000.0
        kodiutils.log("heartbeat %d acknowledged (%s), next in %ds"
                      % (self.sequence - 1, status or "no status", delay / 1000))


class Watchtime(object):
    """Reports the playhead to YouTube for as long as something is playing.

    The heartbeat next door keeps the session entitled; this is what makes a
    title show up as watched and resume where it was left. They are separate
    endpoints on separate cadences, so they are separate objects.

    Live is skipped. Its position is a place in a DVR window rather than
    progress through a title, and the web player's own reports for a live
    stream are not what these two urls describe.
    """

    def __init__(self):
        self.reporter = None
        self._video_id = None

    def reset(self, final=True):
        """Send the closing report, then forget this stream."""
        if self.reporter and final:
            try:
                self.reporter.flush(state="paused", final=True)
            except Exception as exc:
                kodiutils.log_error("final position report failed: %s" % exc)
        self.reporter = None
        self._video_id = None

    def adopt(self, context, client):
        key = (context.get("video_id"), context.get("cpn"))
        if not key[0] or key == self._video_id:
            return
        # Any other play closes the last one's reports -- a live channel
        # too, which used to return first and leave the last title's
        # reporter fed by the channel's clock.
        self.reset()
        self._video_id = key
        if context.get("is_live"):
            return
        reporter = stats.Reporter(
            tracking=context.get("tracking") or {},
            video_id=context["video_id"],
            cpn=context.get("cpn"),
            duration=context.get("duration") or 0,
            client=client)
        if not reporter.usable:
            kodiutils.log("position reports: the player response carried no "
                          "videostatsWatchtimeUrl, so nothing to report to")
            return
        self.reporter = reporter
        kodiutils.log("position reports: following %s" % context["video_id"])

    def tick(self, player):
        if not self.reporter:
            return
        try:
            position = player.getTime()
        except Exception:
            return
        # xbmc.Player has no state accessor in the Python API; Player.Paused
        # is the boolean Kodi does expose (GUIInfoManager, PLAYER_PAUSED).
        playing = not xbmc.getCondVisibility("Player.Paused")
        self.reporter.observe(position, playing)
        if self.reporter.due():
            self.reporter.flush(state="playing" if playing else "paused")


# YouTube TV's own countdown before it plays what is next: countDownSecs on
# every autoplay overlay asked for (tools/api_autoplay.py, 2026-12-07).
AUTOPLAY_COUNTDOWN_S = 10
# Where Skip Buttons' Next episode button comes up, in seconds before the
# end. YouTube TV marks no credits (see the protocol notes), so a fixed lead:
# the button's own ten-second countdown then starts the next episode about
# five seconds before this one would have ended, or Watch credits stays.
CREDITS_LEAD_S = 15
PLUGIN_URL = "plugin://plugin.video.youtubetv/"


class EndWatcher(xbmc.Player):
    """Knows when a title played to its end, as opposed to being stopped.

    Kodi says which: onPlayBackEnded for the end of the stream,
    onPlayBackStopped for Stop. Autoplay follows only the first, so Stop
    never leads into the next episode.
    """

    def __init__(self):
        super(EndWatcher, self).__init__()
        self.ended = False
        self.queue = []
        self.skip = (SkipController(
            self, play_next=self._play_next,
            autoplay=lambda: kodiutils.get_setting_bool("autoplay_next", True))
            if SkipController else None)

    def _play_next(self):
        play_queue(self.queue, "Skip Buttons' countdown")

    def onPlayBackEnded(self):
        self.ended = True

    def onPlayBackStopped(self):
        self.ended = False


def is_ours(path, port):
    """Whether Kodi is playing this add-on's stream: the bridge's address on
    the licence proxy, or one of its plugin urls.

    The heartbeat and the position reports used to follow whatever Kodi
    played, reading the last YouTube TV play's context file -- so another
    add-on's video (regular YouTube's, say) was heartbeated as the last
    YouTube TV title, YouTube answered that it was not playing, and Kodi
    said "Stream stopped" over a video that had nothing to do with it; an
    on-demand title could have its position reported from another video's
    clock."""
    path = path or ""
    return (path.startswith(PLUGIN_URL)
            or (bool(port) and path.startswith("http://127.0.0.1:%d/" % port)))


def playing_path(player):
    try:
        return player.getPlayingFile()
    except Exception:  # noqa: BLE001 -- stopped between the check and this
        return ""


def play_sd_again(retry, retried):
    """Play a bought film again at SD after its first play could not
    decrypt (license_proxy._note_sd_only). Once per title per service run:
    a second failure is not answered with a third play."""
    video_id = retry.get("video_id")
    license_proxy.clear_sd_retry()
    if not video_id or video_id in retried:
        return False
    retried.add(video_id)
    query = {"action": "play", "video_id": video_id,
             "label": retry.get("label") or ""}
    if retry.get("selftest"):
        query["selftest"] = "1"
    url = PLUGIN_URL + "?" + urlencode(query)
    kodiutils.log("playing %s again at %dp: its first play asked for more "
                  "than its licence covers" % (video_id,
                                               license_proxy.SD_HEIGHT))
    item = xbmcgui.ListItem(retry.get("label") or "", path=url)
    item.getVideoInfoTag().setMediaType("video")
    item.setProperty("IsPlayable", "true")
    xbmc.Player().play(url, item)
    return True


def upnext_installed():
    return bool(xbmc.getCondVisibility("System.HasAddon(service.upnext)"))


def signal_upnext(context):
    """Hand Up Next the next episode, as plugin.video.starz does.

    Up Next listens for a JSONRPC.NotifyAll from "<addon id>.SIGNAL" with
    the message "upnext_data" and one base64 JSON document; it then shows
    its own pop-up near the end and plays play_url itself."""
    data = context.get("upnext")
    if not data:
        return False
    import base64
    payload = base64.b64encode(json.dumps(data).encode("utf-8")).decode("ascii")
    xbmc.executeJSONRPC(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll",
        "params": {"sender": "plugin.video.youtubetv.SIGNAL",
                   "message": "upnext_data", "data": [payload]}}))
    kodiutils.log("autoplay: handed the next episode to Up Next")
    return True


def play_queue(queue, why):
    """Play the first of ``queue``, handing it the rest."""
    if not queue:
        return False
    path = PLUGIN_URL + "?" + urlencode({"action": "play", "video_id": queue[0],
                                         "label": "",
                                         "queue": ",".join(queue[1:])})
    kodiutils.log("autoplay: %s -- playing the next episode %s (%d more "
                  "queued)" % (why, queue[0], len(queue) - 1))
    item = xbmcgui.ListItem(path=path)
    item.setProperty("IsPlayable", "true")
    xbmc.Player().play(path, item)
    return True


def arm_skip_buttons(watcher, context):
    """Set Skip Buttons up for this episode; True if it now handles the end.

    Its Next episode button comes up CREDITS_LEAD_S before the end. With Up
    Next installed and given the episode, the button is left to Up Next's
    pop-up (credits=False), as plugin.video.starz does."""
    watcher.queue = [v for v in (context.get("queue") or []) if v]
    if watcher.skip is None:
        return False
    duration = float(context.get("duration") or 0)
    if not watcher.queue or context.get("is_live") or duration <= 60:
        watcher.skip.reset()
        return False
    upnext = bool(context.get("upnext")) and upnext_installed()
    watcher.skip.reset({"credits": duration - CREDITS_LEAD_S}, has_next=True,
                       credits=not upnext)
    kodiutils.log("autoplay: Skip Buttons' Next episode at %ds%s"
                  % (duration - CREDITS_LEAD_S,
                     " (left to Up Next)" if upnext else ""))
    return True


def autoplay(context, monitor):
    """After an episode ends: count down, then play the next one.

    ``context`` is the one the plugin wrote for the episode that ended; its
    ``queue`` is the episodes after it in its season listing (see
    default._episode_queues). Nothing happens for live, for a film, for a
    title listed without episode numbers, or with the setting off. Cancel
    on the countdown stops it."""
    queue = [v for v in (context.get("queue") or []) if v]
    if (not queue or context.get("is_live")
            or not kodiutils.get_setting_bool("autoplay_next", True)):
        return False
    if context.get("upnext") and upnext_installed():
        # Up Next has it: it was signalled when the episode started.
        return False
    dialog = xbmcgui.DialogProgress()
    dialog.create("YouTube TV", "Next episode in %d seconds"
                  % AUTOPLAY_COUNTDOWN_S)
    steps = AUTOPLAY_COUNTDOWN_S * 4
    for step in range(steps):
        if dialog.iscanceled() or monitor.abortRequested():
            dialog.close()
            kodiutils.log("autoplay: cancelled")
            return False
        left = AUTOPLAY_COUNTDOWN_S - step // 4
        dialog.update(int(100 * step / steps),
                      "Next episode in %d second%s"
                      % (left, "" if left == 1 else "s"))
        if monitor.waitForAbort(0.25):
            dialog.close()
            return False
    dialog.close()
    return play_queue(queue, "%s ended" % context.get("video_id"))


def _remember_categories():
    """Keep the Browse tab's categories fresh for the front page."""
    if not api.categories_are_stale():
        return
    try:
        kept = api.remember_categories(api.Api().networks())
    except Exception as exc:
        kodiutils.log("could not read the categories: %s" % exc)
        return
    kodiutils.log("remembered %d category/ies for the front page: %s"
                  % (len(kept), ", ".join(c["title"] for c in kept) or "none"))


def main():
    kodiutils.log("service starting")
    proxy = license_proxy.LicenseProxy()
    if not proxy.start():
        kodiutils.log_error("licence proxy did not start -- playback of "
                            "protected streams will fail")

    # Have a minted token waiting before anything asks for one. Running
    # BotGuard's VM in Python costs a few seconds, and the first play
    # should not be the thing that pays for it -- without this it cold
    # starts, which works but is good for thirty minutes rather than
    # twelve hours.
    try:
        from lib import potoken
        potoken.prime(api.visitor_data())
    except Exception as exc:
        kodiutils.log("could not start the proof-of-origin mint: %s" % exc)

    # The addon's front page lists YouTube TV's categories, and it reads
    # them from disk rather than asking: a menu that waits on the network
    # hangs for the request timeout when there is none. Something has to
    # put them there, and here is the place -- off the menu's path
    # entirely, once a week, on a thread of its own.
    threading.Thread(target=_remember_categories, daemon=True).start()

    monitor = Monitor()
    heartbeat = Heartbeat()
    watchtime = Watchtime()
    reporter_client = None
    watcher = EndWatcher()
    # The context of the title this addon is playing, while it plays: what
    # autoplay looks at once it ends. The context file outlives its play, so
    # a play counts as ours only if its context was written just before the
    # video started -- otherwise a film from another addon, ending, would
    # be followed by the last YouTube TV episode's queue.
    ours = None
    was_playing = False
    # Whether Skip Buttons has the end of the current episode in hand: the
    # countdown box at the very end is only the fallback without it.
    skip_armed = False
    # Titles already played again at SD (play_sd_again).
    sd_retried = set()
    # The context of the play the heartbeat and the position reports
    # follow: this add-on's own, never another add-on's (is_ours), and the
    # file Kodi was playing when it was adopted.
    followed = None
    followed_path = None

    while not monitor.abortRequested():
        if monitor.settings_changed:
            monitor.settings_changed = False
            if license_proxy._port() != proxy.requested:
                kodiutils.log("proxy port changed, restarting it")
                proxy.stop()
                proxy = license_proxy.LicenseProxy()
                proxy.start()

        player = xbmc.Player()
        retry = license_proxy.sd_retry()
        if retry and not player.isPlaying():
            # The first play could not decrypt and has stopped.
            play_sd_again(retry, sd_retried)
        elif retry and time.time() - retry["t"] > 20:
            # Still playing well after the licence: it decrypted after all.
            kodiutils.log("%s plays at its first try; not playing it again"
                          % retry.get("video_id"))
            license_proxy.clear_sd_retry()
        if player.isPlayingVideo():
            context = kodiutils.read_json(
                license_proxy.CONTEXT_FILE, default={}) or {}
            path = playing_path(player)
            if not was_playing or path != followed_path:
                # A new play: the first since a stop, or another file Kodi
                # went straight on to -- the next episode from Skip Buttons
                # or Up Next, a channel picked over a channel. Whatever was
                # followed for the last one is closed first. A context file
                # written for a play that never started (route_play wrote
                # it, then could not build the stream) is not adopted:
                # what Kodi plays has not changed.
                if was_playing:
                    kodiutils.log("went straight on to another file")
                    if heartbeat.video_id:
                        heartbeat.reset()
                    if watchtime.reporter:
                        watchtime.reset()
                    if skip_armed and watcher.skip is not None:
                        watcher.skip.reset()
                followed_path = path
                fresh = time.time() - float(context.get("created") or 0) < 120
                mine = is_ours(path, proxy.port)
                if not mine:
                    kodiutils.log("playing something that is not this "
                                  "add-on's: nothing is followed for it")
                ours = (context if mine and fresh and context.get("video_id")
                        else None)
                followed = ours
                # Settings > Test connection's play: nothing is reported or
                # followed for it, only the heartbeat that keeps it playing.
                if ours and ours.get("selftest"):
                    kodiutils.log("a test play: nothing will be reported")
                    ours = None
                was_playing = True
                if (ours and ours.get("queue") and upnext_installed()
                        and kodiutils.get_setting_bool("autoplay_next", True)):
                    signal_upnext(ours)
                skip_armed = bool(ours) and arm_skip_buttons(watcher, ours)
            if skip_armed and watcher.skip is not None:
                try:
                    watcher.skip.tick(player.getTime(), time.time())
                except Exception as exc:  # noqa: BLE001
                    kodiutils.log("skip buttons: %s" % exc)
            if followed:
                heartbeat.adopt(followed)
                heartbeat.tick()
            if (followed and kodiutils.get_setting_bool("report_progress", True)
                    and not followed.get("selftest")):
                if reporter_client is None:
                    try:
                        reporter_client = api.Api()
                    except auth.AuthError:
                        reporter_client = None
                if reporter_client is not None:
                    watchtime.adopt(followed, reporter_client)
                    watchtime.tick(player)
        else:
            if heartbeat.video_id:
                kodiutils.log("heartbeat: playback ended")
                heartbeat.reset()
            if watchtime.reporter:
                # The closing report is what turns "watching" into "watched",
                # so it goes out on the way past rather than being dropped.
                kodiutils.log("position reports: playback ended")
                watchtime.reset()
            if watcher.ended:
                watcher.ended = False
                if ours and not skip_armed:
                    autoplay(ours, monitor)
            if skip_armed and watcher.skip is not None:
                watcher.skip.reset()          # closes any button left up
            ours = None
            followed = None
            followed_path = None
            was_playing = False
            skip_armed = False

        # Skip Buttons wants about a tick a second while it counts down.
        if monitor.waitForAbort(1 if skip_armed else 2):
            break

    kodiutils.log("service stopping")
    # Kodi closing mid-title is still the end of a watch: report the position
    # on the way out rather than losing the last stretch of it.
    watchtime.reset()
    proxy.stop()


if __name__ == "__main__":
    main()
