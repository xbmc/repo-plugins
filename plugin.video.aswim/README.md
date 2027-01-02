# Adult Swim for Kodi *(unofficial)*

Adult Swim's episodes and its 24/7 live streams in Kodi: the free episodes
with no account, and the rest with your TV provider.

## Why this replaces the Kodi-repository version

The Adult Swim add-on in the official Kodi repository (`plugin.video.aswim`
4.0.0, by t1m) no longer works:

- **Show list:** it asks for `adultswim.com//videos` (a double slash), which
  now answers 404.
- **Playback:** the stream URLs it plays are on turner.com hosts that are gone
  (one no longer resolves, the other answers 404).

This version plays the way the website's own player does now: Warner's NGTV
media service, a short-lived CDN token, then AES-128 HLS, which Kodi plays
without a DRM module. Its version (`2026.x`) is higher than 4.0.0, so it
updates over the old one. See [docs/recon.md](docs/recon.md).

## Features

- **Shows:** every show on adultswim.com, with its free episodes in season order
- **Recently added** and **Leaving soon** (with the day an episode goes)
- **Clips:** over 4,000 free ones by show
- **Live streams:** the 13 24/7 marathon channels (Rick and Morty, Aqua Teen
  Hunger Force, The Venture Bros., Metalocalypse, Robot Chicken, Samurai Jack
  and more)
- Plot, runtime, rating and first-aired date on episodes
- **TV provider sign-in:** main menu -> Sign in with your TV provider ->
  pick yours (YouTube TV, DIRECTV, Xfinity, Spectrum and about 400 more) ->
  scan the QR code Kodi shows and sign in on your phone (the link is also
  shown as text). Signed in, every episode is
  listed and the locked ones play. No password is typed into Kodi; the
  provider's own page takes it. Signing out is on the main menu too.

## Known gaps

- **Without a sign-in, free episodes only**; some shows have none. Locked
  episodes need a TV provider account that includes Adult Swim.
- **Captions** come from the site's caption files where it still has them. For
  the other videos, and those in several sections, they are only in-band
  (CEA-608) and may not show in Kodi.
- **US-only** site; ads are not played.

## How it is tested

The cloud dev container cannot reach adultswim.com, so
the endpoint checks (`.github/workflows/endpoint-checks.yml`) drive the
add-on's own router against the live site (`tools/smoke_test.py`, Kodi
stubbed) on every change to the add-on and daily. It checks the TV-provider sign-in up to the
point a person has to sign in (provider list, registration code, sign-in
link, a locked episode refused without a sign-in); the signed-in path was
tested with YouTube TV on the owner's Kodi.

## Reporting a problem

Run **Settings > Test connection** and add its report to the bug report. It
checks each step the add-on needs here and holds no private data; Kodi's log
has the details (read it before you share it). It asks first whether to
also play a free episode for a few seconds, muted; nothing is saved by that play.

Not affiliated with or endorsed by Adult Swim or Warner Bros. Discovery.
