"""The channel lists: the subscription's, the whole channel map, the favourites."""

import time

from resources.lib.provider import core
from resources.lib.provider import errors

# The whole map's list (and the guide's blocks, see guide) has the synthetic channels only when asked.
SYNTHETIC_PARAMS = {"includeSyntheticChannels": "true"}
# Non-subscribed channels of the map ("all") list but do not play.
SCOPES = {
    "subscribed": ("/epg/channel/subscriptions", "EPG", "SUBSCRIBED_CHANNELS"),
    "all": ("/epg/channel", "START_UP", "EPG_CHANNEL"),
    "favourite": ("/epg/channel/favourite", "EPG", "FAVOURITE_CHANNELS"),
}
# Above every channel number, so a channel without one sorts last.
NO_NUMBER = 9999
# In each kept list; one of another layout is fetched again (2: synthetic channels, see _synthetic).
LIST_LAYOUT = 2


class Channels:
    """The channel lists, kept by scope in a file every client of the profile shares (see core.CHANNELS_FILE).

    :param state: the client's statefile.State (older versions kept the lists there, see drop_state_copy)
    :param api: the client's core.Api (the public list)
    :param auth: the client's auth.Auth (the account's lists)
    :param kept: where the lists are kept (a sharedfile.SharedJson)
    """

    def __init__(self, state, api, auth, kept):
        self._state = state
        self._api = api
        self._auth = auth
        self._kept = kept

    def list(self, scope="all", kind="all", fetch=True):
        """Return the channels of the subscriber's channel map (the public one in guest mode), with their MediaKind ids.

        Cached: the raw answer is close to 1 MB, too slow to fetch per menu on a TV box.

        :param scope: "subscribed" / "all" / "favourite"
        :param kind: "tv" / "radio" / "all"
        :param fetch: False takes the kept list however old, fetched only if none is kept: for a
            summary (the main menu's counts), which a list shown renews
        """
        listed = self._listed(scope, fetch)
        return [c for c in listed if not c.get("synthetic") and (kind == "all" or c["radio"] == (kind == "radio"))]

    def synthetic(self):
        """Return the channel map's synthetic channels: a schedule of on-demand titles, no live stream (see _synthetic)."""
        return [c for c in self._listed("all", True) if c.get("synthetic")]

    def _listed(self, scope, fetch):
        """Return a scope's kept list, fetched again when old (see list)."""
        if not self._auth.authed:
            scope = "guest"
        entry = self._kept.read().get(scope)
        if fetch or not entry or entry.get("layout") != LIST_LAYOUT:
            acc = self._auth.valid_account() if self._auth.authed else {}
            ttl = core.FAVOURITES_TTL if scope == "favourite" else core.LINEUP_TTL
            old = not entry or entry.get("layout") != LIST_LAYOUT or entry["at"] + ttl < time.time()
            if old or entry["map"] != acc.get("channelMap_id"):
                listed = self._fetch_channels(scope)
                entry = {"at": time.time(), "map": acc.get("channelMap_id"), "layout": LIST_LAYOUT, "list": listed}
                self._kept.change(lambda kept: kept.update({scope: entry}))
        return entry["list"]

    def forget(self, scope):
        """Drop a kept channel list (it changed on the account): the next ask fetches it again."""
        self._kept.change(lambda kept: kept.pop(scope, None))

    def drop_state_copy(self):
        """Drop the lists that versions up to 0.8.150 kept in the state (they made its every save slow)."""
        # TODO(#21): delete once updates from 0.8.150 or older are a few releases behind.
        if "channels_cache" in self._state:
            del self._state["channels_cache"]
            self._state.save()

    def forget_all(self):
        """Drop every kept channel list (a logout: the next account's are its own)."""
        self._kept.change(dict.clear)

    def channel_of(self, channel_id):
        """Return a channel's entry from the kept channel lists; None if not there."""
        for entry in self._kept.read().values():
            for c in entry.get("list") or []:
                if c.get("id") == channel_id:
                    return c
        return None

    def station_of(self, channel_id):
        """Return a channel's station id (the guide's key) from the kept lists; None if not there."""
        return (self.channel_of(channel_id) or {}).get("station_id")

    def subscribed_ids(self, fetch=True):
        """Return the ids of the subscribed channels; None without a login or if unknown.

        :param fetch: False uses the kept list however old (None if none); for a channel
            start, where the server refuses an unsubscribed channel anyway (3097, or 3008 for a
            bonus channel gone, see refetch_subscribed_ids)
        """
        if not self._auth.authed:
            return None
        if not fetch:
            entry = self._kept.read().get("subscribed")
            return {c["id"] for c in entry["list"]} if entry else None
        try:
            return {c["id"] for c in self.list("subscribed")}
        except errors.ApiError:
            return None  # unknown: let the server decide

    def refetch_subscribed_ids(self):
        """Return the subscribed channels' ids fetched from the provider now; None without a login or if unknown."""
        self.forget("subscribed")
        return self.subscribed_ids()

    def _fetch_channels(self, scope):
        if scope == "guest":
            path, flow, step = SCOPES["all"]
            data = self._api.call(path, flow, step, params=dict(SYNTHETIC_PARAMS, includeVirtualChannels="false"))
        else:
            path, flow, step = SCOPES[scope]
            params = {"channelMap_id": self._auth.channel_map(), "includeVirtualChannels": "false"}
            if scope == "all":
                params.update(SYNTHETIC_PARAMS)
            data = self._auth.call(path, flow, step, params=params)
        collections = data.get("serviceCollection_service_map") or {}
        services = data.get("services_map") or {}
        out = []
        for c in data.get("channels", []):
            if c.get("type") == "synthetic":
                out.append(_synthetic(c))
                continue
            radio = bool(c.get("is_audio"))
            coll = collections.get(str(c.get("service_collection_id"))) or {}
            media_ids = [
                services[s]["media_id"] for s in coll.get("service_ids", []) if s in services and services[s].get("media_id")
            ]
            if not media_ids:
                continue
            out.append(
                {
                    "id": str(c.get("service_collection_id")),
                    "station_id": str(c.get("station_id")),
                    "name": c.get("title", ""),
                    "number": c.get("channel_number"),
                    "logo": c.get("channel_logo", ""),
                    "media_id": media_ids[0],
                    "catchup": bool(c.get("is_catchup_enabled")),
                    "adult": bool(c.get("is_adult")),
                    "radio": radio,
                    "genres": [
                        g.get("localised_name") or g.get("name")
                        for g in c.get("genres") or []
                        if g.get("localised_name") or g.get("name")
                    ],
                }
            )
        out.sort(key=sort_key)
        return out


def _synthetic(c):
    """Return a synthetic channel's entry: no stream of its own, its guide's titles play on demand.

    Seen 2026-12-20: "Telekom FilmKlub" (station SYNTHETIC_12), FilmKlub titles free for a while.
    """
    return {
        "id": str(c.get("station_id")),
        "station_id": str(c.get("station_id")),
        "name": c.get("title", ""),
        "number": c.get("channel_number"),
        "logo": c.get("channel_logo", ""),
        "media_id": "",
        "catchup": False,
        "adult": bool(c.get("is_adult")),
        "radio": False,
        "genres": [],
        "synthetic": True,
    }


def sort_key(channel):
    """Return a channel's place in the number order: one without a number goes last."""
    return channel["number"] or NO_NUMBER
