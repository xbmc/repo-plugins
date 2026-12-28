"""What the add-on knows of where it runs, with Kodi's core module only (quickplay's fast path uses it)."""

import xbmc

ADDON_ID = "plugin.video.simplego"
# Kodi's Home window: its properties are shared by all of the add-on's processes.
HOME_WINDOW = 10000
# Home window property: the service is starting, the play service not serving yet (see service.py, quickplay.wait_for_service).
SERVICE_STARTING = "%s.playservice.starting" % ADDON_ID


def android():
    """Return whether Kodi runs on Android."""
    return xbmc.getCondVisibility("System.Platform.Android")


def untrusted_widevine():
    """Return whether Kodi runs off Android, where playing is not even tried.

    The licence server refuses the Widevine module InputStream Helper installs there (tried on
    Windows, macOS, Linux and the Raspberry Pi).
    """
    return not android()


def isa_ready():
    """Return whether Kodi runs on Android with InputStream Adaptive enabled.

    Widevine is then built in, so InputStream Helper has nothing to check.
    """
    return android() and xbmc.getCondVisibility("System.AddonIsEnabled(inputstream.adaptive)")
