# Fawesome for Kodi *(unofficial)*

Browse and play [Fawesome](https://fawesome.tv)'s free, on-demand movies and TV
shows in Kodi. There is no account or sign-up: Fawesome has none.

## Features

- Fawesome's own sections and rows: Home, Collections, Shows, Movies, En Español
  and Handpicked
- Genre lists and collections, shows by season, episodes
- Search, with paging
- Plays clear HLS through InputStream Adaptive (adaptive quality), with
  subtitles where Fawesome has them
- Posters, fanart, plot, year, runtime, genres, cast and director

## Live TV

**Live TV** on the home screen lists Fawesome's free live channels (about
190, the line-up its TV apps show), by genre; playing one shows what is on
now. With [IPTV Manager](https://github.com/add-ons/service.iptv.manager)
and PVR IPTV Simple Client installed, the channels and a two-day guide also
appear in Kodi's own TV guide (setting *Live TV*, on by default). The guide
is one request per channel, so its first refresh takes a little while.

## Skip intro and Next episode

Skip intro while a title's intro plays, and at the credits of an episode a
**Next episode** countdown with **Watch credits** -- from Fawesome's own
intro and credits times, the way its website does it (needs the
`script.module.skipbuttons` add-on, installed automatically). Episodes
without a credits time play the next episode when they end; turn this off
with *Autoplay next episode* in the settings. **Restart Kodi once after
installing or updating** so the background service starts.

## Known gaps

- **Ads:** Fawesome's web player requests ads separately from the video
  (client-side VMAP). This add-on plays the programme stream only.
- **Region:** Fawesome is US-centric; outside the US the catalogue may differ.

## Reporting a problem

Run **Settings → Test connection** first. It checks the steps the add-on needs
(the site, a row, a title's details and its stream, live TV and the guide) and shows a short
report with counts and status codes only, no titles or addresses. Add that
report to the bug report. Kodi's log has the full errors: read it before you
share it.

## How it works

Fawesome publishes no API. The add-on uses the calls the fawesome.tv web player
makes; see [docs/recon.md](docs/recon.md). A daily check on GitHub (`Fawesome` in
`.github/workflows/endpoint-checks.yml`) tests those calls and opens an issue
when one changes.

Development: the cloud dev container cannot reach fawesome.tv, so
`.github/workflows/fawesome-recon.yml` runs the recon scripts on GitHub's
runners, and the endpoint checks (`.github/workflows/endpoint-checks.yml`, via
`tools/check_endpoints.py`) run the spec, `tools/smoke_test.py` and the
offline Skip Buttons service test on every change and daily.

Not affiliated with or endorsed by Future Today Inc.
