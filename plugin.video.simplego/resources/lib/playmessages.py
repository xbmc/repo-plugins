"""What the user is told when nothing plays, by the provider error's kind (the fast play path's and the plugin's).

Kodi's modules only: the fast play path (quickplay) imports it.
"""

from urllib.parse import urlencode

import xbmc
import xbmcaddon
import xbmcgui

# Error kinds told no more: the PIN dialog has said why, or the user cancelled a question.
SILENT = ("parental", "cancelled")
# Error kinds told in Kodi's own words (see tell_unplayable): a video that cannot play.
KODI_WORDED = ("unplayable",)
# The message string id of each error kind with one of its own.
ERRORS = {
    "auth": 30010,
    "client": 30272,
    "geo": 30011,
    "subscription": 30139,
    "restart": 30141,
    "archive": 30142,
    "expired": 30259,
    "licence": 30012,
}


def tell_unplayable(title=None):
    """Say a video cannot play here in Kodi's own words: "Playback failed", "<title> can't be played." (its TV's).

    :param title: what was to play; None if unknown (Kodi's "One or more items failed to play" then)
    """
    text = xbmc.getLocalizedString(19035).format(title) if title else xbmc.getLocalizedString(16027)
    xbmcgui.Dialog().ok(xbmc.getLocalizedString(16026), text)


def offer_instead(base, why, offer):
    """Say why nothing plays and offer what is left: the programme onto the favourites, or its row off Continue watching.

    :param base: the plugin's address (its actions do it, see views.programmes and views.continuing)
    :param why: the message (an airing no longer watched back)
    :param offer: {"id", "kind", "title", "next"} or {"mark"} (see watchoffer)
    """
    addon = xbmcaddon.Addon()
    if "mark" in offer:
        question = addon.getLocalizedString(30264)
        action = {"action": "continue_remove", "mark": offer["mark"]}
    else:
        question = addon.getLocalizedString(30260) % (offer["next"], offer["title"])
        action = {"action": "watch", "id": offer["id"], "kind": offer["kind"], "on": 1}
    # Kodi's own Yes/No: "Add to favourite programmes" did not fit the button.
    if xbmcgui.Dialog().yesno(addon.getAddonInfo("name"), "%s[CR][CR]%s" % (why, question)):
        xbmc.executebuiltin("RunPlugin(%s?%s)" % (base, urlencode(action)))
