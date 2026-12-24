"""Kodi TV: when and how the playlist and guide are exported, and the settings' TV menu rows.

iptvfiles.py writes the files, fileserver serves them to IPTV Simple.
"""

import os
import time
from urllib.parse import urlencode

import xbmc

from resources.lib import kodiutil
from resources.lib import parental
from resources.lib.data import channellist
from resources.lib.data import onair
from resources.lib.tv import fileserver
from resources.lib.tv import iptvfiles
from resources.lib.tv import tvfiles
from resources.lib.util import homelock
from resources.lib.util import localtime

IPTV_SIMPLE = "pvr.iptvsimple"

# The most days the provider's guide API serves (verified 2026-10-27).
GUIDE_MAX_PAST = 7
GUIDE_MAX_AHEAD = 13

# Only these settings change the Kodi TV files; others need no export.
SETTINGS = ("pvr_port", "info_movie", "info_series", "info_other", "colours")

# Home window property: when the running export started; how long a second one waits,
# and when a mark counts as a crashed export's leftover.
EXPORT_PROPERTY = "%s.exporting" % kodiutil.ADDON_ID
EXPORT_WAIT = 300
EXPORT_STALE = 900

# Home window property: the settings fingerprint the last (or running) export is for.
EXPORTED_PROPERTY = "%s.exported" % kodiutil.ADDON_ID


def guide_days():
    """Return (days back, days ahead) to fetch: Kodi's guide "days to display", capped at the provider's."""
    past = _int(kodiutil.kodi_setting("epg.pastdaystodisplay"), 1)
    ahead = _int(kodiutil.kodi_setting("epg.futuredaystodisplay"), 3)
    return max(0, min(past, GUIDE_MAX_PAST)), max(1, min(ahead, GUIDE_MAX_AHEAD))


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def show_guide_days(days=None):
    """Update the settings' read-only "Days" row: where the numbers come from."""
    kodiutil.set_setting("epg_days_info", kodiutil.string(30133) % (days or guide_days()))


def refresh_hours():
    """Return how often the service fetches channels and guide from the provider, in hours; 0: never by itself."""
    return kodiutil.addon().getSettingInt("pvr_interval")


def in_use():
    """Return whether IPTV Simple asked for our playlist since Kodi started: only then is there anything to export."""
    return fileserver.last_read() > 0


def files_written():
    """Return whether an export wrote every file IPTV Simple reads, the playlist naming the guide's address."""
    return iptvfiles.written(os.path.join(kodiutil.PROFILE, tvfiles.OUT_DIR), guide_url())


def guide_url():
    """Return where IPTV Simple reads the guide: the file server's address, named in the playlist."""
    return fileserver.address(fileserver.setting_port(), tvfiles.GUIDE)


def show_state(port):
    """Write on the settings' TV menu rows where IPTV Simple reads the files, and when it last did.

    :param port: the port the files are served on; None: the one asked for is taken
    """
    s = kodiutil.string
    read = fileserver.last_read()
    if port is None:
        state = s(30277) % fileserver.setting_port()
    elif read:
        state = s(30275) % localtime.local_clock(read)
    else:
        state = s(30276)
    kodiutil.set_setting("tv_menu", state)
    shown = port or fileserver.setting_port()
    kodiutil.set_setting("pvr_playlist_url", fileserver.address(shown, tvfiles.PLAYLIST))
    kodiutil.set_setting("pvr_genres_url", fileserver.address(shown, tvfiles.GENRE_MAP))


def settings_fingerprint(days=None):
    """Return everything an export's files depend on besides the provider's data: when it changes, export again."""
    addon = kodiutil.addon()
    return tuple(addon.getSetting(key) for key in SETTINGS) + (days or guide_days()) + tuple(sorted(parental.settings().items()))


def wants_export(fingerprint, last):
    """Return whether settings with this fingerprint need an export, `last` being the one exported for before.

    An export another process ran meanwhile (the refresh button) counts.
    """
    return fingerprint != last and repr(fingerprint) != kodiutil.home().getProperty(EXPORTED_PROPERTY)


def export(client, progress=None, pause=None):
    """Rewrite the IPTV Simple playlist and guide.

    IPTV Simple reads them again on its own schedule (the source's refresh setting).

    One export at a time across Kodi's add-on processes; a second one waits.

    :param progress: see iptvfiles.export, plus the stages "wait" and "channels"
    :param pause: see iptvfiles.export
    """
    report = progress or (lambda stage, done=0, total=0: None)
    home = kodiutil.home()
    monitor = xbmc.Monitor()
    lock = homelock.HomeLock(home, EXPORT_PROPERTY, EXPORT_STALE)
    waited = time.time()
    while not monitor.abortRequested() and not lock.try_take():
        if time.time() - waited > EXPORT_WAIT:
            lock.take()
            break
        report("wait")
        monitor.waitForAbort(0.5)
    # Marked done from its start, so the settings change that started it does not start another.
    before = home.getProperty(EXPORTED_PROPERTY)
    home.setProperty(EXPORTED_PROPERTY, repr(settings_fingerprint()))
    try:
        return _export(client, report, pause)
    except BaseException:
        home.setProperty(EXPORTED_PROPERTY, before)
        raise
    finally:
        lock.release()


def _export(client, report, pause):
    addon = kodiutil.addon()
    s = kodiutil.string
    base = "plugin://%s/" % kodiutil.ADDON_ID
    started = time.monotonic()
    report("channels")
    channels = [dict(c, groups=[s(30107)]) if c.get("favourite") else c for c in channellist.for_kodi_tv(client)]
    if not channellist.archive_enabled(client):
        channels = [dict(c, catchup=False) for c in channels]
    stats = {"channels": time.monotonic() - started}
    past_days, days_ahead = guide_days()
    result = iptvfiles.export(
        client,
        channels,
        kodiutil.PROFILE,
        lambda **kw: base + "?" + urlencode(kw),
        guide_url=guide_url(),
        past_days=past_days,
        days_ahead=days_ahead,
        block_dir=onair.BLOCKS,
        info_types=sorted(kodiutil.cast_kinds()),
        progress=report,
        stats=stats,
        pause=pause,
        colours=addon.getSettingBool("colours"),
    )
    kodiutil.log(
        "Kodi TV export: %d channels, %d programmes in %.1fs (channels %.1fs; guide %.1fs, %d blocks fetched, %d kept;"
        " info pages %.1fs, %d fetched, %d blocks read; %s %.1fs, %d blocks made anew)"
        % (
            result
            + (time.monotonic() - started, stats["channels"], stats["guide"], stats.get("fetched", 0), stats.get("cached", 0))
            + (stats["info"], stats.get("pages", 0), stats.get("read", 0))
            + ("unchanged, not rewritten" if stats.get("unchanged") else "writing",)
            + (stats["write"], stats.get("rendered", 0))
        )
    )
    now = time.time()
    last = s(30126) % (("%s %s" % (localtime.local_date(now), localtime.local_clock(now)),) + tuple(result))
    # The public guide (no login, or a refused one) lacks channels of the subscription.
    addon.setSetting("pvr_last", last if client.authed else "%s · %s" % (last, s(30127)))
    # For the service's schedule: a Kodi start does not export again before it is due.
    addon.setSetting("pvr_last_at", str(int(time.time())))
    addon.setSetting("pvr_last_version", addon.getAddonInfo("version"))
    return result


def exported_by_this_version():
    """Return whether the last export was this version's (see background.ExportSchedule)."""
    addon = kodiutil.addon()
    return addon.getSetting("pvr_last_version") == addon.getAddonInfo("version")


def is_iptv_simple_on():
    """Return whether IPTV Simple is installed and enabled."""
    return xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % IPTV_SIMPLE)


def open_iptv_simple_settings():
    """Open IPTV Simple's add-on configurations, Kodi's own dialog, and return once it is closed.

    The user adds, enables or removes our source there, and Kodi starts or stops it at once.
    https://github.com/xbmc/xbmc/blob/Omega/xbmc/interfaces/builtins/AddonBuiltins.cpp
    """
    xbmc.executebuiltin("Addon.OpenSettings(%s)" % IPTV_SIMPLE, True)
