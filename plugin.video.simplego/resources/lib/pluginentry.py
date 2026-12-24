"""The plugin's entry point, which default.py calls: a play through the service, or the whole plugin.

Imports only the standard library until it knows which: a channel switch must not pay for the rest.
"""

import time


def run(argv, started):
    """Handle one plugin call, marked as on its way for the background export (see util.pluginbusy).

    :param argv: Kodi's sys.argv for the call: the plugin URL, the handle and the query
    :param started: the time.time() at which Kodi started the call
    """
    from resources.lib.util import pluginbusy

    pluginbusy.begin()
    try:
        _handle(argv, started)
    finally:
        pluginbusy.end()


def _handle(argv, started):
    """Play through the service where it can, which is much faster than loading the whole plugin; else load it."""
    # The service's play actions (quickplay.ACTIONS), told apart here without loading it.
    if any("action=%s" % action in argv[2] for action in ("play", "vod", "trailer")):
        from resources.lib.service import quickplay

        if quickplay.run(argv, started):
            return
    loading = time.time()
    from resources.lib import plugin

    plugin.run(argv, started, imported=time.time() - loading)
