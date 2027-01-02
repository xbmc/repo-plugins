"""Runs the local playlist/licence proxy for as long as Kodi runs, and
reports plays of Apple Music songs and music videos back to Apple."""

import json
import os
import time
from urllib.parse import parse_qs, urlparse

import xbmc
import xbmcgui

from lib import kodiutils, proxy as proxy_mod
from lib.api import Api, media_user_token
from lib.proxy import Proxy

NATURAL_END, SKIPPED, PAUSED = 7, 2, 3


def handover():
    """The addon gave Kodi's music player a silent clip in place of an Apple
    stream it can't play (see defer_from_music_player in default.py). Once
    the clip starts, jump to the song's playlist position: Player.GoTo plays
    it via TMSG_PLAYLISTPLAYER_PLAY, which names no player, so Kodi picks
    the video player."""
    home = xbmcgui.Window(10000)
    note = home.getProperty("applemusic.goto")
    if not note or note.startswith("jumped:"):    # the addon already jumped
        return False
    pos, _, made = note.partition(":")
    if not pos.isdigit() or (made.isdigit() and time.time() - int(made) > 60):
        home.clearProperty("applemusic.goto")     # left over; never act on it
        return False
    try:
        playing = xbmc.Player().getPlayingFile()
    except Exception:
        return False
    if not _on_clip(playing, int(pos)):
        if playing != _LAST_SEEN.get("file"):
            _LAST_SEEN["file"] = playing
            # Not what is playing: a path can hold a network share's login
            kodiutils.log("Hand-over to item %s is waiting for the silent clip" % pos)
        return False
    # Marks the jump, so the addon resolves the song normally rather than
    # treating the music player (playing the clip) as forcing it again.
    home.setProperty("applemusic.goto", "jumped:%s" % pos)
    players = json.loads(xbmc.executeJSONRPC(json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "Player.GetActivePlayers"}))).get("result") or []
    pid = next((pl["playerid"] for pl in players if pl.get("type") == "audio"),
               players[0]["playerid"] if players else 0)
    res = xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "Player.GoTo",
                                          "params": {"playerid": pid, "to": int(pos)}}))
    kodiutils.log("Handed playlist item %s from the music player to the video player: %s" % (pos, res))
    return True


_LAST_SEEN = {}


def _on_clip(playing, pos):
    """Whether the music player is on the silent clip given for item pos.
    After Next, Kodi reports the clip's own path. When a song ends and Kodi
    moves on by itself, it queued the clip seconds earlier, and may report
    the playlist entry's plugin:// path instead; then the playlist position
    tells."""
    if os.path.basename(playing) == "silence.wav":
        return True
    playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
    if playlist.getposition() != pos or pos >= playlist.size():
        return False
    return playing == playlist[pos].getPath()


def broadcast_fields(title):
    """A broadcast stream's title, iHeart style: text="<title>"
    song_spot="M|T" itunesTrackId="<Apple id or 0>" amgArtworkURL="...".
    {} when it isn't one."""
    import re
    if 'text="' not in (title or ""):
        return {}
    return dict(re.findall(r'(\w+)="([^"]*)"', title))


_ON_AIR = {}


def broadcast_tick(player):
    """While a broadcast station (played by Kodi's own player) sends its song
    as a set of fields, show it in the player like any song: its title,
    artist and cover. Kodi puts each new raw title back, so this runs every
    second; the song is also noted for the lyrics (applemusic.live)."""
    home = xbmcgui.Window(10000)
    noted = home.getProperty("applemusic.broadcast")
    if not noted:
        return
    try:
        if not player.isPlayingAudio() or player.getPlayingFile().split("?")[0] != noted.split("?")[0]:
            return
    except Exception:
        return
    raw = xbmc.getInfoLabel("MusicPlayer.Title")
    fields = broadcast_fields(raw)
    if not fields.get("text"):
        return
    artist = xbmc.getInfoLabel("MusicPlayer.Artist")
    track = fields.get("itunesTrackId", "0")
    art = fields.get("amgArtworkURL", "").replace("fit(200,200)", "fit(600,600)")
    music = fields.get("song_spot", "M") == "M"
    home.setProperty("applemusic.live", json.dumps({
        "title": fields["text"], "artist": artist if music or track not in ("", "0") else "",
        "album": "", "art": art, "adamids": {"stream": track} if track not in ("", "0") else {}}))
    li = xbmcgui.ListItem(fields["text"])
    tag = li.getMusicInfoTag()
    tag.setTitle(fields["text"])
    tag.setArtist(artist)
    if art:
        li.setArt({"thumb": art, "icon": art})
    try:
        player.updateInfoTag(li)
    except Exception as exc:
        kodiutils.log_error("Could not update the player info: %s" % exc)
        return
    song = (fields["text"], artist)
    if _ON_AIR.get("song") != song:
        _ON_AIR["song"] = song
        kodiutils.log("Broadcast station on air: %s - %s%s" % (
            artist, fields["text"], "" if track in ("", "0") else " (Apple id %s)" % track))


LYRICS_NOTE = "lyricsview.applemusic"


def note_for_lyrics(playing, item, live):
    """Tell Lyrics View (script.module.lyricsview) what this addon is
    playing, so it fetches the lyrics itself with this addon's saved tokens:
    {"file", "id"} for a catalogue song, {"file", "live": true} for live
    radio (the song on air is in applemusic.live). Anything else clears it:
    library-only uploads and music videos have no Apple lyrics."""
    home = xbmcgui.Window(10000)
    if live:
        home.setProperty(LYRICS_NOTE, json.dumps({"file": playing, "live": True}))
    elif item and not item["video"] and not item["lib"]:
        home.setProperty(LYRICS_NOTE, json.dumps({"file": playing, "id": item["id"]}))
    else:
        home.clearProperty(LYRICS_NOTE)


# Set by Test connection while it plays a song to test the licence.
TEST_PLAYING = "plugin.audio.applemusic.test.playing"


class Reporter(xbmc.Player):
    """Sends a PLAY_START when one of this addon's streams starts and a
    PLAY_END when it finishes, is skipped or is stopped, so the play counts
    towards Apple's Recently Played, recommendations and Replay."""

    # Songs of this add-on that start but end or fail before any sound, in a
    # row, before the queue is stopped. With every song failing the same way
    # (#206: no decrypter on a CoreELEC build), Kodi moved on to the next each
    # time, running the add-on again every few seconds, and stopped
    # responding after about 50.
    FAILURES_BEFORE_STOP = 3

    def __init__(self):
        super().__init__()
        self.api = Api()
        self.cur = None
        self._unstarted = False     # one of ours started, no sound yet
        self._failures = 0

    def _enabled(self):
        # Test connection's few-second play is not a play to count
        if xbmcgui.Window(10000).getProperty(TEST_PLAYING):
            return False
        return media_user_token() and kodiutils.get_setting_bool("report_plays", True)

    def _ours(self):
        try:
            f = self.getPlayingFile()
        except Exception:
            return None
        root = proxy_mod.base()
        if not f.startswith(root + "/"):
            return None
        u = urlparse(f[len(root):])     # the path past the per-run token
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/master.m3u8" and q.get("adam"):
            return {"id": q["adam"], "lib": q.get("lib") == "1", "video": False}
        if u.path == "/mv/master.m3u8" and q.get("adam"):
            return {"id": q["adam"], "lib": False, "video": True}
        return None

    def _live(self):
        """Live radio through this addon's proxy (its lyrics come from the
        song on air)."""
        try:
            playing = self.getPlayingFile()
            return (playing.startswith(proxy_mod.base() + "/live/")
                    or (playing.split("?")[0].split("|")[0] ==
                        (xbmcgui.Window(10000).getProperty("applemusic.broadcast") or "-").split("?")[0]))
        except Exception:
            return False

    def _send(self, start, cur, reason=None):
        try:
            ev = self.api.play_event(start, cur["id"], cur["lib"], cur["video"], cur["duration"],
                                     0, cur["pos"], reason)
            self.api.report_play(ev)
        except Exception as exc:
            kodiutils.log_error("Play activity failed: %s" % exc)

    def end(self, reason=None):
        cur, self.cur = self.cur, None
        if not cur:
            return
        if reason is None:
            reason = NATURAL_END if cur["pos"] >= cur["duration"] - 3 else SKIPPED
        self._send(False, cur, reason)

    def onAVStarted(self):
        self._unstarted = False
        self._failures = 0
        if handover():
            return    # Kodi is between players now; the song's own start follows
        item = self._ours()
        try:
            playing = self.getPlayingFile()
        except Exception:
            playing = ""
        note_for_lyrics(playing, item, self._live())
        if self.cur:
            self.end()
        if not self._enabled():
            return
        item = self._ours()
        if not item:
            return
        try:
            item["duration"] = self.getTotalTime() or 0
        except Exception:
            item["duration"] = 0
        item["pos"] = 0
        self.cur = item
        self._send(True, item)

    def onPlayBackStarted(self):
        handover()
        self._unstarted = self._queued_is_ours()

    def onPlayBackEnded(self):
        self._check_failed()
        self.end(NATURAL_END)

    def onPlayBackError(self):
        self._check_failed()

    def _queued_is_ours(self):
        """Whether the item Kodi is starting is one of this add-on's."""
        try:
            if self.getPlayingFile().startswith(proxy_mod.base() + "/"):
                return True
        except Exception:
            pass
        for kind in (xbmc.PLAYLIST_MUSIC, xbmc.PLAYLIST_VIDEO):
            try:
                playlist = xbmc.PlayList(kind)
                pos = playlist.getposition()
                if 0 <= pos < playlist.size() and playlist[pos].getPath().startswith(
                        "plugin://plugin.audio.applemusic/"):
                    return True
            except Exception:
                continue
        return False

    def _check_failed(self):
        """One of ours ended or failed before any sound: count it, and stop
        the queue after FAILURES_BEFORE_STOP in a row."""
        if not self._unstarted:
            return
        self._unstarted = False
        self._failures += 1
        kodiutils.log_error("Song %d in a row ended before it started" % self._failures)
        if self._failures < self.FAILURES_BEFORE_STOP:
            return
        self._failures = 0
        for kind in (xbmc.PLAYLIST_MUSIC, xbmc.PLAYLIST_VIDEO):
            try:
                xbmc.PlayList(kind).clear()
            except Exception:
                pass
        try:
            self.stop()
        except Exception:
            pass
        kodiutils.notify("%d songs in a row did not start; the queue was stopped. "
                         "Kodi's log has the details." % self.FAILURES_BEFORE_STOP)

    def onPlayBackStopped(self):
        self._unstarted = False
        self._failures = 0
        xbmcgui.Window(10000).clearProperty(LYRICS_NOTE)
        # A stop between the silent clip and the jump leaves the note; it
        # must not move a later, unrelated playlist.
        home = xbmcgui.Window(10000)
        if not home.getProperty("applemusic.goto").startswith("jumped:"):
            home.clearProperty("applemusic.goto")
        self._stopped()

    def _stopped(self):
        self.end(None if not self.cur else (NATURAL_END if self.cur["pos"] >= self.cur["duration"] - 3 else PAUSED))

    def tick(self):
        broadcast_tick(self)
        # In case Kodi moved onto the clip without a start callback (a song
        # ending and the next starting gaplessly).
        handover()
        if self.cur:
            try:
                if self.isPlaying():
                    self.cur["pos"] = self.getTime()
                    if not self.cur["duration"]:
                        self.cur["duration"] = self.getTotalTime() or 0
            except Exception:
                pass


if __name__ == "__main__":
    proxy = Proxy()
    try:
        proxy.start()
    except Exception as exc:
        kodiutils.log_error("Failed to start the proxy: %s" % exc)
        proxy = None
    reporter = Reporter()
    monitor = xbmc.Monitor()
    while not monitor.waitForAbort(1):
        reporter.tick()
    if proxy:
        proxy.stop()
        kodiutils.log("Proxy stopped")
