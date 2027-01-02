# Shout! TV for Kodi *(unofficial)*

Shout! TV (formerly Shout! Factory TV) in Kodi: cult films, classic TV and its
live channels. Most of it plays without an account; a free one adds the rest.

## Why this replaces the Kodi-repository version

The Shout! Factory TV add-on in the official Kodi repository
(`plugin.video.shoutfactorytv` 4.0.1, by t1m) no longer works:

- **It crashes on start** on Kodi 20+: it calls `HTMLParser().unescape`,
  which was removed in Python 3.9.
- **Its sources are gone:** shoutfactorytv.com now redirects to
  watch.shout-tv.com, a new app on Endeavor's DICE platform, and the pages
  and Zype streams it scraped no longer exist.

This version is rebuilt on the API the new web app uses. Its version
(`2027.x`) is higher than 4.0.1, so it updates over the old one. See
[docs/recon.md](docs/recon.md).

## Features

- **No account needed** for most films, episodes and channels. A title that
  needs one offers the login
- **Browse** the home rows, film and TV genres, shows by season, with paging
- **Browse all:** every film and episode or show, A-Z or newest first, and
  film collections
- **Search** everything, films and episodes, shows, or live channels
- **Live channels** with Now/Next, and in Kodi's TV guide through
  [IPTV Manager](https://github.com/add-ons/service.iptv.manager) (48-hour guide)
- **Playback:** clear HLS through InputStream Adaptive with subtitles; no DRM
  module needed
- **Resume** from your Shout! TV position (partly-watched marker in lists,
  resume offer on play)
- **Progress sync:** what you watch in Kodi updates your position on the
  website and apps (every 30 s, and when you stop)
- **History:** your full watch history (Continue Watching)
- **My List:** your Shout! TV lists, with Add to / Remove from My List in
  context menus, and New list / Rename list / Delete list
- **Favourites:** Shout! TV's own, for films, episodes and live channels
- **Autoplay** the next episode, into the next season too
- Premium-only titles are hidden (a setting shows them, marked)

Resume, progress sync, History, My List and Favourites need an account.

## Setup

None: open the add-on and play. For the titles and features that need a free
account, sign up at watch.shout-tv.com, then choose Login and sign in with a
code (enter it at watch.shout-tv.com/tv-login on a phone or computer) or
with the email and password. A paid account works too.

## Settings

| Setting | Default | What it does |
|---|---|---|
| Login | | With email and password, a device code, or a QR code to scan (neither code keeps a password) |
| Show my plan | | Which Shout! TV plan your account has |
| Logout | | Back to watching without an account |
| Play through InputStream Adaptive | on | Off plays the HLS with Kodi's own player |
| Autoplay the next episode | on | Queues the next episode when one starts |
| Sync watch progress to Shout! TV | on | Reports your position while playing |
| Show premium-only titles | off | Lists paid-tier titles, marked Premium |
| IPTV Manager | on | Live channels and guide in Kodi's TV section |
| Debug logging | off | More detail in the Kodi log |

## Reporting a problem
Run **Settings → Account → Test connection** and add its report to the bug report. It checks
the service and search, your sign-in (or guest access), the home rows, one show's seasons and one stream
address, the live channels and the guide, without playing anything or changing your lists.
The report holds no titles, names or e-mail; Kodi's log has the full errors (check it before
sharing).

## Known gaps

- **No skip markers:** Shout! TV's catalogue has none to offer.
- **Ads are not played.**

## How it is tested

The endpoint checks (`.github/workflows/endpoint-checks.yml`) run
`tools/smoke_test.py` on GitHub's runners on every change and daily (only
this add-on's job is given its secrets). It first goes through the add-on as
a guest (the only part that runs without the secrets), then signs in with the owner's
test account (Actions secrets `SHOUT_EMAIL` / `SHOUT_PASSWORD`) and drives the
add-on's own router with Kodi stubbed: rows, genres, a show's seasons and
episodes, playback (checking the playlist and its segments), autoplay,
search, history, a My List add/remove round trip, list create/rename/delete,
live channels and the IPTV Manager channels and guide. The progress-sync
check is opt-in (`SHOUT_TEST_HEARTBEAT=1`): Shout! TV's firewall starts
refusing GitHub's runners after heartbeat traffic from them.

Not affiliated with or endorsed by Shout! Studios or Endeavor Streaming.
