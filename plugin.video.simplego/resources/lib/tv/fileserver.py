"""Kodi TV: the exported playlist, guide and genre map, served to IPTV Simple over HTTP on 127.0.0.1.

IPTV Simple reads them by address, so the add-on needs none of IPTV Simple's own files
(https://kodi.wiki/view/Add-on_rules#Requirements_for_all_python_addons). The service starts
the server before anything else: Kodi starts its PVR clients before the add-on services, and
IPTV Simple asks again every few seconds while the playlist cannot be read (measured 2026-12-14).

Imports only what serving needs, so the service gets to it fast.
"""

import os
import time

import xbmc

from resources.lib import kodiutil
from resources.lib.net import localserver
from resources.lib.tv import tvfiles

HOST = "127.0.0.1"
# Home window property: when IPTV Simple last asked for our playlist (Unix time); unset: not since Kodi started.
READ_PROPERTY = "%s.playlist_read" % kodiutil.ADDON_ID
CONTENT_TYPES = {
    tvfiles.PLAYLIST: "audio/x-mpegurl",
    tvfiles.GUIDE: "application/gzip",
    tvfiles.GENRE_MAP: "application/xml",
}


def address(port, name):
    """Return the address IPTV Simple reads one of the files (tvfiles.OUTPUT_FILES) at."""
    return "http://%s:%d/%s" % (HOST, port, name)


def setting_port():
    """Return the port the settings ask for."""
    return kodiutil.addon().getSettingInt("pvr_port")


def last_read():
    """Return when IPTV Simple last asked for our playlist (Unix time); 0 if not since Kodi started."""
    return int(kodiutil.home().getProperty(READ_PROPERTY) or 0)


def start():
    """Serve the add-on's exported files on the port the settings ask for; return the FileServer."""
    server = FileServer(os.path.join(kodiutil.PROFILE, tvfiles.OUT_DIR))
    server.serve(setting_port())
    return server


class FileServer:
    """Serves the files an export wrote (see iptvfiles.export), read-only, to this device only.

    :param out_dir: the folder the export writes them into
    """

    def __init__(self, out_dir):
        self._out_dir = out_dir
        self._server = None
        self.port = None  # the port it serves on; None: not serving

    def serve(self, port):
        """Stop serving on the current port, if any, and serve on this one; return whether this port could be taken."""
        self.stop()
        try:
            self._server = localserver.start(self._answer, host=HOST, port=port)
        except OSError as e:
            kodiutil.log("Kodi TV files cannot be served on port %d: %s" % (port, e), xbmc.LOGWARNING)
            return False
        self.port = port
        kodiutil.log("Kodi TV files served at %s" % address(port, ""))
        return True

    def stop(self):
        """Stop serving."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        self._server = self.port = None

    def _answer(self, request):
        name = request.path.lstrip("/")
        if name == tvfiles.PLAYLIST:
            kodiutil.home().setProperty(READ_PROPERTY, str(int(time.time())))
        path = os.path.join(self._out_dir, name)
        if request.method != "GET" or name not in tvfiles.OUTPUT_FILES or not os.path.exists(path):
            # Before the first export too: IPTV Simple asks again (see the module's docstring).
            kodiutil.log("Kodi TV file %s not found" % request.path)
            return localserver.Response(404, b"", "text/plain")
        with open(path, "rb") as f:
            return localserver.Response(200, f.read(), CONTENT_TYPES[name])
