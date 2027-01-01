# NASA+ for Kodi *(unofficial)*

NASA+ in Kodi: NASA's free 24/7 channel, its live events, and its on-demand
library. No account, no ads.

## Why this replaces the Kodi-repository version

The NASA add-on in the official Kodi repository (`plugin.video.nasa`
3.0.3, by Tristan Fischer and enen92) only wrapped YouTube: its "live
streams" were five fixed YouTube videos from 2022 (some now deleted, the
rest ended broadcasts), and it needed `script.module.xbmcswift2`.

This version plays from NASA+ (plus.nasa.gov), NASA's own streaming
service, through the public API the website is built on. Its version
(`2026.x`) is higher than 3.0.3, so it updates over the old one. See
[docs/recon.md](docs/recon.md).

## Features

- **Live:** the 24/7 NASA+ channel and NASA's live events (launches,
  dockings, spacewalks, briefings), with upcoming events and their start
  times
- **Latest videos:** NASA+'s on-demand library, newest first, with posters,
  runtime and rating
- **Series** (in episode order) and **Topics**
- **Search**
- **NASA on YouTube:** NASA's YouTube channels, played by the YouTube add-on
  (optional)
- Clear HLS, played by Kodi's own player (NASA+'s playlists mislabel their
  audio, which gives InputStream Adaptive a silent first track) at the
  quality you set (Maximum quality: best available by default); no DRM

## How it is tested

The cloud dev container cannot reach plus.nasa.gov, so
the endpoint checks (`.github/workflows/endpoint-checks.yml`) run
`tools/smoke_test.py` on every change to the add-on and daily: it drives the add-on's own
router with Kodi stubbed, plays the NASA+ channel, a video and a series
episode (checking the playlist and its segments), and checks topics, search,
and the YouTube folder.

## Reporting a problem

Run **Settings > Test connection** and add its report to the bug report. It
checks each step the add-on needs here and holds no private data; Kodi's log
has the details (read it before you share it). It asks first whether to
also play a video for a few seconds, muted; nothing is saved by that play.

Not affiliated with or endorsed by NASA.
