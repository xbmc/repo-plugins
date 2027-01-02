"""Small helpers around the Kodi Python API: settings, logging, storage."""

import json
import os
import uuid
import re

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs


def addon():
    """A fresh Addon handle (one per call, so none is left in memory at
    teardown, which Kodi 22 warns about)."""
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
    return addon().getLocalizedString(string_id) or _own_text(string_id)


def _own_text(string_id):
    """The English text from the add-on's own file: Kodi can answer blanks
    from an update of the add-on until it is restarted."""
    path = os.path.join(xbmcvfs.translatePath(addon().getAddonInfo("path")), "resources", "language",
                        "resource.language.en_gb", "strings.po")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            found = re.search(r'msgctxt "#%d"\nmsgid "(.*)"' % string_id, handle.read())
    except OSError:
        return ""
    return found.group(1).replace('\\"', '"') if found else ""


def notify(message, heading=None, icon=xbmcgui.NOTIFICATION_INFO, time_ms=5000):
    xbmcgui.Dialog().notification(heading or ADDON_NAME, message, icon, time_ms)


def ok_dialog(message, heading=None):
    xbmcgui.Dialog().ok(heading or ADDON_NAME, message)


def input_text(heading, hidden=False):
    option = xbmcgui.ALPHANUM_HIDE_INPUT if hidden else 0
    result = xbmcgui.Dialog().input(heading, type=xbmcgui.INPUT_ALPHANUM, option=option)
    return result or None


def browse_file(heading):
    """Ask for a single existing file; '' if cancelled."""
    return xbmcgui.Dialog().browse(1, heading, "files") or ""


def profile_dir():
    path = xbmcvfs.translatePath(addon().getAddonInfo("profile"))
    if not os.path.exists(path):
        os.makedirs(path)
    return path


def _safe_name(filename):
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
    """Write a small JSON file in the add-on profile, owner-readable only
    (it holds the Spectrum sign-in).

    Into a new file that is then moved into place, so a write cut off by a
    full disk or a crash cannot leave the sign-in file empty (which would
    sign the user out, and the automatic way back works only at home)."""
    path = os.path.join(profile_dir(), _safe_name(filename))
    tmp = "%s.%s" % (path, uuid.uuid4().hex)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:       # Windows: another script has it open
                if attempt == 19:
                    raise
                xbmc.sleep(50)
    except Exception as exc:
        log_error("Failed writing %s: %s" % (filename, exc))
        return False
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def delete_file(filename):
    path = os.path.join(profile_dir(), _safe_name(filename))
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
    return None
