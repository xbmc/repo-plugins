"""Run the add-on's background service."""

from resources.lib.tv import fileserver

# First, before the service's other imports: IPTV Simple is reading the playlist already (see fileserver).
files = fileserver.start()

from resources.lib.service import background  # noqa: E402 - after the file server, see above

background.run(files)
