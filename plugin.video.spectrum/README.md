# Spectrum TV for Kodi *(experimental)*

Live channels and On Demand from your own Spectrum TV subscription.
Unofficial: not made or supported by Spectrum or Charter.

- **Live TV:** the channels Spectrum includes for your account and where you
  are, with what is on now and next. Also your favourite channels, what is
  trending, and the day's games on your channels. Context menu: Schedule, add
  to or remove from favourites.
- **On Demand:** Featured, TV Shows, Movies, Kids, Networks and Spectrum
  Originals. Rentals are left out; titles your plan does not include are greyed.
  Context menu: watchlist, trailer, similar titles, cast and crew.
- **Recordings**, when your plan has Cloud DVR: what is recorded, by series, with
  resume points, and what is scheduled. Recording, and deleting recordings, is
  done in Spectrum's own apps. Made from Spectrum's own web code and not tried
  with a real recording yet: reports are welcome.
- **Continue Watching** and **Watchlist**, the same as in Spectrum's apps.
- **Search** for channels, series, movies and people.
- **IPTV Manager and IPTV Merge:** your channels (or only the favourites) and a
  day of guide in Kodi's TV section.

Favourites, the watchlist and resume points are changed on your Spectrum
account. Resume points can be turned off in Settings > Playback.

**Parental controls** work as on Spectrum's website: when the account has a PIN,
blocked channels, titles and ratings ask for it each time. A channel is checked
when it starts, not again when the next programme begins. The PIN and what is
blocked are set on Spectrum's site.

Not there: rentals, and making or deleting recordings.

## Signing in

Choose **Sign in to Spectrum**:

- **Username and password** — type your Spectrum username (or email) and
  password. Sign-in uses Spectrum's living-room TV client, so it works away
  from home with no browser or captcha. The password is only used for that
  sign-in: it is never stored or logged; only the OAuth tokens are kept.
- **Automatic** — no password, on the account's own Spectrum home internet.
  Away from home, use your username and password.

Once signed in, the add-on keeps itself signed in by renewing the OAuth token,
which works from anywhere. You would sign in again only if the session is ended (for example by signing in elsewhere, or
if the box is offline long enough for the refresh token to expire).

## Reporting a problem

Settings > **Test connection** makes a report without private data.

## Checks

`tools/smoke_test.py` runs the add-on with made-up answers, no account needed.
What is known of the service: [docs/recon.md](docs/recon.md).
