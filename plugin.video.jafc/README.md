# Japanese Animated Film Classics for Kodi

64 Japanese animated films from 1917 to 1941, digitally restored by the
National Film Archive of Japan ([animation.filmarchives.jp](https://animation.filmarchives.jp/en/)):
the oldest surviving Japanese animation, fables, musicals, period dramas, and
cutout, silhouette and cel animation by Yasuji Murata, Noburo Ofuji, Sanae
Yamamoto, Shigeji Ogino, Mitsuyo Seo, Kenzo Masaoka, Junichi Kouchi and others.

- All films (oldest first), films with sound, silent films
- Genres, characters, types of motion, techniques -- the site's own categories
- Experts' choice: critics, curators and animators each pick three films, with
  their reasons
- Search
- Films play in HD (plain HLS, up to 1080p; no InputStream add-on needed), with
  English subtitles where the archive has them (a setting), or the Japanese
  original from the context menu
- Film details: Japanese title, year, director, studio, length, description

**This copy** (Breezyslasher/Kodi-Addons) revives the add-on by Fraser Chapman
(1.1.0, MIT, [FraserChapman/plugin.video.jafc](https://github.com/FraserChapman/plugin.video.jafc)),
under the same id so it updates it. 1.1.0 is Python 2 only, so it no longer
installs on Kodi 19 and later, and it built each film's video address from the
film's id, which is not always the name the archive uses. This version reads
the site's own JSON where it has it, with no extra modules, and asks each
film's player page which video it plays.

## How it works

The archive publishes no API, but its site (CakePHP) answers its own pages as
JSON when asked for JSON (`Accept: application/json`,
`X-Requested-With: XMLHttpRequest`). The add-on reads that where it can, and
the HTML only where the JSON lacks something:

| What | Source |
|---|---|
| Films: all, sound/silent, search -- each film's full record (English and Japanese titles, year, credits, studio, length, sound, colour, whether there is an English-subtitled version, story, notes, intertitles) | JSON `/en/works?orderby=year_asc&sound=&num=50&page=&keyword=` |
| One film | JSON `/en/works/view/<id>` |
| Category lists (with pictures and counts) | JSON `/en/categories/{stories,characters,motions,techniques}` |
| A category's films | HTML `/en/categories/<kind>/<id>?page=` (its JSON is only the category list) |
| Experts' choice | HTML `/en/works-favorites.html`, `/en/works-favorite-NN-N.html` (static pages) |
| A film's video | HTML `/en/works/playen/<id>` names the file: `h10.cs.nii.ac.jp/stream/nfc/<file>/hls/auto/master.m3u8` |

Files are usually `<id>_en` (English subtitles) and `<id>_jp` (the original);
7 films have only the original, and two have other names. The catalogue is
kept for a day (64 films, two requests): category and expert pages name only
the films, and playing a film needs only its player page.

The endpoint checks (`.github/workflows/endpoint-checks.yml`) run
`tools/smoke_test.py` on every change and daily: it drives the add-on's own
router with Kodi stubbed through every menu and plays films, including the
ones with unusual video names, checking the stream's segments download.

## Reporting a problem

Run **Settings > Test connection** and add its report to the bug report. It
checks each step the add-on needs here and holds no private data; Kodi's log
has the details (read it before you share it). It asks first whether to
also play a film for a few seconds, muted; nothing is saved by that play.

Not affiliated with the National Film Archive of Japan.
