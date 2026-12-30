# Copyright 2026 Mohamed El Morabity
"""Kodi listings of the france.tv add-on."""

from __future__ import annotations

import sys
from urllib.parse import parse_qsl, urlencode

import xbmcplugin
from inputstreamhelper import Helper
from xbmcaddon import Addon
from xbmcgui import Dialog, ListItem

from resources.lib import log
from resources.lib.api import ApiError, Client, UnavailableError

# The navigation bar of the mobile app, which the API does not give
_MENU = {
    30001: {"path": "apps/page/_"},
    30002: {"path": "generic/directs"},
    30003: {"path": "apps/channels"},
    30004: {"path": "generic/categories"},
    30005: {"action": "search"},
}


def list_items(
    handle: int, items: list[tuple[dict[str, str], ListItem]]
) -> None:
    """List items, with what they open in their URLs."""
    xbmcplugin.setContent(handle, "videos")
    # Show the title on the left and the program on the right
    xbmcplugin.addSortMethod(
        handle,
        xbmcplugin.SORT_METHOD_UNSORTED,
        labelMask="%L",
        label2Mask="%Z",
    )

    for target, item in items:
        if "video" in target:
            item.setProperty("IsPlayable", "true")

        xbmcplugin.addDirectoryItem(
            handle,
            f"{sys.argv[0]}?{urlencode(target)}",
            item,
            isFolder="video" not in target,
        )

    xbmcplugin.endOfDirectory(handle)


def play_video(handle: int, video_id: str) -> None:
    """Play a video or a live."""
    item = Client().get_stream(video_id)

    # Few videos are protected: do not require Widevine for the others
    drm = item.getProperty("inputstream.adaptive.drm_legacy")
    is_protected = drm.startswith("com.widevine.alpha")
    # "mpd" also suits HLS: the helper checks the same add-on for both
    helper = Helper("mpd", drm="widevine" if is_protected else None)
    # Otherwise, the helper has already told the user what is missing
    is_ready = helper.check_inputstream()

    xbmcplugin.setResolvedUrl(handle, succeeded=is_ready, listitem=item)


def serve(handle: int, params: dict[str, str]) -> None:
    """Play a video, or list a page, the results of a search or the menu."""
    addon = Addon()

    if "video" in params:
        play_video(handle, params["video"])
    elif "path" in params:
        list_items(handle, Client().get_items(**params))
    elif "action" in params:
        text = Dialog().input(addon.getLocalizedString(30005))
        if text:
            list_items(handle, Client().search(text))
        else:
            xbmcplugin.endOfDirectory(handle, succeeded=False)
    else:
        list_items(
            handle,
            [
                (
                    target,
                    ListItem(addon.getLocalizedString(label), offscreen=True),
                )
                for label, target in _MENU.items()
            ],
        )


def main() -> None:
    """Serve the request of Kodi."""
    handle = int(sys.argv[1])
    params = dict(parse_qsl(sys.argv[2].lstrip("?")))

    # Open the favorites saved with version 2 of the add-on
    if params.get("mode") == "watch":
        params = {"video": params["id"]}
    elif params.get("path") == "generic/channels":
        params = {"path": "apps/channels"}
    elif params.get("mode") == "collection":
        params = {"path": params["path"]}

    try:
        serve(handle, params)
    except ApiError as error:
        log.debug(f"Request failed: {error!r}")
        addon = Addon()
        message = addon.getLocalizedString(30006)
        if isinstance(error, UnavailableError):
            message = str(error)
        Dialog().ok(addon.getAddonInfo("name"), message)
        xbmcplugin.endOfDirectory(handle, succeeded=False)
