"""The account's own lists and settings: favourites, channel order, positions, parental lock."""

import time
from urllib.parse import quote

from resources.lib.provider import core
from resources.lib.provider import errors
from resources.lib.provider import rsaoaep

# Only these airing fields are kept: every plugin call reads the state file, and a season's
# episodes with their plots were most of it.
AIRING_FIELDS = ("program_id", "start_utc", "end_utc", "station_id", "channel_number", "entitlements", "ratings")
# What the web sends of each position it removes (see delete_bookmarks).
DELETE_FIELDS = ("id", "runtime_seconds", "program_id", "bookmark_type", "subject_id")
# Kept answers older than every ttl they are kept with are dropped at the next fetch.
KEPT_MAX_AGE = max(core.LIST_TTL, core.POSITIONS_TTL)
# The kept positions lists' keys: this prefix and the list's type, "" for all positions with details.
BOOKMARKS_PREFIX = "bookmarks:"
ALL_BOOKMARKS = ""
# An on-demand title's offers, by their kind in its actions (see Personal.title_offers).
TITLE_OFFERS = ("rent", "purchase", "subscribe")


def _slim(actions):
    """Return {"catchup_schedules", "schedules"} with AIRING_FIELDS only."""
    return {
        part: [{k: a[k] for k in AIRING_FIELDS if k in a} for a in (actions or {}).get(part) or []]
        for part in ("catchup_schedules", "schedules")
    }


class Personal:
    """The account's own lists and settings, some kept in the state a few minutes.

    :param state: the client's statefile.State
    :param api: the client's core.Api (the startup page's PIN key)
    :param auth: the client's auth.Auth
    :param channels: the client's channels.Channels (a favourite changes its list)
    """

    def __init__(self, state, api, auth, channels):
        self._state = state
        self._api = api
        self._auth = auth
        self._channels = channels

    def parental_lock_enabled(self, fetch=True):
        """Return whether the account has a parental lock (a PIN).

        Only the PIN is the account's; the age limit is per app and each app enforces
        it itself, so does this add-on (see parental).

        :param fetch: False takes the kept answer however old, asked only if none is kept (see channels.Channels.list)
        """
        st = self._state
        due = st.get("parental_at", 0) + core.ACCOUNT_TTL < time.time()
        if "parental" not in st or (fetch and due):
            data = self._auth.call("/setting/account/v2", "SETTINGS", "ACCOUNT_SETTINGS")
            st["parental"] = bool(data.get("parental_control_enabled"))
            st["parental_at"] = time.time()
            self._state.save()
        return st["parental"]

    def verify_pin(self, pin):
        """Return whether `pin` is the account's parental lock PIN (checked by the provider)."""
        if not self._state.get("pin_key"):
            self._api.bootstrap(force=True)
        passcode = rsaoaep.encrypt(self._state["pin_key"], pin.encode("ascii"))
        try:
            path = "/setting/passcode/verify/v2"
            data = self._auth.call(path, "SETTINGS", "PASSCODE_VERIFY", method="POST", body={"passcode": passcode})
        except errors.ApiError as e:
            if e.status in (400, 403, 422):
                return False
            raise
        return bool(data.get("status"))

    def set_favourite_channel(self, number, on):
        """Add a channel to the account's favourites or remove it, by its number."""
        body = {"add_keys": [int(number)]} if on else {"delete_keys": [int(number)]}
        self._auth.call("/epg/channel/favourite", "MY_CHANNELS", "SET_FAVOURITE", method="POST", body=body)
        self._channels.forget("favourite")
        self._state.save()

    def watchlist(self):
        """Return the account's favourite programmes, each with its next airing."""
        return self._kept(
            "watchlist",
            core.LIST_TTL,
            lambda: self._auth.call("/watchlist/v2/items", "MY_WATCHLIST", "GET_WATCHLIST").get("items") or [],
        )

    def _kept(self, key, ttl, fetch):
        """Return fetch()'s answer, kept in the state for ttl seconds.

        Browsing reopens the same lists, and each plugin call is a fresh interpreter that would
        otherwise import the HTTP stack (see net.transport for its cost) and ask again.
        Own changes drop the answer (see _forget).
        """
        kept = self._state.setdefault("kept", {})
        entry = kept.get(key)
        if entry and entry["at"] + ttl > time.time():
            return entry["data"]
        data = fetch()
        now = time.time()
        self._state["kept"] = {k: v for k, v in kept.items() if v["at"] + KEPT_MAX_AGE > now}
        self._state["kept"][key] = {"at": now, "data": data}
        self._state.save()
        return data

    def _forget(self, prefix):
        """Drop the kept answers whose key starts with prefix (see _kept)."""
        kept = self._state.get("kept") or {}
        if any(k.startswith(prefix) for k in kept):
            self._state["kept"] = {k: v for k, v in kept.items() if not k.startswith(prefix)}
            self._state.save()

    def channel_order(self):
        """Return the account's own channel order as channel ids; empty if not set."""
        st = self._state
        if st.get("channel_order_at", 0) + core.FAVOURITES_TTL < time.time():
            data = self._auth.call("/epg/channel/order", "MY_CHANNELS", "GET_CHANNEL_ORDER")
            st["channel_order"] = [str(i) for i in data.get("channel_order") or []]
            st["channel_order_at"] = time.time()
            self._state.save()
        return st["channel_order"]

    def set_channel_order(self, channel_ids):
        """Save the account's own channel order; empty resets it."""
        body = {"channel_order": [int(i) for i in channel_ids]}
        self._auth.call("/epg/channel/order", "MY_CHANNELS", "SET_CHANNEL_ORDER", method="POST", body=body)
        self._state["channel_order"] = [str(i) for i in channel_ids]
        self._state["channel_order_at"] = time.time()
        self._state.save()

    def bookmarks(self, details=False):
        """Return the catch-up resume positions.

        Each has id ("<station>_<start>_<end>"), time_seconds and runtime_seconds.

        :param details: also title, thumbnail and bookmark_type
        """
        params = {"type": ALL_BOOKMARKS if details else "CATCHUP"}
        step = "BOOKMARK_ALL" if details else "BOOKMARK_CATCHUP"
        listed = (self._state.get("kept") or {}).get(BOOKMARKS_PREFIX + ALL_BOOKMARKS)
        if not details and listed and listed["at"] + core.POSITIONS_TTL > time.time():
            # The "Continue watching" list just shown has them.
            return [b for b in listed["data"] if b.get("bookmark_type", "Catchup") == "Catchup"]
        return self._kept(
            BOOKMARKS_PREFIX + params["type"],
            core.POSITIONS_TTL,
            lambda: self._auth.call("/details/bookmarks/v3", "START_UP", step, params=params).get("bookmarks") or [],
        )

    def set_bookmark(self, info, seconds, runtime):
        """Save a catch-up programme's resume position.

        :param info: id, program_id, media_id, start_time, end_time and station_id (see streamsession.bookmark_info)
        :return: the provider's answer
        """
        runtime = int(runtime)
        # At the end the player's time passes its total time, which the provider refuses (HTTP 400,
        # "Time seconds should not be greater than Run time seconds", seen 2026-12-14).
        body = dict(info, time_seconds=round(min(seconds, runtime), 3), runtime_seconds=runtime)
        answer = self._auth.call("/details/bookmarks/CATCHUP/v3", "PLAYER", "SET_BOOKMARK", method="PUT", body=body)
        self._forget(BOOKMARKS_PREFIX)
        return answer

    def set_vod_bookmark(self, title, seconds):
        """Save an on-demand title's resume position, as the web player does.

        :param title: its watch action (see watch_action)
        :return: the provider's answer
        """
        video = title["video"]
        runtime = int(title["runtime_seconds"])
        body = {
            # Not past its end, as for a programme (see set_bookmark).
            "time_seconds": round(min(seconds, runtime), 3),
            "id": video["video_id"],
            "runtime_seconds": runtime,
            "program_id": title["program_id"],
            "media_id": video["id"],
        }
        answer = self._auth.call("/details/bookmarks/VOD/v3", "PLAYER", "SET_BOOKMARK", method="PUT", body=body)
        self._forget(BOOKMARKS_PREFIX)
        return answer

    def delete_bookmarks(self, bookmarks):
        """Remove positions from the account's Continue watching.

        The account's own positions only, with the request the web player's edit mode sends.

        :param bookmarks: items of bookmarks(details=True)
        :return: the provider's answer
        """
        body = {"bookmarks": [{k: b.get(k) for k in DELETE_FIELDS} for b in bookmarks]}
        answer = self._auth.call("/delete/bookmarks/v2", "START_UP", "DELETE_BOOKMARKS", method="POST", body=body)
        self._forget(BOOKMARKS_PREFIX)
        return answer

    def set_watchlist(self, item_id, on, kind="series"):
        """Add a series or a programme to the favourite programmes or remove it.

        :param kind: "series" or "program"
        """
        key = "add_action" if on else "delete_action"
        body = {key: [{"id": item_id, "type": kind}]}
        self._auth.call("/watchlist/items", "MY_WATCHLIST", "UPDATE_WATCHLIST", method="POST", body=body)
        self._forget("watchlist")

    def season(self, series_id, season_id, number):
        """Return a season's episodes: id (the programme's), number, name (its title), actions (see _slim).

        With what an on-demand one's row shows (see storetitles.from_episode): poster, plot, year, ratings.
        """
        path = "/details/series/%s/season/%s/v2" % (quote(series_id, safe=""), quote(season_id, safe=""))
        params = {"interacted_with_nPVR": "false", "season_number": str(number)}
        return self._kept(
            "season:%s" % season_id,
            core.LIST_TTL,
            lambda: [
                {
                    "id": e.get("id"),
                    "number": e.get("number"),
                    "name": e.get("name"),
                    "actions": _slim(e.get("actions")),
                    "poster": e.get("poster_image_url"),
                    "plot": (e.get("details") or {}).get("description") or "",
                    "year": e.get("release_year"),
                    "ratings": e.get("ratings"),
                }
                for e in self._auth.call(path, "SERIES_DETAIL", "SEASON_DETAIL", params=params).get("episodes") or []
            ],
        )

    def offers(self, program_id):
        """Return the offers that would make a programme's channel play, if it is outside the subscription.

        Each has package_name, price and currency ("Telekom TV M csomag", 6990, "HUF"); none if the
        channel plays already. The channel list does not say: only a programme's actions do.
        """
        actions = self._actions(program_id)
        return [offer for channel in actions.get("channel_subscribe") or [] for offer in channel.get("channel_subscribe") or []]

    def title_offers(self, program_id):
        """Return the offers that would make an on-demand title play: renting, buying, a package's subscription.

        Each has transaction_type ("Rent", "Purchase", "Subscription"), price, currency and quality; a
        rental its content_expiry_message (how long it plays, "2 nap"), a subscription its package_name
        ("FilmKlub"). Seen 2026-12-23: a Filmpremier film's rental 699 HUF for 2 days, FilmKlub 1500 HUF.
        """
        actions = self._actions(program_id)
        return [offer for kind in TITLE_OFFERS for offer in actions.get(kind) or []]

    def watch_action(self, program_id):
        """Return an on-demand title's watch action: "video", "runtime_seconds" and "end".

        "video" has "id", the media to play, and "video_id", the id its position is saved under.

        Of a title with an HD and an SD video, the HD one: the provider lists it first (seen 2026-12-23).

        :return: None if it has none: it cannot be watched now
        """
        return _first_video(self._actions(program_id), "watch")

    def trailer_action(self, program_id):
        """Return an on-demand title's trailer, as watch_action's (its video's id the media); None without one.

        Played as the title itself (seen 2026-12-23: "Kódjátszma", 145 s in SD), rented or not.
        """
        return _first_video(self._actions(program_id), "trailer")

    def title_videos(self, program_id):
        """Return an on-demand title's {"watch": watch_action's, "trailer": trailer_action's}, of one call."""
        actions = self._actions(program_id)
        return {"watch": _first_video(actions, "watch"), "trailer": _first_video(actions, "trailer")}

    def _actions(self, program_id):
        """Return a programme's or title's actions: how it plays, and the offers that would make it."""
        path = "/details/program/%s/actions/v2" % quote(program_id, safe="")
        return self._auth.call(path, "SINGLE_PROGRAM_DETAIL", "PROGRAM_WATCH_ACTION").get("actions") or {}

    def airings(self, item_id, kind="series"):
        """Return (catch-up, upcoming) airings of a series or a programme, each with AIRING_FIELDS.

        entitlements are the guide's content flags.
        """
        path = "/details/%s/%s/actions/v2" % (kind, quote(item_id, safe=""))
        if kind == "series":
            flow, step = "SERIES_DETAIL", "SERIES_WATCH_ACTION"
        else:
            flow, step = "SINGLE_PROGRAM_DETAIL", "PROGRAM_WATCH_ACTION"
        actions = self._kept(
            "airings:%s:%s" % (kind, item_id),
            core.LIST_TTL,
            lambda: _slim(self._auth.call(path, flow, step).get("actions")),
        )
        return actions.get("catchup_schedules") or [], actions.get("schedules") or []


def _first_video(actions, kind):
    """Return a title's first action of a kind ("watch", "trailer") that has a video to play; None without one."""
    action = next(iter(actions.get(kind) or []), None)
    return action if action and (action.get("video") or {}).get("id") else None
