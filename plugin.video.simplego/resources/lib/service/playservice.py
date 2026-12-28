"""Playback starts inside the background service, for fast channel switches.

A plugin call is a fresh interpreter, and loading the add-on and opening a session
takes seconds on a TV stick (about half of a switch). The already-loaded service opens
the session and proxy; the plugin (quickplay, standard library only) asks it over
localhost. The service then keeps the sessions alive and closes them when playback moves on.
"""

import secrets
import threading
import time

import xbmc

from resources.lib import clientfactory
from resources.lib import kodiutil
from resources.lib import resolveditem
from resources.lib.data import guidedata
from resources.lib.net import localserver
from resources.lib.service import pluginrequests
from resources.lib.service import quickplay
from resources.lib.service import wakeresume
from resources.lib.stream import playitem
from resources.lib.stream import streamsession
from resources.lib.util import kodienv
from resources.lib.util import laps

# Home window property with "port token"; only Kodi's own processes can read it.
PROPERTY = quickplay.PROPERTY
# The live channel list (see views.channels), redrawn when the channel it marks stops playing.
CHANNEL_LIST = "plugin://%s/?action=channels" % kodiutil.ADDON_ID
LIST_ON_SCREEN = "Window.IsVisible(videos) + String.StartsWith(Container.FolderPath,%s)" % CHANNEL_LIST
# A started session that never reaches playback (an error in Kodi) is closed after this.
START_TIMEOUT = 90
# The least time between two restarts at key changes (see _restart).
RESTART_GAP = 15


class _Player(xbmc.Player):
    def __init__(self, service):
        super().__init__()
        self._service = service

    def onAVStarted(self):
        self._service.on_started()

    def onPlayBackStopped(self):
        self._service.on_stopped()

    def onPlayBackEnded(self):
        self._service.on_stopped()

    def onPlayBackError(self):
        self._service.on_stopped()


class PlayService:
    """Open streams for the plugin over localhost, and keep their sessions until playback moves on.

    :param shared_client: shared_client() returns the client the service's streams and lists share
        (see clientfactory.shared_client)
    """

    def __init__(self, shared_client=clientfactory.shared_client):
        self._shared_client = shared_client
        self._lock = threading.Lock()
        # One stream opens at a time: zapping fast must not renew the login twice at once.
        self._play_lock = threading.Lock()
        self._sessions = []  # streamsession.Session, newest last
        self._sleeping = None  # the last stopped stream's proxy (see _sleep)
        self._played = ""  # what Kodi started last (see on_started, _sleep)
        self._stopping = False
        self._monitor = xbmc.Monitor()  # Kodi asking the add-on to stop (see _play_live)
        self._last_restart = 0
        self._token = secrets.token_hex(16)
        self._server = self._player = None  # see start
        self._wake = wakeresume.WakeResume(self._play_live, lambda: self._player.isPlaying())
        lists = pluginrequests.Lists(shared_client)
        self._router = pluginrequests.Router(
            self._token,
            {
                "/play": lambda query: self.play(query.get("id", ""), query.get("media", ""), query.get("programme")),
                "/vod": self.play_title,
                "/list": lambda query: lists.list_view(query.get("scope") or None),
                "/menu": lambda query: lists.menu_counts(),
            },
        )
        # Whether the video was on the full screen, as last seen while it played (see tick, _unmark_playing).
        self._full_screen = True

    def start(self):
        """Serve the plugin and follow Kodi's player; tell the plugin where (a Home window property); return the service."""
        self._server = localserver.start(self.respond)
        self._player = _Player(self)
        # The address first, then the mark goes: a play waiting meanwhile reads them the other way round
        # (see quickplay.wait_for_service).
        kodiutil.home().setProperty(PROPERTY, "%d %s" % (localserver.port(self._server), self._token))
        kodiutil.home().clearProperty(kodienv.SERVICE_STARTING)
        return self

    def respond(self, request):
        """Answer the plugin's request (see quickplay.ask): /play, /list or /menu, with the token; JSON."""
        return self._router.respond(request)

    def play(self, channel_id, media_id, programme=None):
        """Open a stream and return its ListItem spec.

        :param programme: a programme from its beginning (the plugin URL's, see guidedata.from_param)
        :return: the ListItem spec (see playitem.spec), or {"error": kind, "message": ...}
        """
        try:
            session = self._open(channel_id, media_id, programme)
        except Exception as e:  # noqa: BLE001 - the HTTP answer says what failed, whatever it was
            _log_unexpected(e)
            answer = pluginrequests.error_answer(e)
            if answer["error"] == "expired":  # what is left: onto the favourites, or off Continue watching
                from resources.lib.data import watchoffer

                answer["offer"] = watchoffer.offer_for_play(self._shared_client(), channel_id, programme)
            return answer
        return playitem.spec(session.stream, session.proxy.manifest, session.proxy.url, kodiutil.kodi_major())

    def play_title(self, params):
        """Open the on-demand title a play address names (see streamsession.open_title) and return its ListItem spec.

        Played here like a channel: when Kodi plays a stopped item again by its old address, the sleeping proxy
        opens the title again (see _sleep).

        :return: as play's
        """
        try:
            session = self._open_title(params)
        except Exception as e:  # noqa: BLE001 - as play's
            _log_unexpected(e)
            return pluginrequests.error_answer(e)
        return playitem.spec(session.stream, session.proxy.manifest, session.proxy.url, kodiutil.kodi_major())

    def _open(self, channel_id, media_id, programme):
        """Open a channel's stream and keep its session as the newest; return the streamsession.Session (see play)."""
        channel = {"id": channel_id, "media_id": media_id}
        return self._keep(
            lambda client, steps: streamsession.start_stream(client, channel, guidedata.from_param(programme), steps),
            reopen=lambda: self._reopen(channel_id, media_id, programme),
            renew=lambda why: self._renew_live(channel, why),
        )

    def _open_title(self, params, reopened_at=None):
        """Open an on-demand title and keep its session as the newest (see play_title, _open)."""
        opened = []  # (stream, proxy), once open

        def start(client, steps):
            opened.append(streamsession.open_title(client, params, steps, reopened_at))
            return opened[0]

        def reopen():
            # At this stream's start: Kodi's item keeps it and seeks from there (see streamsession.open_title).
            return self._reopen_title(params, opened[0][0]["programme"]["start"])

        return self._keep(start, reopen=reopen)

    def _keep(self, start, reopen, renew=None):
        """Open a stream with start(client, steps), returning (stream, proxy); keep its session as the newest and return it.

        :param reopen: see streamsession.Session
        :param renew: see streamsession.Session; None for a stream that is not live
        """
        started = time.time()
        steps = laps.Laps()
        with self._play_lock:
            steps("waiting")  # for a channel switch still opening
            client = self._shared_client()
            if not client.is_logged_in():
                # A login the plugin just made is in the file only, and its play comes here at once
                # (see views.play.PlayViews._play), before the service's round notices it.
                clientfactory.forget_shared_client()
                client = self._shared_client()
            stream, proxy = start(client, steps)
        # Read the stream's keys while Kodi is still setting up the player.
        proxy.prefetch()
        session = streamsession.Session(client, stream, proxy, restart=self._restart, reopen=reopen, renew=renew)
        with self._lock:
            for playing in self._sessions:
                playing.hold()
            self._sessions.append(session)
        steps("session")
        kodiutil.log("play (service): stream session ready in %.2fs (%s)" % (time.time() - started, steps), xbmc.LOGDEBUG)
        return session

    # ------------------------------------------------------------ lifecycle

    def _restart(self, session, part, seconds):
        """Play a programme watched back on through another key's part's proxy, from `seconds`.

        A live channel (seconds None) plays again from its edge, through a proxy declaring its new key.

        Hands Kodi the ready item: a plugin URL would show a busy dialog while the stopping
        player may still show one, and two at once make Kodi exit ("two concurrent busydialogs").
        """
        if time.time() - self._last_restart < RESTART_GAP:
            return
        self._last_restart = time.time()

        def play():
            proxy = session.switch_to(part)
            item = playitem.spec(session.stream, proxy.manifest, proxy.url, kodiutil.kodi_major())
            li = resolveditem.list_item(self._with_programme_on_air(item, session.stream["channel"]))
            if seconds is not None:  # None: live, from its edge
                li.setProperty("StartOffset", "%.1f" % seconds)
            self._player.play(item["path"], li)

        threading.Thread(target=play, daemon=True).start()

    def on_started(self):
        """Handle a playback start: it is our newest stream if that one has not started yet."""
        playing = self._playing_file()
        unmark = False
        with self._lock:
            self._played = playing
            switching = next((s for s in self._sessions if s.switch_began), None)
            if switching:
                # Our own restart at a key change: the same session plays on.
                switching.switched()
                return
            # Played through the sleeping proxy (reopened, see _sleep): it stays, others go.
            if self._sleeping is not None and not self._sleeping.serves(playing):
                self._sleeping.stop()
                self._sleeping = None
            newest = self._sessions[-1] if self._sessions else None
            if newest and not newest.started:
                newest.start()
                old, self._sessions = self._sessions[:-1], [newest]
                live = newest.stream["programme"] is None
                self._wake.playing(newest.stream["channel"] if live else None)
            else:
                # Something else is playing now (another add-on, a file).
                old, self._sessions = self._sessions, []
                self._wake.playing(None)
                unmark = True
        if unmark:
            _unmark_playing(self._full_screen)
        self._close(old)

    def on_stopped(self):
        """Handle a playback stop: close the sessions that were playing; the last one's proxy sleeps (see _sleep)."""
        # Streams not started yet belong to a playback on its way (a switch stops the old one first);
        # a session switching to another key's part plays on.
        unmark = False
        with self._lock:
            if self._stopping:
                return  # stop() closes them all
            old = [s for s in self._sessions if s.started and not s.switch_began]
            self._sessions = [s for s in self._sessions if s not in old]
            if old:
                self._wake.stopped(xbmc.getGlobalIdleTime(), next_on_its_way=bool(self._sessions))
            # Nothing on its way (a switch has its next stream here already): no channel plays.
            unmark = bool(old) and not self._sessions
        if unmark:
            _unmark_playing(self._full_screen)
        if old:
            # Kodi may play the same item again by its address (see _sleep).
            self._sleep(old[-1])
        self._close(old[:-1])

    def busy(self):
        """Return whether a stream of ours is open (for the service's round times, see background.RoundTimes)."""
        return bool(self._sessions)

    def tick(self):
        """Keep the playing sessions; give up on ones that never started. Called every second."""
        now = time.time()
        with self._lock:
            expired = [
                s
                for s in self._sessions
                if (not s.started and now - s.created > START_TIMEOUT)
                or (s.switch_began and now - s.switch_began > START_TIMEOUT)
            ]
            self._sessions = [s for s in self._sessions if s not in expired]
            playing = [s for s in self._sessions if s.started]
            # A stream on its way (a channel switch): what the player says is not the playing ones' any more.
            incoming = any(not s.started for s in self._sessions)
        for s in playing:
            s.tick(self._player, now, own=not incoming)
        if playing:
            # Looked at while it plays: at the stop Kodi is already leaving the full screen, before our stop
            # handler runs. The player asked after the screen: still playing then, the screen was read before the stop.
            # A radio station plays no video: its screen counts too (see _unmark_playing).
            full_screen = xbmc.getCondVisibility("VideoPlayer.IsFullscreen")
            if xbmc.getCondVisibility("Player.HasMedia"):
                self._full_screen = full_screen
        self._close(expired)

    def on_power(self, method):
        """Handle System.OnSleep / System.OnWake (the TV off and on): see wakeresume."""
        self._wake.on_power(method)

    def _renew_live(self, channel, why):
        """Open a live channel again for its stream's window end (see windowrenewal), off the service's loop."""
        threading.Thread(target=self._play_live, args=(channel, why), daemon=True).start()

    def _play_live(self, channel, why):
        """Open a live channel's stream and play it; `why` says when, for the log.

        Not once the service stops or Kodi asks it to: a stream opened then is never closed, and its
        key reading threads hold Python's exit until Kodi interrupts it (seen 2026-12-02: a return's
        replay at Kodi's exit, see wakeresume).
        """
        if self._stopping or self._monitor.abortRequested():
            kodiutil.log("live channel %s not played again %s: Kodi is stopping" % (channel["id"], why), xbmc.LOGDEBUG)
            return
        item = self.play(channel["id"], channel["media_id"])
        if "path" not in item:
            kodiutil.log("playing the live channel again (%s) failed: %s" % (why, item.get("message")), xbmc.LOGWARNING)
            return
        kodiutil.log("live channel %s plays again %s" % (channel["id"], why))
        # The service hands Kodi the ready item, as at a key change (see _restart).
        self._player.play(item["path"], resolveditem.list_item(self._with_programme_on_air(item, channel)))

    def _with_programme_on_air(self, item, channel):
        """Return a live item the service plays itself with the programme on air, as a channel row gives it a click.

        A programme watched back has its own details already.
        """
        if not item.get("live", True) or item.get("details"):
            return item
        return dict(item, details=streamsession.live_details(self._shared_client(), channel))

    def _sleep(self, session):
        """Close a stream whose item Kodi may still play again: its proxy stays, to reopen it then.

        Back from the background (another HDMI input) Kodi replays the item by its old address,
        however much later; with that address closed it failed and Kodi crashed. A stream Kodi played
        through the sleeping proxy (reopened) is closed whole: that proxy's address is the one Kodi
        plays again, every time it comes back.
        """
        with self._lock:
            sleeping = self._sleeping
            reopened = sleeping is not None and sleeping.serves(self._played)
            if not reopened:
                self._sleeping = session.proxy
        if reopened:
            sleeping.relay_anew()
            self._close([session])
            return
        if sleeping is not None:
            sleeping.stop()
        threading.Thread(target=session.sleep, daemon=True).start()

    def _reopen(self, channel_id, media_id, programme):
        """Open the stream again for a sleeping proxy; return its proxy's base address, or None.

        No "where to start" question: Kodi resumes at its own point, and a question held
        its request up until it gave up.
        """
        if programme:
            programme = guidedata.resumed(programme)
        try:
            return self._open(channel_id, media_id, programme).proxy.base
        except Exception as e:  # noqa: BLE001 - the sleeping proxy answers that the stream is gone
            _log_unexpected(e)
            return None

    def _reopen_title(self, params, start):
        """Open an on-demand title again for a sleeping proxy, as _reopen does a channel; return its proxy's base, or None."""
        try:
            return self._open_title(params, reopened_at=start).proxy.base
        except Exception as e:  # noqa: BLE001 - as _reopen's
            _log_unexpected(e)
            return None

    def _playing_file(self):
        """Return what Kodi plays (a resolved item's own URL); "" if nothing."""
        try:
            return self._player.getPlayingFile() if self._player.isPlaying() else ""
        except RuntimeError:
            return ""

    def _close(self, sessions):
        if sessions:
            # Off the caller's thread: the player callbacks must return quickly.
            threading.Thread(target=_close_all, args=(sessions,), daemon=True).start()

    def stop(self):
        """Close what is left at Kodi's exit or the add-on's update, waiting a little for it.

        A stream still playing is stopped too, or Kodi keeps asking its closed proxy, the picture frozen.
        """
        kodiutil.home().clearProperty(PROPERTY)
        localserver.stop(self._server)
        with self._lock:
            self._stopping = True
            proxies = [s.proxy for s in self._sessions] + [p for p in (self._sleeping,) if p is not None]
        playing = self._playing_file()
        if any(p.serves(playing) for p in proxies):
            # Posted, not Player().stop(): on an update Kodi stops this service from its main
            # thread and waits, and Player().stop() waits for the main thread: a deadlock.
            xbmc.executebuiltin("PlayerControl(Stop)")
        with self._lock:
            old, self._sessions = self._sessions, []
            if self._sleeping is not None:
                self._sleeping.stop()
                self._sleeping = None
        closing = threading.Thread(target=_close_all, args=(old,), daemon=True)
        closing.start()
        closing.join(3)


def _unmark_playing(full_screen):
    """Drop the mark when no channel of ours plays now, and redraw a channel list on screen that shows it.

    :param full_screen: whether the video was on the full screen: back from it, Kodi loads the list again
        itself, and a refresh then ran a second listing alongside its own (seen 2026-11-02: each channel
        twice, then the subscribed ones missing; with the TV going off, Kodi crashed). Only a list shown
        beside a playing video is redrawn here.
    """
    home = kodiutil.home()
    if not home.getProperty(quickplay.PLAYING):
        return
    home.clearProperty(quickplay.PLAYING)
    # The list draws the mark when it is made: one left open shows it until made again.
    if not full_screen and xbmc.getCondVisibility(LIST_ON_SCREEN):
        xbmc.executebuiltin("Container.Refresh")


def _close_all(sessions):
    for s in sessions:
        s.close()


def _log_unexpected(e):
    """Log a failure to open a stream unless it is the provider's (an answer the user is told of)."""
    if getattr(e, "kind", None) is None:
        kodiutil.log("play failed: %s" % e, xbmc.LOGERROR)
