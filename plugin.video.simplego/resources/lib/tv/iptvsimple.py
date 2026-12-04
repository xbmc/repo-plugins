"""Our own IPTV Simple instance (an add-on configuration): its settings file, pointed at the files iptvfiles writes.

Kodi reads an instance's settings file once, the first time it needs it, and keeps them (seen
2026-11-30: a file it first read broken stayed "Unknown" until Kodi restarted). So the add-on writes
only a new instance, disabled, and IPTV Simple's own add-on configurations dialog then lists it: the
user enables it there, and Kodi starts it at once, with no restart (measured the same day). An
existing instance is never rewritten: what is in it is the user's, and Kodi would not read it anyway.

Kodi finds the instances by their files (CAddonInfo::GetKnownInstanceIds) and lists, starts and
stops them in its dialog (CGUIDialogAddonSettings::ShowForMultipleInstances):
https://github.com/xbmc/xbmc/blob/Omega/xbmc/addons/addoninfo/AddonInfo.cpp
https://github.com/xbmc/xbmc/blob/Omega/xbmc/addons/gui/GUIDialogAddonSettings.cpp

Other instances are never written (why IPTV Manager was ruled out: it copies one settings
file over every instance file).
"""

import glob
import os
import re
from xml.sax.saxutils import escape

from resources.lib.tv import iptvfiles

IPTV_SIMPLE = "pvr.iptvsimple"
# Kodi's own setting of every instance: whether it runs.
ENABLED = "kodi_addon_instance_enabled"


def find_instance(iptv_simple_profile, our_m3u):
    """Return our instance's settings file, the one pointing at our playlist; None if there is none."""
    files = _number_instance_files(iptv_simple_profile)
    for number in sorted(files):
        with open(files[number], encoding="utf-8") as f:
            if our_m3u in f.read():
                return files[number]
    return None


def create_instance(iptv_simple_profile, m3u_path, epg_path):
    """Write a new instance for our files, disabled (the user enables it in IPTV Simple's dialog); return its file."""
    number = max(_number_instance_files(iptv_simple_profile), default=0) + 1
    path = os.path.join(iptv_simple_profile, "instance-settings-%d.xml" % number)
    with open(path, "w", encoding="utf-8") as f:
        f.write(_settings_xml(_make_instance_settings(m3u_path, epg_path)))
    return path


def is_enabled(path):
    """Return whether the instance in this file is enabled.

    It is Kodi's own setting of every instance; where it is not written, Kodi's default (enabled) holds.
    """
    if not path or not os.path.exists(path):
        return False
    with open(path, encoding="utf-8") as f:
        found = re.search(r'<setting id="%s"[^>]*>([^<]*)</setting>' % ENABLED, f.read())
    return not found or found.group(1).strip() == "true"


def _number_instance_files(iptv_simple_profile):
    """Return the instance settings files by their number; Kodi names them instance-settings-<number>.xml."""
    files = {}
    for path in glob.glob(os.path.join(iptv_simple_profile, "instance-settings-*.xml")):
        number = re.search(r"instance-settings-(\d+)\.xml$", path)
        if number:
            files[int(number.group(1))] = path
    return files


def _make_instance_settings(m3u_path, epg_path):
    return [
        ("kodi_addon_instance_name", iptvfiles.INSTANCE_NAME),
        (ENABLED, "false"),
        ("m3uPathType", "0"),
        ("m3uPath", m3u_path),
        # Hourly re-read of the local files to start with: the service's fetches show within the hour.
        # The user may change it in IPTV Simple's settings, as anything here.
        ("m3uRefreshMode", "1"),
        ("m3uRefreshIntervalMins", "60"),
        ("epgPathType", "0"),
        ("epgPath", epg_path),
        ("epgCache", "true"),
        ("logoPathType", "1"),
        # DVB mapping for colours only (its content follows the setting, see iptvfiles.export);
        # useEpgGenreText keeps the Hungarian text shown.
        ("genresPathType", "0"),
        ("genresPath", epg_path.rsplit("/", 1)[0] + "/" + iptvfiles.GENRE_MAP),
        ("useEpgGenreText", "true"),
        ("catchupEnabled", "true"),
    ]


def _settings_xml(settings):
    body = "".join('    <setting id="%s">%s</setting>\n' % (k, escape(v)) for k, v in settings)
    return '<settings version="2">\n%s</settings>\n' % body
