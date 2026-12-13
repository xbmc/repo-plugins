"""Keeps the files IPTV Simple reads (radiofrance.m3u, radiofrance.xml) up to date, when the user asked for it."""
import time

import xbmc
import xbmcaddon

STARTUP_DELAY = 60   # seconds: don't compete with Kodi's own start
CHECK_EVERY = 60     # seconds between looks at the settings


def due(now, last_update, interval_hours):
    """Whether an update is due (never done, or older than the interval)."""
    return last_update is None or now - last_update >= max(1, interval_hours) * 3600


def run():
    monitor = xbmc.Monitor()
    if monitor.waitForAbort(STARTUP_DELAY):
        return
    import default  # only now: a Kodi session that never uses the PVR files pays nothing at start

    last_update = None
    while not monitor.abortRequested():
        addon = xbmcaddon.Addon()  # a fresh object sees the settings the user just changed
        if addon.getSettingBool("iptv_enabled") and due(time.time(), last_update, addon.getSettingInt("iptv_interval_hours")):
            default.update_pvr_files()
            last_update = time.time()
        elif not addon.getSettingBool("iptv_enabled"):
            last_update = None  # switched off: updating again as soon as it is switched on
        if monitor.waitForAbort(CHECK_EVERY):
            break


if __name__ == "__main__":
    run()
