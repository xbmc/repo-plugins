"""What the main menu says beside its rows (channel counts, the favourite programmes by type) and its featured rows.

Made by the play service (its client and kept lists are warm, see playservice), else by the plugin.
"""

import time

from resources.lib import provider
from resources.lib.data import channellist


def counts(client):
    """Return what the main menu counts: each a count, or None if unknown; its featured rows; and "timed".

    The keys: channels (those Live channels lists), subscribed (of those), favourites and
    deactivated (of the subscribed ones: how much of the subscription is liked, and how much not),
    series, other; featured, the front page's slides that open a rail (see provider.store.Store.featured).
    Each part timed ("subscribed 3 ms"), for the debug log: which of them is worth its time.
    """
    timed = []

    def timing(name, part):
        begun = time.time()
        try:
            return part()
        except provider.ApiError:
            return None
        finally:
            timed.append("%s %d ms" % (name, (time.time() - begun) * 1000))

    # From the kept lists however old, so the menu waits for no fetch (one that renews a list renews these too).
    listed = timing("channels", lambda: {c["id"] for c in channellist.shown(client, "all", fetch=False)})
    subscribed = timing("subscribed", lambda: {c["id"] for c in client.channel_list(scope="subscribed", fetch=False)})
    favourites = timing("favourites", lambda: {c["id"] for c in client.channel_list(scope="favourite", fetch=False)})
    off = timing("deactivated", channellist.deactivated)
    kinds = timing("watchlist", lambda: [item.get("show_type") == "Series" for item in client.watchlist()])
    # Kept for store.KEPT_TTL and renewed here: at most 0.7 s on the TV (seen 2026-12-23), the menu's other parts take as long.
    featured = timing("featured", client.store_featured)
    mine = None if listed is None or subscribed is None else listed & subscribed
    return {
        "channels": None if listed is None else len(listed),
        "subscribed": None if mine is None else len(mine),
        "favourites": None if mine is None or favourites is None else len(mine & favourites),
        "deactivated": None if mine is None else sum(channellist.is_deactivated(i, off or set()) for i in mine),
        # The favourite programmes by type: series, and the rest ("Program": films, but not only).
        "series": None if kinds is None else sum(kinds),
        "other": None if kinds is None else len(kinds) - sum(kinds),
        "featured": featured or [],
        "timed": timed,
    }
