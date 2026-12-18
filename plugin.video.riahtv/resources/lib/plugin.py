# SPDX-License-Identifier: MIT
"""Riah TV for Kodi: list the live channel and what's on now, and play it."""

from urllib.parse import parse_qsl, urlencode

import xbmcaddon
import xbmcgui
import xbmcplugin

from resources.lib import guide

STREAM_URL = "https://tv.riahstudio.com/live.m3u8"
HLS_MIME = "application/vnd.apple.mpegurl"

ADDON = xbmcaddon.Addon()
ICON = ADDON.getAddonInfo("icon")


def text(string_id):
    return ADDON.getLocalizedString(string_id)


def live_item(label, plot):
    item = xbmcgui.ListItem(label=label, offscreen=True)
    item.setArt({"icon": ICON, "thumb": ICON, "poster": ICON})
    item.setProperty("IsPlayable", "true")
    tag = item.getVideoInfoTag()
    tag.setMediaType("video")
    tag.setTitle(label)
    tag.setPlot(plot)
    return item


def list_root(base_url, handle):
    about = text(30001)
    play_url = base_url + "?" + urlencode({"action": "play"})
    items = [(play_url, live_item(text(30000), about), False)]

    # Optional "what's on now" line. Any guide problem leaves just the live item.
    on_now, up_next = guide.fetch_now_and_next()
    if on_now:
        plot_lines = [on_now["desc"]] if on_now["desc"] else []
        if up_next:
            plot_lines.append(text(30003) % up_next["label"])
        plot_lines.append(about)
        label = text(30002) % on_now["label"]
        items.append((play_url, live_item(label, "\n".join(plot_lines)), False))

    xbmcplugin.addDirectoryItems(handle, items, len(items))
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def play(handle):
    item = xbmcgui.ListItem(path=STREAM_URL, offscreen=True)
    item.setMimeType(HLS_MIME)
    item.setContentLookup(False)
    item.setArt({"icon": ICON, "thumb": ICON})
    xbmcplugin.setResolvedUrl(handle, True, item)


def run(argv):
    base_url, handle, paramstring = argv[0], int(argv[1]), argv[2]
    params = dict(parse_qsl(paramstring.lstrip("?")))
    if params.get("action") == "play":
        play(handle)
    else:
        list_root(base_url, handle)
