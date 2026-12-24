"""Each plugin action's view and what Kodi is told of it: whether it lists a folder, where it is in the menu."""

import collections

# module: its module in resources.lib.views; view: the class there, whose do_<action> runs it;
# listing: it lists a folder, so failing ends that listing as failed (see call.Call.end);
# category: where the list is in the menu, as string ids, for the skin's breadcrumb (none: the add-on's name alone);
# typed: the list sets a content type, so Estuary names the add-on in the breadcrumb itself (see rows.set_category).
Route = collections.namedtuple("Route", "module view listing category typed", defaults=(False, (), False))

ROUTES = {
    "root": Route("menu", "MainMenu", listing=True),
    "mine": Route("menu", "MainMenu", listing=True, category=(30291,)),
    "login": Route("account", "AccountViews"),
    "logout": Route("account", "AccountViews"),
    "devices": Route("account", "AccountViews"),
    "parental": Route("account", "AccountViews"),
    "channels": Route("channels", "ChannelViews", listing=True, category=(30001,)),
    "deactivated": Route("channels", "ChannelViews"),
    "not_subscribed": Route("channels", "ChannelViews"),
    "mychannels": Route("mychannels", "MyChannelsViews", listing=True, category=(30291, 30175)),
    "channel_menu": Route("mychannels", "MyChannelsViews"),
    "deactivate": Route("mychannels", "MyChannelsViews"),
    "move": Route("mychannels", "MyChannelsViews"),
    "reset_order": Route("mychannels", "MyChannelsViews"),
    "favourite": Route("mychannels", "MyChannelsViews"),
    "watchlist": Route("programmes", "ProgrammeViews", listing=True, category=(30291, 30168)),
    "watch": Route("programmes", "ProgrammeViews"),
    "seasons": Route("programmes", "ProgrammeViews", listing=True, category=(30291, 30168)),
    "pick": Route("programmes", "ProgrammeViews"),
    "continue": Route("continuing", "ContinueViews", listing=True, category=(30291, 30188), typed=True),
    "continue_pick": Route("continuing", "ContinueViews"),
    "continue_remove": Route("continuing", "ContinueViews"),
    "filmpremier": Route("store", "StoreViews", listing=True, category=(30282,)),
    "rail": Route("store", "StoreViews", listing=True, category=(30282,), typed=True),
    "film_search_ask": Route("store", "StoreViews"),
    "film_search": Route("store", "StoreViews", listing=True, category=(30282,), typed=True),
    "rentals": Route("store", "StoreViews", listing=True, category=(30291, 30283), typed=True),
    "featured": Route("store", "StoreViews", listing=True, typed=True),
    "episodes": Route("store", "StoreViews", listing=True, category=(30282,), typed=True),
    "store_unavailable": Route("store", "StoreViews"),
    "play": Route("play", "PlayViews"),
    "vod": Route("play", "PlayViews"),
    "trailer": Route("play", "PlayViews"),
    "tv_setup": Route("tv", "TvViews"),
    "tv_refresh": Route("tv", "TvViews"),
}


def is_listing(action):
    """Return whether an action lists a folder (see Route)."""
    route = ROUTES.get(action)
    return bool(route and route.listing)
