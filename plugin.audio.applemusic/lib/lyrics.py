"""Apple Music's lyrics, shown with script.module.lyricsview.

Apple serves two TTML files per song (the catalogue song's "lyrics" and
"syllable-lyrics" relationships): line-timed and word-timed. Reading them
and the lyrics view itself live in the shared module, so other add-ons can
use the view too; fetching them from Apple stays in this add-on (api.py).
"""

from lyricsview import parse_ttml as parse, show, to_lrc


def convert(ttml):
    """(lyrics text for the song's info tag, plain text, synced?)."""
    return to_lrc(parse(ttml))
