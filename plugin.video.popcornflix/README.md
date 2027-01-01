# Popcornflix for Kodi *(unofficial)*

Browse and play [Popcornflix](https://popcornflix.com/)'s free movies and TV
shows in Kodi. There is no account or sign-up: the service has none.

## Why this replaces the Kodi-repository version

The Popcornflix add-on in the official Kodi repository (7.0.0, by t1m) no
longer works: it was written for the `api.unreel.me` API, and every one of
those calls now answers HTTP 404. popcornflix.com has moved to Future Today's
platform -- the same backend as the [Fawesome](../plugin.video.fawesome/) and
[iFood.tv](../plugin.video.ifoodtv/) add-ons -- so this version is built on
that shared code with Popcornflix's site id. Its version number (`2026.x`) is
higher than 7.0.0, so it updates over the old one.

## Features

- Sections: Home, Movies and TV shows, with their rows (paged)
- TV shows by season and episode; one-season shows open straight to episodes
- Search, with paging, and **My List** (watchlist, saved per device)
- Clear HLS through InputStream Adaptive; no DRM module needed
- Subtitles (English, and French or others where Popcornflix has them)
- Posters, fanart, plot, runtime, genres, cast, director and rating

## Skip intro and Next episode

**Skip intro** while a title's intro plays, and at the credits of an episode
a **Next episode** countdown with **Watch credits** -- from Popcornflix's own
intro and credits times, the same way as the Fawesome add-on (needs
`script.module.skipbuttons`, installed automatically). Episodes without a
credits time play the next episode when they end; turn this off with
*Autoplay next episode* in the settings. **Restart Kodi once after installing
or updating** so the background service starts.

## Known gaps

- **Ads:** the web player requests ads separately from the video (client-side
  VMAP). This add-on plays the programme stream only.
- **Region:** the service is US-centric; elsewhere the catalogue may differ.

## Reporting a problem

Run **Settings → Test connection** first. It checks the steps the add-on needs
(the site, a row, a title's details and its stream) and shows a short
report with counts and status codes only, no titles or addresses. Add that
report to the bug report. Kodi's log has the full errors: read it before you
share it.

## How it works

See [docs/recon.md](docs/recon.md). The cloud dev container cannot reach
popcornflix.com, so `.github/workflows/popcornflix-recon.yml` probes it from
GitHub's runners, and the endpoint checks
(`.github/workflows/endpoint-checks.yml`, via `tools/check_endpoints.py`) run
its spec, drive the add-on's own code against the live service and test the
Skip Buttons service offline, on every change and daily.

Not affiliated with or endorsed by Future Today Inc. or Popcornflix.
