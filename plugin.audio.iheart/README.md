# iHeartRadio for Kodi

Live radio and podcasts from iHeartRadio, for Kodi 19 and later.

A rebuild of divingmule's `plugin.audio.iheart` 0.1.1 (2021), which is
Python 2 only and does not install on current Kodi. Same add-on id, so it
replaces the old one. Unofficial: not made or supported by iHeartMedia.

## What it does

- **Live radio near you:** your city (chosen in Settings), else the nearest
  one by your address.
- **Live radio by city** (state, then city) and **by genre**, and
  **Recommended stations**.
- **Podcasts:** iHeart's categories, each show's episodes (paged).
- **Search** for stations and podcasts.
- **My Stations / My Podcasts:** follow or unfollow from an item's context
  menu. Signed in, these are your iHeartRadio account's, as in the iHeart
  apps. Not signed in, follows are kept on an anonymous iHeart profile for
  this device.
- **Now playing:** a small service shows the song on air (title, artist,
  album art), cleaned up from the stream's own title.
- **Lyrics:** with [Lyrics View](../script.module.lyricsview) as the
  player's lyrics add-on (Settings > Lyrics has a button that sets it), the
  player's Lyrics button shows the song on air's lyrics, synced line by
  line, switching with each song.

## Lyrics

iHeart has Musixmatch's lyrics for most songs, timestamped
(`GET /api/v3/catalog/tracks/lyrics?trackId=N&timestamped=true`). What they
need is when the song started in the audio you hear. iHeart's live
metadata API can't say: its times run over a minute ahead of the HLS
stream, and the digital streams play their own breaks (and sometimes songs
in place of ads), so they don't follow the broadcast's times either.

The direct AAC stream (the default) can: its Shoutcast stream title changes
as each song starts playing, and carries iHeart's track id:

    Olivia Dean - text="Man I Need" song_spot="M" ... TPID="344888326" ...
    title="Kiss Me More",artist="DOJA CAT / SZA",url="song_spot="F" ... TPID="137802465" ...

(`M`: the station's songs; `F`: songs the stream plays in place of the
station's ads; `T` and others: station IDs, ads and DJ breaks, track id 0.)
The service watches the player's title, notes each song and the player's
clock at its start (home window property `iheart.song`), and shows the
clean title. Lyrics View hands this add-on the Lyrics button
(`lyricsview.handler`); run as a script, it times each line from that
clock (plus the timing setting) and follows the next song (Lyrics View's
`watch=`).

Limits: the song already playing when you tune in has no known start, so
its lyrics are an unsynced sheet; the next song is synced. Talk stations,
breaks and the HLS stream (setting) have no lyrics.

## IPTV Manager (Kodi's Radio section)

With [IPTV Manager](https://github.com/add-ons/service.iptv.manager)
installed, the add-on offers stations as **radio** channels, so they appear
under Radio in Kodi's PVR (IPTV Simple), alongside any TV channels:

- **Radio channels** (Settings > IPTV Manager): My Stations and my city
  (default), My Stations only, or my city only (up to 150 stations).
- Groups: "iHeartRadio: My Stations" and "iHeartRadio: <city>".
- Channels play through the add-on, so now playing works there too.
- Guide: each music station's real song lineup (about the last half day,
  with album art) and the song on air when IPTV Manager last refreshed.
  Ad and DJ breaks, and everything after the last known song, show as the
  station. Talk, sports and partner stations (K-LOVE, public radio) publish
  no songs, so they show as the station all day. There are no upcoming
  songs: live radio publishes none. Show schedules come from iHeart's
  station websites' API, which refuses requests from outside those sites.

After following stations, use **Refresh channels in IPTV Manager now** in
the same settings page (or IPTV Manager's own refresh).

## Sign-in

Choose **Sign in to iHeartRadio** in the main menu, or set the email and
password in Settings > Account. **Sign out** is in the same place. Accounts
that sign in with Google, Facebook or Apple need a password set on
iheart.com first.

## How it works

It uses the API www.iheart.com uses (`us.api.iheart.com`):

| What | Endpoint |
|---|---|
| Sign in | `POST /api/v1/account/login` (form: userName, password, deviceId, deviceName, host) |
| Anonymous session | `POST /api/v1/account/loginOrCreateOauthUser` (accessTokenType=anon) |
| Stations | `GET /api/v2/content/liveStations` (marketId, genreId, id, offset) |
| Cities | `GET /api/v2/content/markets` (useIP=true for the nearest) |
| Genres | `GET /api/v3/catalog/genres?genreType=liveStation` |
| Recommended | `GET /api/v3/recs/live-station` |
| Followed stations | `GET/PUT /api/v3/profiles/follows/live`, `DELETE .../live/{id}` |
| Followed podcasts | `GET /api/v3/podcast/follows`, `PUT/DELETE .../follows/{id}` |
| Podcasts | `/api/v3/podcast/categories[/{id}]`, `/podcasts/{id}/episodes`, `/episodes/{id}` |
| Search | `GET /api/v3/search/all` (station=true, podcast=true) |
| Now playing (HLS) | `GET /api/v3/live-meta/stream/{id}/currentTrackMeta` |
| Song history (guide) | `GET /api/v3/live-meta/stream/{id}/trackHistory` |
| Lyrics | `GET /api/v3/catalog/tracks/lyrics?trackId=N&timestamped=true` |

Signed-in calls carry `X-IHR-Profile-ID` and `X-IHR-Session-ID`. Streams
are each station's direct AAC stream (default; its song titles are mixed
with tracking fields, which the service cleans up) or its HLS stream.

## Reporting a problem

Run Settings → Account → Test connection and add its report to the bug
report. It checks the session, your city, a station's stream, the guide and
podcasts, and holds no private data: counts and codes only. It asks first
whether to also play that station for a few seconds, muted; that play
registers no listen with iHeart. Kodi's log has the full errors; read it before sharing it.

## Tests

`tools/smoke_test.py` drives the add-on's router against the live API with
Kodi stubbed: every menu, a station play (AAC and HLS), an episode play,
search, IPTV Manager's channels and guide, a wrong password, the stream
titles of a live station, lyrics (timed and not, from the Lyrics button),
the now-playing service on a simulated player, and follow/unfollow round
trips. It signs in with
`IHEART_EMAIL` / `IHEART_PASSWORD` when set (repository secrets in the
endpoint checks), else uses an anonymous session.
