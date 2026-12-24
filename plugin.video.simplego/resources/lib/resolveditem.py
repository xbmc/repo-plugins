"""The ListItem Kodi plays, built from a stream's spec (see stream.playitem.spec), or none.

Imports only Kodi's modules and the standard-library guidedata: quickplay builds it on the
fast channel-switch path.
"""

import xbmcgui
import xbmcplugin

from resources.lib.data import guidedata


def resolve_nothing(handle):
    """Tell Kodi that this plugin call plays nothing, so it does not wait for a stream."""
    xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))


def list_item(item_spec):
    """Build the ListItem a spec (see stream.playitem.spec) describes."""
    li = xbmcgui.ListItem(path=item_spec["path"], offscreen=True)
    li.setMimeType(item_spec["mimetype"])
    li.setContentLookup(False)
    for key, value in item_spec["properties"].items():
        li.setProperty(key, value)
    if item_spec.get("details"):
        _describe(li, item_spec["details"])
    if item_spec.get("resume"):
        # Kodi starts there itself (a resume point needs its total time to count).
        li.getVideoInfoTag().setResumePoint(*item_spec["resume"])
    if item_spec.get("logo"):
        # Kodi's playback info shows poster, else tvshow.poster, else icon; a resolved item's art is
        # added to its row's. Live: the logo, not the row's 2:3 poster. Watched back: its 16:9 picture.
        logo = item_spec["logo"]
        live = item_spec.get("live", not item_spec.get("details"))
        li.setArt({"icon": logo, "poster": logo} if live else {"icon": logo})
    return li


def _describe(li, details):
    """Put a programme's guide details (see guidedata.details) on the item Kodi plays."""
    tag = li.getVideoInfoTag()
    if details["episode"]:
        tag.setTvShowTitle(details["title"])
        tag.setTitle(details["episode"])
    else:
        tag.setTitle(details["title"])
    tag.setPlot(details["plot"])
    tag.setGenres(details["genres"])
    tag.setMediaType(guidedata.media_type(details["type"], bool(details["episode"] or details.get("season"))))
    if details.get("year"):
        tag.setYear(details["year"])
    if details.get("season"):
        tag.setSeason(details["season"])
        tag.setEpisode(details["number"])
    # The 16:9 picture as poster too: the playback info shows the poster.
    art = {"thumb": details["image"], "fanart": details["image"], "poster": details["image"]}
    li.setArt({k: v for k, v in art.items() if v})
