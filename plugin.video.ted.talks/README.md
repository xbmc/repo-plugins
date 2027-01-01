# TED Talks for Kodi

TED talks in Kodi: the newest talks, every topic, TED's playlists, the speaker
directory and search. Talks play in HD through InputStream Adaptive, with
subtitles in every language TED has for them (often 40 or more), picked in
Kodi's subtitle menu. No account.

**This copy** (Breezyslasher/Kodi-Addons) is a rebuild of the Kodi-repository
add-on by moreginger and rwparris2 (5.0.0), under the same id so it updates
it. 5.0.0 scraped ted.com pages that no longer exist: no talk played, topics
and speakers were empty, and its "new talks" RSS feed is now TED's audio
podcast. This version reads the GraphQL API ted.com's own website uses. See
[docs/recon.md](docs/recon.md).

The endpoint checks (`.github/workflows/endpoint-checks.yml`) run
`tools/smoke_test.py` on every change and daily: it drives the add-on's own
router with Kodi stubbed through every menu, plays a talk and checks the
stream and its subtitle tracks.

## Reporting a problem

Run **Settings > Test connection** and add its report to the bug report. It
checks each step the add-on needs here and holds no private data; Kodi's log
has the details (read it before you share it). It asks first whether to
also play a talk for a few seconds, muted; nothing is saved by that play.

Not affiliated with or endorsed by TED Conferences LLC.
