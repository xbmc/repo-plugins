# TuneIn Radio for Kodi

Live radio and podcasts from TuneIn's directory, for Kodi 19 and later.
Unofficial: not made or supported by TuneIn.

## What it does

- **Browse:** local radio (FM, AM, internet), music by genre, talk, sports,
  by country/place and language, and podcasts.
- **Search** for stations, shows and podcasts.
- **My Favourites:** add or remove from any station's or show's context menu.
  - **Signed in**, they are your TuneIn account's favourites, the same as in
    the TuneIn app and website.
  - **Signed out**, they are kept on this Kodi (and can be copied to your
    account when you sign in).
- **Sign in** (root menu or Settings > Account), two ways:
  - **With a code:** the add-on shows a short code; enter it at
    `tunein.com/auto` on your phone or computer.
  - **With username (or email) and password.** The password is kept in the
    add-on's settings so the add-on can sign in again by itself when TuneIn
    ends the session.
  - **Sign out** in Settings > Account.
- **Now playing:** a small service shows the song on air with cover art,
  from TuneIn's now-playing service.

- **Lyrics:** with [Lyrics View](../script.module.lyricsview) as the player's
  lyrics add-on (Settings > Lyrics has a button that sets it), the player's
  Lyrics button shows the song on air's lyrics and follows the next song.

TuneIn Premium stations and content are not available.

## Lyrics

The words come from [LRCLIB](https://lrclib.net), a free lyrics database, by
the song's title and artist. The song comes from the station's own stream
(its "Artist - Title" line), or from TuneIn for stations it knows the song of.

The stream's line changes as a song starts, so that is where the lyrics'
times are counted from. The song already playing when you tune in, and songs
only TuneIn names (HLS streams), have no known start: their lyrics are a
plain sheet. Stations differ in how exactly they change the line; Settings >
Lyrics moves the lyrics earlier or later. Talk, podcasts and stations that do
not name their songs have no lyrics.

## IPTV Manager (Kodi's Radio section)

With [IPTV Manager](https://github.com/add-ons/service.iptv.manager) or IPTV
Merge installed, the add-on offers stations as **radio** channels:

- **Radio channels** (Settings > IPTV Manager): My Favourites (default), My
  Favourites and local radio, or local radio only. With no favourites, the
  default gives no channels.
- Channels play through the add-on, so the song on air and lyrics work too.
- Guide: the station's shows, for today and the next two days, when TuneIn has
  its schedule (mostly talk, news and sports). The others show as the station.

## Reporting a problem

Run Settings > Account > **Test connection** and add its report to the bug
report. The report holds no private data; Kodi's log has the full errors, so
read it before sharing it.

## Checks

`tools/smoke_test.py` runs the add-on's router against TuneIn's live API
(daily on GitHub, and on every change). Set `TUNEIN_USERNAME` /
`TUNEIN_PASSWORD` to also test sign-in and account favourites.
