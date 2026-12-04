"""Run the add-on's plugin entry point (Kodi calls it with the plugin URL in sys.argv)."""

import sys
import time

from resources.lib import pluginentry

pluginentry.run(sys.argv, time.time())
