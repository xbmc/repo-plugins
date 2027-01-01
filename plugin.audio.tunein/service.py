"""Now playing: while a TuneIn station plays, the player shows the song on
air (title, artist, cover) from TuneIn's now-playing service, refreshed
when TuneIn says it may have changed (its "Ttl", 10 s to 5 min).

Many streams also send their own song line (ICY), which Kodi writes over
the title every few seconds, dropping the artist and album: seen on Kodi 22
("Song by Artist" in the title, no artist). So the service checks the title
on screen every second: when it is no longer the one it set, the stream's
line has taken over (usually a new song), and TuneIn is asked again at once
(at most every 10 s) and its song put back. When TuneIn knows no song for a
station (only its slogan), the stream's own line is kept: it is the better
one. Kodi's info labels are read rather than Player.getPlayingFile(), which
logs an EXCEPTION when playback stops between two calls.

For the lyrics, the service also notes the song on air and the player's
clock when the stream's line changed to it (lib/lyrics.py).
"""

import json
import time

import xbmc
import xbmcgui

from lib import kodiutils as ku
from lib import lyrics
from lib.api import TuneIn

PLAYING = "tunein.playing"       # set by default.py when it starts a station
TICK = 1


class Player(xbmc.Player):
    def onPlayBackStopped(self):
        clear()

    def onPlayBackEnded(self):
        clear()


def clear():
    """No TuneIn station is playing any more: nothing for the lyrics."""
    home = xbmcgui.Window(10000)
    home.clearProperty(PLAYING)
    home.clearProperty(lyrics.SONG)
    if home.getProperty(lyrics.HANDLER) == ku.ADDON_ID:
        home.clearProperty(lyrics.HANDLER)


def current(home):
    try:
        return json.loads(home.getProperty(PLAYING) or "{}")
    except ValueError:
        return {}


def labels():
    """What is on screen, read through JSON-RPC: that runs on Kodi's main
    thread, where xbmc.getInfoLabel would read the song while Kodi replaces it."""
    try:
        reply = json.loads(xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "XBMC.GetInfoLabels",
            "params": {"labels": ["Player.Filenameandpath", "MusicPlayer.Title", "MusicPlayer.Artist"]}})))
    except ValueError:
        return {}
    return reply.get("result") or {}


def show(player, info, station):
    """Puts info in the player; returns the title it set (None if nothing
    was playing any more)."""
    if not player.isPlayingAudio():
        return None
    try:
        li = player.getPlayingItem()
    except RuntimeError:
        return None
    # Kodi applies an update only to the item with the playing item's own
    # path: the plugin URL, not the stream's (as iHeart's service found).
    path = labels().get("Player.Filenameandpath", "")
    if path:
        li.setPath(path)
    title = info.get("title") or station.get("name") or ""
    tag = li.getMusicInfoTag()
    tag.setTitle(title)
    tag.setArtist(info.get("artist") or info.get("station") or station.get("name") or "")
    tag.setAlbum(info.get("station") or station.get("name") or "")
    art = info.get("image") or station.get("image") or ""
    if art:
        li.setArt({"thumb": art, "icon": art})
    try:
        player.updateInfoTag(li)
    except RuntimeError:                             # stopped meanwhile
        return None
    return title


def wanted(info, on_screen):
    """Whether to put TuneIn's info in the player: when it names a song, or
    when the stream shows no line of its own."""
    return bool(info) and (bool(info.get("artist")) or not on_screen)


REFETCH = 10        # seconds: the soonest TuneIn is asked again after the title changed


class Line(object):
    """The stream's own song line: the last one seen, the song it names and
    the player's clock when it came (None for the first one: that song was
    already playing at tune-in)."""

    def __init__(self):
        self.text, self.song, self.t0 = "", None, None

    def see(self, text, artist, station, clock):
        """Takes in the title on screen when it is a new line."""
        if not text or text == self.text or text == station:
            return
        self.t0 = clock() if self.text else None
        self.text, self.song = text, lyrics.parse_line(text, artist, station)


def note_song(home, line, info):
    """Tells the lyrics what is on air, when that has changed."""
    song = lyrics.on_air(line.song, line.t0, info, line.text)
    value = json.dumps(song) if song else ""
    if home.getProperty(lyrics.SONG) != value:
        home.setProperty(lyrics.SONG, value)
        if ku.get_setting_bool("debug_log"):
            ku.log("on air: %s - %s, started at %s" % (song.get("artist"), song.get("title"), song.get("t0")))


def run():
    monitor, player, home = xbmc.Monitor(), Player(), xbmcgui.Window(10000)
    api = TuneIn()
    playing_id, wait, info, shown, asked, line = None, 0, {}, None, 0, Line()
    while not monitor.waitForAbort(TICK):
        station = current(home)
        gid = station.get("id")
        if gid != playing_id:                        # a moment for the stream to start
            playing_id, wait, info, shown, asked, line = gid, 2, {}, None, 0, Line()
        if not gid or not gid.startswith("s") or not player.isPlayingAudio():
            continue
        seen = labels()
        playing = seen.get("Player.Filenameandpath", "")
        # From IPTV Manager's channels the address is pvr://...
        if station.get("url") and playing and playing != station["url"] and "plugin.audio.tunein" not in playing \
                and not playing.startswith("pvr://"):
            clear()                                  # something else is playing now
            continue
        on_screen = seen.get("MusicPlayer.Title", "")
        if on_screen != shown:
            try:
                line.see(on_screen, seen.get("MusicPlayer.Artist", ""), station.get("name") or "",
                         player.getTime)
            except RuntimeError:                     # stopped between the check and here
                continue
        note_song(home, line, info)
        if not ku.get_setting_bool("now_playing", True):
            shown = None
            continue
        taken_over = shown is not None and on_screen != shown
        wait -= TICK
        if taken_over and time.time() - asked >= REFETCH:
            wait = 0                                 # the stream's line replaced ours: a new song?
        if wait <= 0:
            asked = time.time()
            info = api.now_playing(gid)
            wait = min(300, max(10, int(info.get("ttl") or 60)))
            if ku.get_setting_bool("debug_log"):
                ku.log("now playing %s: %s - %s" % (gid, info.get("artist"), info.get("title")))
        elif not taken_over:
            continue
        if wanted(info, on_screen if shown is None or taken_over else ""):
            title = info.get("title") or station.get("name") or ""
            shown = show(player, info, station) if on_screen != title else title
        else:
            shown = None                             # keep the stream's own song line


if __name__ == "__main__":
    run()
