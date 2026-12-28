"""Starting a stream and keeping its session with the provider: used by the service and by the plugin."""

import contextlib
import functools
import threading
import time

import xbmc
import xbmcgui

from resources.lib import kodiutil
from resources.lib import parental
from resources.lib import provider
from resources.lib.data import guidedata
from resources.lib.data import infopages
from resources.lib.data import onair
from resources.lib.net import transport
from resources.lib.stream import keyfollower
from resources.lib.stream import licproxy
from resources.lib.stream import manifest
from resources.lib.stream import windowrenewal
from resources.lib.util import isotime

# Seconds between position saves while watching back (the web player saves every 2 s).
BOOKMARK_EVERY = 30
# How long closing waits for the last round's beacon (see Session._send).
CLOSE_WAIT = 5
# How near the start or end (seconds) a saved position counts as none.
BOOKMARK_MARGIN = 60

# A licence refusal that repeats on every channel in this Kodi run: later channels fail fast without
# opening a session.
NOT_TRUSTED = "3099"
# Home window property: a NOT_TRUSTED refusal seen in this Kodi run (see licence_refused).
LICENCE_REFUSED = "%s.licence_refused" % kodiutil.ADDON_ID

# Programmes whose key changes are kept for a later stream of them (see _key_changes): the ones found last.
KEPT_KEY_CHANGES = 16
# (channel, start) -> key change segment indexes found by the proxy, reused when the next part starts.
_key_changes = {}


def start_stream(client, channel, programme=None, laps=None, ask_resume=None):
    """Open a stream session and the local proxy ISA talks to (see licproxy).

    :param programme: see provider.playback.Playback.play_live
    :param laps: laps(step) after each step (see resources.lib.util.laps), for the log
    :param ask_resume: asks where to start, see resume_offset
    :return: (stream, proxy): the session's details and its licproxy.LicenceProxy
    """
    laps = laps or (lambda step: None)
    _refuse_untrusted()
    unlocked = parental.gate(client, channel, programme)
    laps("parental")
    ahead = _positions_ahead(client, programme)
    stream = _open(client, channel, programme, laps)
    laps("guide")
    start_at = _start_position(client, stream, ahead, ask_resume)
    laps("position")
    proxy = make_proxy(client, stream, start_at=start_at, unlocked=unlocked)
    laps("proxy")
    return stream, proxy


def scheduled_title(client, station, when=None):
    """Return a synthetic channel's programme (see provider.channels._synthetic), to play with start_vod.

    :param when: its start ("...Z"); None: the one on now
    :raises provider.ApiError: the guide has none then
    """
    entry = onair.on_air(client, station, when or time.time())[0]
    if not entry or not entry.get("program_id"):
        raise provider.ApiError("%s has no programme at %s" % (station, when or "this time"))
    return entry


def open_title(client, params, laps=None, reopened_at=None):
    """Open the on-demand title a play address names (see views.store.title_url, tv.iptvfiles), or its trailer.

    :param params: the address's parameters, one of:
        "program", "title": a title alone (a store row's, Continue watching's); "then" says where it starts
        (see guidedata.resume_flags), "trailer" plays its trailer instead;
        "station", "start": a synthetic channel's programme; without "start" the one on now
    :param reopened_at: the start of Kodi's item (see stream["programme"]): the title is opened again for Kodi
        playing on (see playservice.PlayService._sleep), resumed without asking
    :return: see start_stream
    """
    station = params.get("station")
    if station:
        entry = scheduled_title(client, station, reopened_at or params.get("start"))
    else:
        entry = {"program_id": params["program"], "description": params.get("title", "")}
        entry["then"] = guidedata.resume_flags(params.get("then"))
    if reopened_at:
        entry = dict(entry, start_time=reopened_at, then={"resume": True})
    if params.get("trailer"):
        entry["description"] = "%s – %s" % (entry["description"], kodiutil.kodi_string(20410))
        return start_trailer(client, entry, laps)
    return start_vod(client, entry, station, laps)


def start_vod(client, entry, station=None, laps=None, ask_resume=None):
    """Open an on-demand title's stream session and proxy: a synthetic channel's programme, a store or Continue watching title.

    :param entry: the title's guide entry (see scheduled_title), or for a title alone its program_id, description
        (its title) and where to start, "then" (as a play's tail sets it, see guidedata.resume_flags)
    :param station: the synthetic channel's station it is on, if any
    :return: see start_stream
    :raises provider.errors.CatchupExpiredError: it cannot be watched now
    """
    _refuse_untrusted()
    watch = client.watch_action(entry["program_id"])
    if not watch:
        raise provider.errors.CatchupExpiredError("%s cannot be watched now" % entry["program_id"])
    stream, proxy = _start_title(client, entry, watch, station, laps, ask_resume, kept_position=client.authed)
    infopages.keep_plot(watch["program_id"], stream["details"]["plot"], kodiutil.PROFILE)
    return stream, proxy


def start_trailer(client, entry, laps=None):
    """Open the stream session and proxy of an on-demand title's trailer: from its start, its position neither asked nor kept.

    :param entry: the title's program_id and description (its title, see start_vod)
    :raises provider.errors.UnplayableError: it has no trailer (any more)
    """
    _refuse_untrusted()
    trailer = client.trailer_action(entry["program_id"])
    if not trailer:
        raise provider.errors.UnplayableError("%s has no trailer" % entry["program_id"])
    return _start_title(client, entry, trailer, None, laps, None, kept_position=False)


def _start_title(client, entry, watch, station, laps, ask_resume, kept_position):
    """Open an on-demand title's video (its watch action or its trailer, see start_vod) and its proxy.

    :param kept_position: whether its position is resumed from and kept (a trailer's is not)
    """
    laps = laps or (lambda step: None)
    runtime = float(watch.get("runtime_seconds") or 0)
    # As a programme played from its beginning that lasts the title's runtime (see playitem).
    start = entry.get("start_time") or isotime.iso(time.time())
    programme = dict(entry.get("then") or {}, start=start, end=isotime.stamp(start) + runtime)
    shown = (client.channel_of(station) or {}) if station else {}
    channel = {"id": station or entry["program_id"], "media_id": watch["video"]["id"], "name": shown.get("name")}
    unlocked = parental.gate(client, channel, dict(programme, age=_title_age(client, entry)))
    laps("parental")
    stream = client.play_vod(watch, laps)
    stream.update(channel=channel, programme=programme, vod=True, logo=shown.get("logo"))
    stream["details"] = guidedata.details(entry)
    stream["bookmark"] = watch if kept_position else None
    start_at = _start_position(client, stream, None, ask_resume)
    laps("position")
    proxy = make_proxy(client, stream, start_at=start_at, unlocked=unlocked)
    laps("proxy")
    return stream, proxy


def _title_age(client, entry):
    """Return the age an on-demand title is rated for (see guidedata.rating_age); None: unrated.

    A guide entry has its rating; a title alone (a store row's, Continue watching's) is looked up on its info
    page, with a parental lock only (about 0.1 s, seen 2026-12-23). A failed lookup counts as unrated, logged.
    """
    if "ratings" not in entry:
        if not parental.lock_on(client):
            return None
        try:
            entry = client.details("program", entry["program_id"])
        except provider.ApiError as e:
            kodiutil.log("rating unavailable, taken as unrated: %s" % e, xbmc.LOGWARNING)
            return None
    return guidedata.rating_age(entry.get("ratings"))


def _refuse_untrusted():
    """Raise LicenceRefusedError where the licence would be refused anyway (see licence_refused)."""
    if kodiutil.untrusted_widevine():
        raise provider.LicenceRefusedError()
    refused = kodiutil.home().getProperty(LICENCE_REFUSED)
    if refused:
        raise provider.LicenceRefusedError(refused)


def _open(client, channel, programme, laps):
    """Open the stream session and return its details, with the guide's and the saved position's (see start_stream)."""
    stream = client.play_live(channel, programme, laps, kodiutil.addon().getSettingBool("full_hd"))
    kodiutil.log("stream manifest: %s" % stream.get("manifest"), xbmc.LOGDEBUG)
    stream["channel"], stream["programme"] = channel, programme
    stream["logo"] = (client.channel_of(channel["id"]) or {}).get("logo")
    entry = _guide_entry(client, channel, programme)
    stream["details"] = guidedata.details(entry) if entry else None
    stream["bookmark"] = bookmark_info(client, channel, programme, entry)
    if stream["bookmark"] and stream["details"]:
        # For the "Continue watching" list, which has no plots of its own.
        infopages.keep_plot(stream["bookmark"]["program_id"], stream["details"]["plot"], kodiutil.PROFILE)
    if programme:
        kept = (stream["bookmark"] or {}).get("id") or "nothing (live, or on air still)"
        kodiutil.log("position kept as: %s" % kept, xbmc.LOGDEBUG)
    return stream


def _start_position(client, stream, ahead, ask_resume):
    """Set the stream's start_offset (where Kodi starts it, see playitem) and return where playback starts (seconds).

    :param ahead: the thread fetching the saved positions (see _positions_ahead), or None
    :param ask_resume: see resume_offset
    :raises provider.CancelledError: the question where to resume was cancelled; the session is closed
    """
    programme = stream["programme"] or {}
    resume = programme.get("resume")
    if ahead:
        ahead.join()
    try:
        if programme.get("continue"):  # picked to play on: there, without asking
            stream["start_offset"] = saved_position(client, stream["bookmark"])
        else:
            stream["start_offset"] = resume_offset(client, stream["bookmark"], resume, ask_resume)
    except provider.CancelledError:
        # Nothing plays: the stream session just opened must not count against the stream limit.
        with contextlib.suppress(provider.ApiError):
            client.beacon(stream["session"], complete=True)
        raise
    # Where it starts: there, or where Kodi resumes it (it seeks itself, see resume_offset).
    return stream["start_offset"] or (saved_position(client, stream["bookmark"]) if resume else 0)


def _is_watch_back(client, programme):
    """Return whether a programme is watched back (it has ended) by a logged-in account: one with saved positions."""
    return bool(programme) and programme["end"] <= time.time() and client.authed


def _positions_ahead(client, programme):
    """Fetch the saved positions in parallel with opening the stream session (they took 0.6 s on a TV stick).

    :return: the thread to join before saved_position; None for live, a restart, or "from the start"
    """
    if not _is_watch_back(client, programme) or programme.get("resume") is False:
        return None

    def fetch():
        with contextlib.suppress(provider.ApiError):  # saved_position asks again, and says so
            client.bookmarks()

    thread = threading.Thread(target=fetch, daemon=True)
    thread.start()
    return thread


def _guide_entry(client, channel, programme):
    """Return the guide's entry of a programme watched back or restarted; None for live or if the guide does not know it."""
    if programme is None:
        return None
    return onair.on_air(client, client.station_of(channel["id"]), programme["start"])[0]


def live_details(client, channel):
    """Return the details (see guidedata.details) of the programme on air on a live channel.

    The channel's name alone if the guide does not know it; None if neither can be read.

    For a live channel the service plays itself (on waking up, at a key change): with no row behind
    it, Kodi shows the address's last part ("manifest") as its title.
    """
    try:
        entry = onair.on_air(client, client.station_of(channel["id"]), time.time())[0]
        return guidedata.details(entry or {"description": (client.channel_of(channel["id"]) or {}).get("name") or ""})
    except Exception as e:  # noqa: BLE001 - a title must not stop the channel from playing
        kodiutil.log("the programme on air is not known: %s" % e, xbmc.LOGWARNING)
        return None


def programme_start(client, channel, when):
    """Return the start (a timestamp) of the programme on a channel at `when`; None if the guide does not know."""
    programme = onair.on_air(client, client.station_of(channel["id"]), when)[0]
    return isotime.stamp(programme["start_time"]) if programme else None


def make_proxy(client, stream, start_at=None, part=None, unlocked=None):
    """Make the local proxy ISA talks to for a stream's manifest and licence.

    :param part: which key's part of a programme watched back it declares
        (see manifest.ManifestRewriter._key_changes); else the one it starts in
    """
    channel, programme = stream["channel"], stream["programme"]
    station = client.station_of(channel["id"])
    http = transport.Session()
    http.verify = client.ca_bundle
    http.headers["User-Agent"] = provider.USER_AGENT

    def debug(msg):
        kodiutil.log(msg, xbmc.LOGDEBUG)

    def locked(p):
        return parental.locked_now(client, channel, p, unlocked)

    rewriter = manifest.ManifestRewriter(
        http,
        lambda: proxy.base,
        kodiutil.log,
        debug=debug,
        audio_langs=audio_languages(),
        from_start=bool(stream.get("from_start")),
        no_timeshift=onair.on_air_check(client, station, lambda p: "ts" in (p.get("content_flags") or [])),
        change_hint=_key_changes.get((channel["id"], (programme or {}).get("start"))),
        part=part,
        start_at=start_at,
        label=channel.get("name"),
    )
    proxy = licproxy.LicenceProxy(
        http,
        stream["license_url"],
        # Asked again for each licence: the access token in them expires after about an hour. A title's
        # headers name no channel (see provider.playback.Playback.play_vod).
        lambda: client.licence_headers(None if stream.get("vod") else channel["id"]),
        kodiutil.log,
        on_refused=licence_refused,
        manifest_url=stream["manifest"],
        fallback_url=stream.get("manifest_fallback"),
        # A live channel only: a programme from its beginning is the one the lock was checked for.
        stop_when=None if programme else onair.on_air_check(client, station, locked),
        debug=debug,
        rewriter=rewriter,
    )
    return proxy.start()


def bookmark_info(client, channel, programme, entry=None):
    """Return what the provider keeps a position of watching back under (as the web player sends it).

    :param entry: the programme's guide entry (see _guide_entry), for its ID
    :return: None for live TV and a restarted programme
    """
    if not _is_watch_back(client, programme):
        return None
    station = client.station_of(channel["id"])
    if not station:
        return None
    end = isotime.iso(programme["end"])
    return {
        "id": guidedata.bookmark_id(station, programme["start"], end),
        "program_id": (entry or {}).get("program_id", ""),
        "media_id": channel["media_id"],
        "start_time": programme["start"],
        "end_time": end,
        "station_id": station,
    }


def resume_offset(client, info, resume=None, ask_resume=None):
    """Return the seconds to start at: where it was left off, if the user picks it; else 0.

    :param resume: Kodi has already asked (True: continue, False: from the start); on
        "continue" Kodi seeks to its resume point itself, so no seek here either way
    :param ask_resume: ask_resume(seconds) returns whether to continue there (see ask_where_to_resume, the default)
    """
    if resume is not None or not info:
        return 0
    seconds = saved_position(client, info)
    if not seconds:
        return 0
    return seconds if (ask_resume or ask_where_to_resume)(seconds) else 0


def ask_where_to_resume(seconds):
    """Ask whether to continue where it was left off, `seconds` in, or to play from the start; return True to continue.

    :raises provider.CancelledError: cancelled ("Back"): neither, so nothing plays
    """
    choice = xbmcgui.Dialog().contextmenu([kodiutil.string(30186) % kodiutil.clock(seconds), kodiutil.string(30187)])
    if choice < 0:
        raise provider.CancelledError("where to resume: cancelled")
    return choice == 0


def saved_position(client, info):
    """Return the seconds where watching back was left off (here or in the provider's apps).

    :return: 0 if none (or too near its start or end to count)
    """
    if not info:
        return 0
    try:
        if info.get("video"):  # an on-demand title's (see start_vod): in the list of every kind
            saved = next((b for b in client.bookmarks(details=True) if b.get("id") == info["video"]["video_id"]), None)
        else:
            saved = next((b for b in client.bookmarks() if b.get("id") == info["id"]), None)
    except provider.ApiError as e:
        kodiutil.log("bookmarks unavailable: %s" % e, xbmc.LOGWARNING)
        return 0
    seconds = float((saved or {}).get("time_seconds") or 0)
    runtime = float((saved or {}).get("runtime_seconds") or 0)
    if seconds < BOOKMARK_MARGIN or (runtime and seconds > runtime - BOOKMARK_MARGIN):
        return 0
    return seconds


def save_bookmark(client, info, seconds, runtime):
    """Save the position of a programme watched back to the account (best effort).

    Not within its first minute: a look from the start keeps where it was left off.
    """
    if not info or not runtime or seconds < BOOKMARK_MARGIN:
        return
    try:
        if info.get("video"):  # an on-demand title's (see start_vod)
            answer, name = client.set_vod_bookmark(info, seconds), info["program_id"]
        else:
            answer, name = client.set_bookmark(info, seconds, runtime), info["id"]
    except provider.ApiError as e:
        kodiutil.log("saving the position failed: %s" % e, xbmc.LOGWARNING)
        return
    kodiutil.log("position saved: %s at %d of %d s, answer %s" % (name, seconds, runtime, str(answer)[:200]), xbmc.LOGDEBUG)


class Session:
    """Keep a stream's session with the provider alive (beacons), save positions, close it at the end.

    Closing matters: the account's stream limit (2413) is small. Proxies and key parts are a
    keyfollower.KeyFollower's job.

    :param restart: restart(session, part, seconds) plays this stream again through part's proxy, from
        `seconds` (None: live, from its edge); without it, key changes are not followed
    :param reopen: reopen() opens the stream again for its sleeping proxy and returns that proxy's base (see sleep)
    :param renew: renew(why) opens the live stream again (see windowrenewal)
    """

    def __init__(self, client, stream, proxy, restart=None, reopen=None, renew=None):
        self.client = client
        self.stream = stream
        self.session = stream["session"]
        self.bookmark = stream.get("bookmark")
        self.created = time.time()
        self.started = False
        self.last_beacon = self.saved = self.created
        self.position = self.runtime = 0
        self._sending = None  # the thread sending the last round's beacon and position
        self._reopen = reopen
        self._renew = renew
        programme = stream.get("programme")
        _forget_old_key_changes()
        self._key_follower = keyfollower.KeyFollower(
            proxy,
            lambda part: make_proxy(client, stream, part=part),
            known=_key_changes,
            key=(stream["channel"]["id"], programme["start"]) if programme else None,
            restart=(lambda part, seconds: restart(self, part, seconds)) if restart else None,
        )
        window_end = stream.get("window_end")
        starts = functools.partial(programme_start, client, stream["channel"])
        self.renewal = windowrenewal.WindowRenewal(window_end, starts) if window_end else None

    @property
    def id(self):
        """Return the provider's ID of the session."""
        return self.session["session_id"]

    @property
    def proxy(self):
        """Return the proxy the stream plays through now (see KeyFollower)."""
        return self._key_follower.proxy

    @property
    def switch_began(self):
        """Return when the switch to another key's part began (see switch_to); 0 while none is on."""
        return self._key_follower.switch_began

    def start(self):
        """Note that playback started: beacons and key changes are timed from now."""
        self.started = True
        self.last_beacon = time.time()
        self._key_follower.started()
        kodiutil.log("session %s started" % self.id)

    def hold(self):
        """Call off a restart timed for this stream: another stream is on its way."""
        self._key_follower.hold()

    def switch_to(self, part):
        """Note that Kodi is about to play this stream through another key's part's proxy; return that proxy."""
        proxy = self._key_follower.part_proxy(part)
        self._key_follower.switch(proxy)
        return proxy

    def switched(self):
        """Note that the proxy switched to plays: the one before goes."""
        self._key_follower.switched()

    def tick(self, player, now=None, own=True):
        """Note the position while it plays, save it now and then, and send the beacon when due.

        :param own: whether the player's position is this stream's; False during a channel
            switch, whose position would read as a jump or be saved as this one's
        """
        now = now or time.time()
        due = []
        if own:
            self._follow(player, now)
            self._renew_if_due(player, now)
            if self.bookmark and now - self.saved >= BOOKMARK_EVERY:
                self.saved = now
                due.append(functools.partial(save_bookmark, self.client, self.bookmark, self.position, self.runtime))
        if now - self.last_beacon >= self.session["interval"]:
            self.last_beacon = now
            due.append(self._beacon)
        if due:
            self._send(due)

    def _send(self, due):
        """Send what is due on a thread: the service's loop must not wait for the provider.

        While the last round's sending still runs (a slow provider, a token renewal), this
        round's is left out: the position comes again in BOOKMARK_EVERY, the beacon in its interval.
        """
        if self._sending and self._sending.is_alive():
            kodiutil.log("session %s: the last beacon is still being sent, this one is left out" % self.id, xbmc.LOGDEBUG)
            return

        def send():
            for work in due:
                work()

        self._sending = threading.Thread(target=send, daemon=True)
        self._sending.start()

    def _beacon(self):
        try:
            self.client.beacon(self.session)
        except provider.ApiError as e:
            kodiutil.log("beacon failed: %s" % e, xbmc.LOGWARNING)

    def _renew_if_due(self, player, now):
        """Open the live stream again when its window renewal is due (see windowrenewal); a new stream ends this session."""
        if self.renewal and self._renew and self.renewal.is_due(now, keyfollower.live_lag(player)):
            self.renewal.note_try(now)
            why = "before its window ends" if now < self.renewal.window_end else "after its window ended"
            kodiutil.log("opening the live stream again %s" % why)
            self._renew(why)

    def _follow(self, player, now):
        if self.bookmark or self.proxy.rewriter.change_times:
            try:
                if player.isPlaying():
                    self.position, self.runtime = player.getTime(), player.getTotalTime()
            except RuntimeError:
                pass
        self._key_follower.follow(self.position, player, now)

    def close(self, keep_proxy=False):
        """Stop the proxies, save the last position, release the session (best effort).

        :param keep_proxy: the proxy it plays through stays (see licproxy.LicenceProxy.sleep)
        """
        self._key_follower.close(keep=self.proxy if keep_proxy else None)
        if self._sending:
            # A beacon still on its way must not arrive after the closing one.
            self._sending.join(CLOSE_WAIT)
        if self.bookmark and self.position:
            save_bookmark(self.client, self.bookmark, self.position, self.runtime)
        try:
            self.client.beacon(self.session, complete=True)
        except provider.ApiError as e:
            kodiutil.log("closing session failed: %s" % e, xbmc.LOGWARNING)
        kodiutil.log("session %s closed" % self.id)

    def sleep(self):
        """Close the session but keep its proxy, asleep: a request to it reopens the stream (see licproxy.LicenceProxy.sleep)."""
        self.close(keep_proxy=True)
        self.proxy.sleep(self._reopen)


def _forget_old_key_changes():
    """Keep the key changes of only the KEPT_KEY_CHANGES programmes found last."""
    # list() copies the keys at once: a KeyFollower may add one from another thread meanwhile.
    for key in list(_key_changes)[:-KEPT_KEY_CHANGES]:
        _key_changes.pop(key, None)


def licence_refused(code):
    """Tell the user the licence server refused the stream, and remember a NOT_TRUSTED one until Kodi restarts."""
    if code == NOT_TRUSTED:
        kodiutil.home().setProperty(LICENCE_REFUSED, code)
    xbmcgui.Dialog().ok(kodiutil.name(), licence_message(code))


def licence_message(code):
    """Return the message for a licence refused with this code (None: a Kodi off Android, see untrusted_widevine)."""
    return kodiutil.string(30012) if code in (None, NOT_TRUSTED) else kodiutil.string(30013) % code


def audio_languages():
    """Return the ISO 639-2 codes for Kodi's "Preferred audio language" setting, best first.

    One audio key pair per stream (see licproxy), so the choice is made before
    playback. The original soundtrack is labelled "mul"; an unlisted foreign
    language falls back to it. [] keeps the default, Hungarian.
    """
    value = kodiutil.kodi_setting("locale.audiolanguage")
    if not value or value == "mediadefault":
        return []
    if value == "original":
        return ["mul"]
    lang = xbmc.getLanguage(xbmc.ISO_639_2) if value == "default" else xbmc.convertLanguage(value, xbmc.ISO_639_2)
    return [] if lang in ("", "hun") else [lang, "mul"]
