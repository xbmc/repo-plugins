"""Kodi TV's files for IPTV Simple, by name: iptvfiles writes them, fileserver serves them.

Names only: the service imports this before starting the file server (see fileserver).
"""

# The folder in the add-on's profile the export writes into.
OUT_DIR = "iptv"
PLAYLIST = "channels.m3u"
# IPTV Simple reads gzipped XMLTV; a few days of guide shrink to a tenth.
GUIDE = "epg.xml.gz"
# Its content follows the "colours" setting: IPTV Simple reads it again at each refresh of the
# source, so a switch shows with no restart.
GENRE_MAP = "genres.xml"
# The files IPTV Simple reads.
OUTPUT_FILES = (GUIDE, PLAYLIST, GENRE_MAP)
