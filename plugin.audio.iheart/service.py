"""Now playing, and song timing for lyrics.

While an iHeart station plays:

- Direct AAC stream (the default): the stream's title is the song, in step
  with the audio, as a set of tracking fields (lib/live.py). Each time it
  changes, the player's title, artist and cover are replaced with the clean
  song, and the song is noted in the home window property iheart.song with
  the player's clock at that moment, where its lyric timestamps start (none
  for the song already playing when the station was tuned in).
- HLS stream: the song on air from iHeart's live metadata, every 15s (no
  lyrics: HLS runs over a minute behind it, and its titles carry no ids).
"""

import json

import xbmc
import xbmcgui

from lib import kodiutils as ku
from lib import live
from lib.api import IHeart, image

TICK = 0.5          # seconds between checks while a station plays
POLL = 15           # seconds between iHeart now-playing calls (HLS)
ADDON_ID = "plugin.audio.iheart"
FANART = ku.addon().getAddonInfo("fanart")


class Player(xbmc.Player):
    def onAVStarted(self):
        # Something else started (another add-on, the library): not ours.
        try:
            playing = self.getPlayingFile()
        except RuntimeError:
            return
        if "ihrhls.com" not in playing and "iheart" not in playing:
            clear()

    def onPlayBackStopped(self):
        clear()

    def onPlayBackEnded(self):
        clear()


def debug(msg):
    if ku.get_setting_bool("debug_log"):
        ku.log(msg)


def clear():
    home = xbmcgui.Window(10000)
    home.clearProperty("iheart.station")
    home.clearProperty(live.SONG)
    if home.getProperty("lyricsview.handler") == ADDON_ID:
        home.clearProperty("lyricsview.handler")


def station(home):
    return {k: home.getProperty("iheart.%s" % k) for k in ("name", "desc", "logo")}


def show(player, title, artist, album, art, fanart=""):
    # A copy of the playing item: Kodi applies an update only to the item
    # with the same path (CApplication::OnMessage, GUI_MSG_UPDATE_ITEM), and
    # that path is the plugin URL, or pvr://... from IPTV Manager's channels.
    li = player.getPlayingItem()
    tag = li.getMusicInfoTag()
    tag.setTitle(title)
    tag.setArtist(artist)
    tag.setAlbum(album)
    li.setArt({"thumb": art, "icon": art, "fanart": fanart or FANART})
    player.updateInfoTag(li)


def show_song(player, home, song):
    st = station(home)
    if live.is_song(song):
        title = song["title"] or st["name"]
        show(player, title, song["artist"] or st["name"], song.get("album") or st["name"], song["art"] or st["logo"],
             song.get("fanart"))
    else:   # station ID, ad or DJ break: the station
        title = st["name"]
        show(player, title, st["desc"] or st["name"], st["name"], st["logo"])
    return title


def catalogue(api, song):
    """The song's artist and album as iHeart's catalogue has them (the
    stream's are sometimes in capitals, and have no album)."""
    if not live.is_song(song):
        return
    t = api.track(song["tpid"])
    if t.get("artistName"):
        song["artist"] = t["artistName"]
    song["album"] = t.get("albumName") or ""
    song["fanart"] = artist_fanart(api, t.get("artistId"))


ARTISTS = {}    # artist id -> backdrop URL ("" for none), for this run


def artist_fanart(api, artist_id):
    """A 16:9 backdrop of the artist's photo (iHeart's image service crops
    it), when iHeart has one and the setting is on; else ""."""
    if not artist_id or not ku.get_setting_bool("artist_fanart", True):
        return ""
    if artist_id not in ARTISTS:
        ARTISTS[artist_id] = ("https://i.iheart.com/v3/catalog/artist/%s?ops=fit(1920,1080)" % artist_id
                              if api.artist(artist_id).get("image") else "")
    return ARTISTS[artist_id]


def show_meta(player, home, meta, api):
    st = station(home)
    if meta:
        cover = image(meta.get("imagePath") or "", 500)
        show(player, meta.get("title") or st["name"], meta.get("artist") or st["name"],
             meta.get("album") or st["name"], cover or st["logo"], artist_fanart(api, meta.get("artistId")))
    else:
        show(player, st["name"], st["desc"] or st["name"], st["name"], st["logo"])


def run():
    monitor, player, home = xbmc.Monitor(), Player(), xbmcgui.Window(10000)
    api = IHeart({})
    sid_now, icy, last_meta, waited = None, None, None, POLL
    shown = {}      # the title this service last gave the player
    while not monitor.waitForAbort(TICK):
        sid = home.getProperty("iheart.station")
        if sid != sid_now:      # another station (or none): start over
            sid_now, icy, last_meta, waited = sid, None, None, POLL
            shown.clear()
        if not sid or not player.isPlayingAudio():
            continue
        if ku.selftest_playing():
            # Test connection's short play (lib/selftest.py): the play route
            # sets no station for it; this also leaves a station's song info
            # alone while the test plays.
            continue
        tags = ku.get_setting_bool("now_playing", True)
        song = live.parse_icy(xbmc.getInfoLabel("MusicPlayer.Title"), xbmc.getInfoLabel("MusicPlayer.Artist"))
        if song:
            try:
                if not icy or song["key"] != icy["key"]:
                    # The first title is the song already playing at tune-in:
                    # its start isn't known, so its lyrics aren't timed.
                    song["t0"] = None if icy is None else player.getTime()
                    catalogue(api, song)
                    icy = song
                    home.setProperty(live.SONG, json.dumps(song))
                    debug("on air: %s - %s (%s, track %s)" % (song["artist"], song["title"], song["spot"],
                                                              song["tpid"]))
                if tags:
                    shown["title"] = show_song(player, home, icy)
                else:
                    shown["title"] = xbmc.getInfoLabel("MusicPlayer.Title")
            except RuntimeError:    # stopped between the check and the update
                pass
            continue
        if not home.getProperty("iheart.hls"):
            title = xbmc.getInfoLabel("MusicPlayer.Title")
            if title and title != shown.get("title", home.getProperty("iheart.name")):
                # A clean title this service didn't set: a Kodi that reads
                # iHeart's stream titles itself. Its track id is looked up.
                artist = xbmc.getInfoLabel("MusicPlayer.Artist")
                song = live.plain_song(title, artist, api.track_history(sid, limit=3))
                try:
                    song["t0"] = None if icy is None else player.getTime()
                except RuntimeError:
                    continue
                icy = song
                home.setProperty(live.SONG, json.dumps(song))
                shown["title"] = title
                debug("on air (player's title): %s - %s (track %s)" % (artist, title, song["tpid"]))
            continue
        if not tags:
            continue
        waited += TICK
        if waited < POLL:
            continue
        waited = 0
        meta = api.now_playing(sid)
        key = ((meta or {}).get("title"), (meta or {}).get("artist"))
        if key != last_meta:
            try:
                show_meta(player, home, meta, api)
                last_meta = key
            except RuntimeError:
                pass


if __name__ == "__main__":
    run()
