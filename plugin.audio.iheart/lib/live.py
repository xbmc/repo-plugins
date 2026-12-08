"""The song on air, from the station's own stream, and its lyrics.

No Kodi imports, so tools/ can test it from plain Python.

iHeart's direct AAC stream (Shoutcast) sends the song as its stream title,
in step with the audio: the artist, then a set of fields --

    Olivia Dean - text="Man I Need" song_spot="M" ... TPID="344888326"
    amgArtworkURL="https://..." length="00:03:01" ...

song_spot "M" is music; station IDs, ads and DJ breaks are "T" (and others)
with TPID 0. Where the stream replaces the station's ads it may play songs
instead ("F"), titled 'title="...",artist="...",url="song_spot="F" ...'.
TPID is iHeart's track id, the one its lyrics are filed under.
Kodi shows that title as the player's title (and the part before " - " as
its artist, in Kodi versions that split it). Because the title changes when
the song starts playing, the player's clock at that moment is where the
song's lyric timestamps start.
"""

import base64
import json
import re

SONG = "iheart.song"          # home window property: the song on air (JSON)
SONG_SPOTS = ("M", "F")       # music: the station's, and songs played in place of its ads


def _field(text, key):
    m = re.search(r'\b%s="([^"]*)"' % key, text)
    return m.group(1).strip() if m else ""


def empty_image(url):
    """True for an image URL that leads to no image: iHeart's image service
    wrapping a bare host (its stream titles carry
    i.iheart.com/v3/url/<base64 of "http://content.iheart.com"> for songs
    without art, which the service answers with 400)."""
    if not url:
        return True
    m = re.search(r"i\.iheart\.com/v3/url/([A-Za-z0-9_=+/-]+)", url)
    if not m:
        return False
    code = m.group(1)
    try:
        target = base64.urlsafe_b64decode(code.replace("+", "-").replace("/", "_") + "=" * (-len(code) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return False
    return not re.match(r"https?://[^/]+/.", target)


def parse_icy(title, artist=""):
    """{key, tpid, title, artist, spot, art, length} from the player's raw
    title (and artist), or None when it is not an iHeart stream title.

    Two forms: 'Artist - text="Title" song_spot="M" ...' (the station's
    own songs and breaks), and 'title="Title",artist="ARTIST",url="song_spot=
    "F" ...' (songs the stream plays in place of the station's ads). Ad
    break markers ('- text="Spot Block End" ...') have no song_spot: a
    break."""
    if not title or ('song_spot="' not in title and 'text="' not in title):
        return None
    if 'text="' in title:
        head = title.split('text="', 1)[0].strip()
        if head.endswith("-"):
            head = head[:-1].strip()
        artist, text = head or artist, _field(title, "text")
    else:
        artist, text = _field(title, "artist") or artist, _field(title, "title")
    artist = (artist or "").strip()
    if artist.isupper():
        artist = artist.title()
    tpid = _field(title, "TPID")
    tpid = int(tpid) if tpid.isdigit() else 0
    spot = _field(title, "song_spot") or ("M" if tpid else "T")
    art = _field(title, "amgArtworkURL")
    if art.startswith("http") and not empty_image(art):
        art = re.sub(r"fit\(\d+,\s*\d+\)", "fit(600,600)", art)
    elif tpid and spot in SONG_SPOTS:
        art = "https://i.iheart.com/v3/catalog/track/%d?ops=fit(600,600)" % tpid
    else:
        art = ""
    return {"key": "%s|%s|%s|%s" % (tpid, spot, artist, text), "tpid": tpid, "title": text,
            "artist": artist, "spot": spot, "art": art, "length": _length(_field(title, "length"))}


def _length(text):
    parts = text.split(":")
    try:
        secs = 0
        for p in parts:
            secs = secs * 60 + int(p)
        return secs
    except ValueError:
        return 0


def plain_song(title, artist, history):
    """The song on air when the player shows a clean title (a Kodi that
    reads these stream titles itself): its track id from the station's
    recent songs (iHeart's track history), matched by title."""
    norm = lambda t: re.sub(r"[^a-z0-9]+", "", (t or "").lower())
    tpid = next((int(h["trackId"]) for h in history or [] if h.get("trackId") and norm(h.get("title")) == norm(title)), 0)
    return {"key": "%s|M|%s|%s" % (tpid, artist, title), "tpid": tpid, "title": title, "artist": artist,
            "spot": "M" if tpid else "T", "art": "https://i.iheart.com/v3/catalog/track/%d?ops=fit(600,600)" % tpid
            if tpid else "", "length": 0}


def is_song(song):
    return bool(song) and song.get("spot") in SONG_SPOTS and bool(song.get("tpid"))


def parse_lyrics(body):
    """[(seconds into the song or None, text)] from iHeart's lyricsBody:
    with timestamped=true a JSON list of {"text", "time": {"total"}}, else
    plain text."""
    if not body:
        return []
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, list):
        out = []
        for item in data:
            if not isinstance(item, dict):
                continue
            t = (item.get("time") or {}).get("total")
            out.append((float(t) if isinstance(t, (int, float)) else None, (item.get("text") or "").strip()))
        return out
    return [(None, line.strip()) for line in str(body).splitlines()]


def lyric_lines(parsed, start=None):
    """Lyrics View's lines. start: the player's clock when the song began;
    then each line is timed from it, else the lyrics are an unsynced sheet
    (the song was already playing when the station was tuned in)."""
    timed = start is not None and parsed and all(t is not None for t, _ in parsed)
    lines = []
    for t, text in parsed:
        if not timed:
            if text:
                lines.append({"start": None, "end": None, "text": text, "words": []})
            continue
        at = max(0.0, start + t)
        if lines and lines[-1]["end"] is None:
            lines[-1]["end"] = at        # an empty line (instrumental) ends the one before
        if text:
            lines.append({"start": at, "end": None, "text": text, "words": []})
    return lines
