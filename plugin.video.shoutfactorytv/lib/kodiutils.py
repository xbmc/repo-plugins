"""Small helpers around the Kodi Python API: settings, logging, storage."""

import json
import os
import tempfile
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs


def addon():
    """A fresh Addon handle.

    Kodi 22 warns when a script leaves xbmcaddon.Addon instances behind
    ("has left several classes in memory that we couldn't clean up"), which is
    what a module-level instance does: it lives until interpreter teardown, by
    which point Kodi has already checked. Create one per call and let it go out
    of scope instead.
    """
    return xbmcaddon.Addon()


ADDON_ID = addon().getAddonInfo("id")

# Set on the Home window by Test connection's playback step (lib/selftest.py)
# while it plays a title muted for a few seconds, cleared when it stops. While
# it is set, the play route (default.py) sends no progress heartbeat to
# Shout! TV, queues no next episode (autoplay) and offers no resume: it starts
# at 0 without asking.
SELFTEST_PLAY = "plugin.video.shoutfactorytv.selftest_play"


def selftest_playing():
    return bool(xbmcgui.Window(10000).getProperty(SELFTEST_PLAY))
ADDON_NAME = addon().getAddonInfo("name")


def log(message, level=xbmc.LOGINFO):
    xbmc.log("[%s] %s" % (ADDON_ID, message), level)


def log_error(message):
    log(message, xbmc.LOGERROR)


def get_setting(setting_id, default=""):
    try:
        value = addon().getSetting(setting_id)
        return value if value else default
    except Exception:
        return default


def set_setting(setting_id, value):
    try:
        addon().setSetting(setting_id, str(value))
    except Exception:
        pass


def get_setting_bool(setting_id, default=False):
    value = get_setting(setting_id, "true" if default else "false")
    return str(value).lower() == "true"


def get_setting_int(setting_id, default=0):
    try:
        return int(get_setting(setting_id, str(default)))
    except (TypeError, ValueError):
        return default


def localize(string_id):
    return addon().getLocalizedString(string_id)


def notify(message, heading=None, icon=xbmcgui.NOTIFICATION_INFO, time_ms=5000):
    xbmcgui.Dialog().notification(heading or ADDON_NAME, message, icon, time_ms)


def ok_dialog(message, heading=None):
    xbmcgui.Dialog().ok(heading or ADDON_NAME, message)


def input_text(heading, hidden=False):
    keyboard_type = xbmcgui.INPUT_ALPHANUM
    option = xbmcgui.ALPHANUM_HIDE_INPUT if hidden else 0
    result = xbmcgui.Dialog().input(heading, type=keyboard_type, option=option)
    return result or None


def input_numeric(heading):
    result = xbmcgui.Dialog().input(heading, type=xbmcgui.INPUT_NUMERIC)
    return result or None


def profile_dir():
    path = xbmcvfs.translatePath(addon().getAddonInfo("profile"))
    if not os.path.exists(path):
        os.makedirs(path)
    return path


def subtitle_languages():
    """Two-letter codes of the subtitles to fetch: Kodi's language, then
    English as a fallback. Kept short so a play does not fetch dozens of
    tracks it will never show."""
    langs = []
    try:
        code = (xbmc.getLanguage(xbmc.ISO_639_1) or "").strip().lower()
        if code:
            langs.append(code)
    except Exception:
        pass
    if "en" not in langs:
        langs.append("en")
    return langs


def _safe_name(filename):
    """A profile-dir filename with any path component stripped.

    read_json/write_json/delete_file join their argument onto the addon profile
    dir. Callers may build the name from ids that ultimately come from Kodi
    routing or a service response, so collapse it to a bare basename and reject a
    traversal name -- a value like "../../x" can never escape the profile dir.
    """
    name = os.path.basename(str(filename))
    if name in ("", ".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("unsafe filename: %r" % filename)
    return name


def read_json(filename, default=None):
    path = os.path.join(profile_dir(), _safe_name(filename))
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
    except Exception as exc:
        log_error("Failed reading %s: %s" % (filename, exc))
    return default


def write_json(filename, data):
    """Written to a file of its own, then swapped in: another call of the
    add-on reads the old contents or the new ones, never half a file."""
    path = os.path.join(profile_dir(), _safe_name(filename))
    temporary = None
    try:
        handle, temporary = tempfile.mkstemp(prefix=".%s-" % _safe_name(filename), dir=os.path.dirname(path))
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out)
            out.flush()
            os.fsync(out.fileno())
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                return True
            except PermissionError:            # Windows, while another call reads it
                if attempt == 9:
                    raise
                time.sleep(0.05)
    except Exception as exc:
        log_error("Failed writing %s: %s" % (filename, type(exc).__name__))
        if temporary and os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass
    return False


def delete_file(filename):
    path = os.path.join(profile_dir(), _safe_name(filename))
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
