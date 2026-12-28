"""Run the add-on's background service."""

import xbmcgui

from resources.lib.util import kodienv

# Marked first: a play asked while the service starts waits for it (see quickplay.wait_for_service).
home = xbmcgui.Window(kodienv.HOME_WINDOW)
home.setProperty(kodienv.SERVICE_STARTING, "1")
try:
    from resources.lib.tv import fileserver

    # Before the service's other imports: IPTV Simple is reading the playlist already (see fileserver).
    files = fileserver.start()

    from resources.lib.service import background

    background.run(files)
finally:
    home.clearProperty(kodienv.SERVICE_STARTING)
