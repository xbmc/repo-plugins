"""Caption tracks, handed to Kodi as WebVTT files.

What YouTube TV sends, measured signed in across eight films and four
episodes (2026-12-07, tools/api_survey.py): every one carries
``captions.playerCaptionsTracklistRenderer.captionTracks``, usually the same
English captions twice -- ``CC1`` and ``DTVCC1``, the two broadcast caption
standards -- and on some a second language on ``CC3``/``DTVCC3``. Each track
has a ``baseUrl`` on the caption service; asked with ``fmt=vtt`` it answers
``200 text/vtt`` starting ``WEBVTT``, two to four thousand cues for a film,
and needs no signed-in header. All tracks arrive with
``captionsInitialState: CAPTIONS_INITIAL_STATE_OFF_RECOMMENDED``. Live
channels carried no ``captions`` key at all.

So: one track per language -- the first YouTube lists, which is the one its
own ``defaultCaptionTrackIndex`` points at -- fetched as WebVTT, which Kodi
reads natively from Kodi 20, saved as ``<video>.<language>.vtt`` so Kodi
names the language from the file, and attached with setSubtitles. Whether
they show is left to Kodi's own subtitle setting, as YouTube leaves them off.

Never in the way of playback: a track that cannot be fetched is logged and
skipped, and a title plays with whatever subtitles could be had, or none.
"""

import os
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from . import api, kodiutils

FOLDER = "subtitles"
TIMEOUT = 15
# A cap, not a choice: the most seen is two languages.
MAX_LANGUAGES = 4


def tracks(player_response):
    renderer = ((player_response.get("captions") or {})
                .get("playerCaptionsTracklistRenderer") or {})
    return renderer.get("captionTracks") or []


def choose(caption_tracks):
    """One track per language, the first YouTube lists for each."""
    chosen, seen = [], set()
    for track in caption_tracks:
        language = re.sub(r"[^A-Za-z-]", "",
                          track.get("languageCode") or "")[:12]
        if not language or not track.get("baseUrl") or language in seen:
            continue
        seen.add(language)
        chosen.append((language, track))
    return chosen[:MAX_LANGUAGES]


def vtt_url(base):
    if base.startswith("/"):
        base = api.ORIGIN + base
    parts = urlparse(base)
    query = dict(parse_qsl(parts.query))
    query["fmt"] = "vtt"
    return urlunparse(parts._replace(query=urlencode(query)))


def _folder():
    where = os.path.join(kodiutils.profile_dir(), FOLDER)
    if not os.path.isdir(where):
        os.makedirs(where)
    # Only the playing title's files are needed; the last title's go.
    for name in os.listdir(where):
        if name.endswith(".vtt"):
            try:
                os.remove(os.path.join(where, name))
            except OSError:
                pass
    return where


def fetch(player_response, session=None):
    """Paths of WebVTT files for this title's caption tracks, or []."""
    if not kodiutils.get_setting_bool("subtitles", True):
        return []
    chosen = choose(tracks(player_response))
    if not chosen:
        return []
    video_id = ((player_response.get("videoDetails") or {})
                .get("videoId") or "title")
    stem = re.sub(r"[^\w-]", "_", video_id)
    if session is None:
        import requests
        session = requests.Session()
    where = _folder()
    paths, said = [], []
    for language, track in chosen:
        try:
            reply = session.get(vtt_url(track["baseUrl"]), timeout=TIMEOUT,
                                headers={"User-Agent": api.UA,
                                         "Origin": api.ORIGIN})
        except Exception as exc:  # noqa: BLE001
            said.append("%s: %s" % (language, type(exc).__name__))
            continue
        body = reply.content or b""
        if reply.status_code != 200 or not body.lstrip(b"\xef\xbb\xbf \r\n").startswith(b"WEBVTT"):
            said.append("%s: HTTP %d, %d bytes, not WebVTT"
                        % (language, reply.status_code, len(body)))
            continue
        path = os.path.join(where, "%s.%s.vtt" % (stem, language))
        with open(path, "wb") as handle:
            handle.write(body)
        paths.append(path)
        said.append("%s: %d cues (%s)" % (language, body.count(b"-->"),
                                          track.get("trackName") or "unnamed"))
    kodiutils.log("subtitles: %d caption track(s) offered, %d language(s) "
                  "attached -- %s" % (len(tracks(player_response)), len(paths),
                                      "; ".join(said)))
    return paths
