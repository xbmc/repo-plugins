# Plugin for RadioFrance podcast

RadioFrance moved away from `rss` based podcast toward a proprietary application and web-based environment. Justification is protection of authors rights.

This add-on try to provide back accesses to those podcast on Kodi.

# Live radio: rewind, back / forward

The web player rewinds a live radio (its buttons are 15 s back and 30 s forward). The add-on does the same:

- **Station context menu** (`C` / long press on a live radio in the list): *Rewind 5 minutes / 15 minutes / 1 hour*.
- **Back / forward while it plays** (optional): copy `resources/keymaps/plugin.audio.radiofrance.xml` into
  `<kodi userdata>/keymaps/` and restart Kodi. In the full screen audio window, Left / Right then go 15 s back /
  30 s forward in a live Radio France stream (the stream is reopened at the new offset, so expect a second of
  buffering, as on the web). For anything else that is playing the keys keep Kodi's own skip, so other content
  is not affected. The steps are the numbers in that file.

# Kodi PVR: live radios and programme guide in IPTV Simple

The add-on can write the two files that Kodi's *PVR IPTV Simple Client* reads: an M3U playlist of the live radios
and an XMLTV programme guide (programme titles, episode titles, images). Kodi then shows the radios in its Radio
section and a real programme guide (EPG).

Set up (Kodi 21 / IPTV Simple 21):

1. Add-on settings, *Kodi PVR (IPTV Simple)*: switch on **Keep the IPTV Simple files up to date**, then press
   **Update the files now**. The files are written to `special://profile/addon_data/plugin.audio.radiofrance/iptv/`
   (`radiofrance.m3u`, `radiofrance.xml`) and refreshed in the background (a Kodi service, every 6 hours by default).
2. Install *PVR IPTV Simple Client*, add an instance and set:
   - General: *Location* = Local path, *M3U play list path* = `.../iptv/radiofrance.m3u`;
   - EPG settings: *XMLTV path* = `.../iptv/radiofrance.xml`;
   - Catchup: **Enable catchup** on; **Play from EPG in Live TV mode (using timeshift)** off (the entries are plugin
     URLs played like a video);
   - General, *Auto refresh mode*: *Repeated refresh* every 60 minutes, so the files rewritten by the add-on are read again.
3. Restart Kodi (or disable and enable the PVR client).

## Playing a programme from its start, from the guide

Every programme that can be played has a `catchup-id` (a plugin URL of this add-on, `mode=replay`). For a
`catchup="vod"` channel IPTV Simple calls a programme *playable* exactly when it has one (its *catchup window* and
*only on finished programmes* settings are not used for such channels), and Kodi offers it:

- **One click**: *Settings > PVR & Live TV > Guide > Select action* = **Smart select**. OK on a **past** programme
  then plays it from its beginning (if it has no replay it shows its information); OK on the programme on air
  switches to the live radio; OK on a future one offers a reminder.
- **Context menu** of any playable programme (past or on air): **Play programme** plays it from its beginning, and
  **Play programmes from here** goes on with the programmes that follow it.

What plays: a programme whose audio is published is played from the site's podcast file (up to *days back*). One
that is not published (yet, or ever: music programming) is played from the live stream's timeshift for as long as any
part of it is still within the *Replay depth* (55 minutes by default, which is what was verified): from its beginning
when that is within the depth, otherwise from the earliest point the stream allows, and a notice says how many minutes
are missing. Once all of it is older than the depth it is not playable.

Verify that **Enable catchup** is on in the IPTV Simple instance (it is off by default: nothing is
playable without it).

# Copyrights & Licence

- Copyrights (c): Baptiste Fouques 2024
- Licence: GPLv3 (see Licence.txt)
- Based for starter on https://github.com/zag2me/plugin.audio.example


    > This program is free software: you can redistribute it and/or modify it under the terms of the GNU General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.
    >
    > This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
    >
    > You should have received a copy of the GNU General Public License along with this program. If not, see <https://www.gnu.org/licenses/>.

