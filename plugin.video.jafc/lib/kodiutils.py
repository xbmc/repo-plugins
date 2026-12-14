"""Small helpers around the Kodi Python API: settings, logging, the profile."""

import os

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs


def addon():
    """A fresh Addon handle each call (a module-level one outlives Kodi's
    clean-up check and logs a leak warning)."""
    return xbmcaddon.Addon()


ADDON_ID = addon().getAddonInfo("id")
ADDON_NAME = addon().getAddonInfo("name")


def log(message, level=xbmc.LOGINFO):
    xbmc.log("[%s] %s" % (ADDON_ID, message), level)


def log_error(message):
    log(message, xbmc.LOGERROR)


def get_setting(setting_id, default=""):
    try:
        value = addon().getSetting(setting_id)
        return value if value else default
    except Exception:  # noqa: BLE001
        return default


def get_setting_bool(setting_id, default=False):
    return str(get_setting(setting_id, "true" if default else "false")).lower() == "true"


def localize(string_id):
    return addon().getLocalizedString(string_id)


def notify(message, heading=None, icon=xbmcgui.NOTIFICATION_INFO, time_ms=5000):
    xbmcgui.Dialog().notification(heading or ADDON_NAME, message, icon, time_ms)


def input_text(heading):
    return xbmcgui.Dialog().input(heading, type=xbmcgui.INPUT_ALPHANUM) or None


def profile_dir():
    path = xbmcvfs.translatePath(addon().getAddonInfo("profile"))
    if not os.path.exists(path):
        os.makedirs(path)
    return path
