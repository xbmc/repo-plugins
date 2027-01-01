"""The song on air as the lyrics need it, and its lyrics.

TuneIn has no lyrics, and names the song for only some stations; most music
streams name it themselves (their ICY line, "Artist - Title"), and that line
changes as the song starts. The service keeps the song in the home window
property SONG: {key, title, artist, image, t0}; t0 is the player's clock when
the song started, None when that is not known (the song already playing at
tune-in, or one only TuneIn named).

The words are from LRCLIB (lrclib.net), a free lyrics database that needs no
account, by title and artist; most are timed line by line.
"""

import re
from collections import Counter

import requests

SONG = "tunein.song"                 # home window property, set by the service
HANDLER = "lyricsview.handler"       # Lyrics View runs the add-on named here
LRCLIB = "https://lrclib.net/api/search"
UA = "TuneIn Radio (Kodi add-on plugin.audio.tunein)"


def norm(text):
    return re.sub(r"[\W_]+", " ", (text or "").lower()).strip()


def plain_title(title):
    """The title without (feat. ...), [Remastered] and the like."""
    return re.sub(r"\s*[(\[][^)\]]*[)\]]|\s+(?:feat|ft)\.?\s.*$", "", title, flags=re.I).strip() or title


def first_artist(artist):
    return re.split(r"\s*(?:,|;|/|&|\s(?:x|feat\.?|ft\.?|featuring|with|vs\.?)\s)\s*", artist, flags=re.I)[0] or artist


def parse_line(line, artist="", station=""):
    """(artist, title) from a stream's song line, or None when it names no
    song (the station's name, a slogan)."""
    line, artist = (line or "").strip(), (artist or "").strip()
    if not line or norm(line) == norm(station):
        return None
    if " - " in line:
        a, t = [x.strip() for x in line.split(" - ", 1)]
    elif artist and norm(artist) not in (norm(station), norm(line)):
        a, t = artist, line
    elif " by " in line:
        t, a = [x.strip() for x in line.rsplit(" by ", 1)]
    else:
        return None
    if not norm(a) or not norm(t) or norm(station) in (norm(a), norm(t)):
        return None
    return a, t


def same_song(a, b):
    """Whether two titles are the same song's ("Friday" and "Friday (Edit)")."""
    a, b = norm(plain_title(a)), norm(plain_title(b))
    return bool(a) and a == b


def on_air(line_song, line_t0, info, line=""):
    """The SONG value: the stream's own line when it names a song (it is in
    step with the sound; TuneIn can lag), with TuneIn's spelling and cover
    when that is the same song; else the song TuneIn names, not timed."""
    known = info if info.get("artist") else {}
    if line_song:
        artist, title = line_song
        image = ""
        if known and same_song(known["title"], title):
            artist, title, image = known["artist"], known["title"], known.get("image") or ""
        return {"key": line or "%s - %s" % line_song, "artist": artist, "title": title, "image": image,
                "t0": line_t0}
    if known:
        return {"key": "%s - %s" % (known["artist"], known["title"]), "artist": known["artist"],
                "title": known["title"], "image": known.get("image") or "", "t0": None}
    return {}


def _search(title, artist):
    r = requests.get(LRCLIB, params={"track_name": title, "artist_name": artist},
                     headers={"User-Agent": UA}, timeout=12)
    r.raise_for_status()
    found = r.json()
    want, who = norm(plain_title(title)), norm(first_artist(artist))
    return [h for h in found if isinstance(h, dict) and norm(plain_title(h.get("trackName") or "")) == want
            and who in norm(h.get("artistName")) and not h.get("instrumental")]


def pick(found, title=""):
    """The lyrics text of the best answer. Radio does not say how long the
    song is, so the length most answers share is taken: the usual version,
    not a remix or a live one. An answer with the very same title goes
    before others."""
    exact = [h for h in found if norm(h.get("trackName")) == norm(title)]
    for group in (exact, found):
        timed = [h for h in group if h.get("syncedLyrics")]
        if timed:
            length = Counter(round(h.get("duration") or 0) for h in timed).most_common(1)[0][0]
            return next(h for h in timed if round(h.get("duration") or 0) == length)["syncedLyrics"]
    return next((h["plainLyrics"] for h in found if h.get("plainLyrics")), "")


def find(title, artist):
    """The lyrics of a song (LRC when timed, else plain text), or ''."""
    found = _search(title, artist)
    if not found:
        short = (plain_title(title), first_artist(artist))
        if short != (title, artist):
            found = _search(*short)
    return pick(found, title)


def timed(lines, start):
    """Lyrics View's lines moved to the player's clock (start: when the song
    began), or without times when that is not known."""
    if start is None or any(l["start"] is None for l in lines):
        return [dict(l, start=None, end=None, words=[]) for l in lines]

    def at(t):
        return None if t is None else max(0.0, start + t)
    return [dict(l, start=at(l["start"]), end=at(l["end"]),
                 words=[(at(a), at(b), w) for a, b, w in l["words"]]) for l in lines]
