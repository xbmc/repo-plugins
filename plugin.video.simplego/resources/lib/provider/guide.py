"""The guide: 3-hour schedule blocks, kept between exports, and the info pages."""

import functools
import os
import time
from urllib.parse import quote

from resources.lib.provider import channels
from resources.lib.provider import core
from resources.lib.provider import errors
from resources.lib.provider import guideblocks
from resources.lib.util import isotime

# As many parallel requests as the web guide makes (measured 2026-10-26).
EPG_WORKERS = 3
# Kept blocks hold only the fields the export uses (see guideblocks for how long they stay good).
GUIDE_FIELDS = (
    "start_time",
    "end_time",
    "description",
    "episode_name",
    "full_description",
    "release_year",
    "genres",
    "season_number",
    "episode_number",
    "image",
    "poster_image_url",
    "program_id",
    "series_id",
    "show_type",
    "ratings",
    "content_flags",
    "has_audio_description",
    "has_sign_language",
)
# Freshness for "what is on" lookups (see _any_block): with the provider's max-age the live stream's
# manifest request kept waiting for a whole block to be refetched.
LOOKUP_FRESH = 2 * 3600


class Guide:
    """The guide and the info pages; the account's guide when logged in, else the public one.

    :param api: the client's core.Api
    :param auth: the client's auth.Auth
    """

    def __init__(self, api, auth):
        self._api = api
        self._auth = auth

    def _schedule_block(self, day, hour_offset):
        """Return the programmes of all channels for one 3-hour UTC block, keyed by station_id, and how long it stays good.

        :param day: a "YYYY-MM-DD" UTC date
        :param hour_offset: a UTC hour (0, 3, ... 21)
        :return: ({station_id: [programme, ...]}, seconds; None if the answer does not say, see core.max_age)
        """
        params = {"date": day, "hour_offset": str(hour_offset), "hour_range": str(guideblocks.BLOCK_HOURS), "filler": "true"}
        params["isFullDescriptionRequired"] = "true"
        # The synthetic channels' programmes too (see channels._synthetic).
        params.update(channels.SYNTHETIC_PARAMS)
        if self._auth.authed:
            # Without a login the server answers with the public channel map anyway.
            params["channelMap_id"] = self._auth.channel_map()
        path = "/epg/channel/schedules"
        r = self._auth.send_as_account(path, "EPG", "EPG_SCHEDULES", params)
        return core.answer(r, "GET", path).get("channels") or {}, core.max_age(r)

    def now_and_next(self, cache_dir=None):
        """Return {station_id: (programme on air now, the next one or None)}.

        The next one only if it is in the same 3-hour block. The block is kept in cache_dir.
        """
        now = time.time()
        out = {}
        for station, progs in self._any_block(now, cache_dir).items():
            programme = _at(progs, now)[0]
            if programme:
                later = [p for p in progs if p.get("start_time", "") >= programme["end_time"]]
                out[station] = (programme, min(later, key=lambda p: p["start_time"], default=None))
        return out

    def programme_at(self, station, when, cache_dir=None):
        """Return (programme, its end as a timestamp) on the station at `when`; (None, None) if not known."""
        try:
            channels = self._any_block(when, cache_dir, station)
        except errors.ApiError:
            return None, None
        return _at(channels.get(station) or [], when)

    def _any_block(self, when, cache_dir, station=None):
        """Return the block around `when` (all stations): kept if still good and has `station`, else fetched.

        A block already over is good however old: refetching it was most of a catch-up
        start (2-2.5 s).
        """
        hours = guideblocks.BLOCK_HOURS
        date, offset = time.strftime("%Y-%m-%d", time.gmtime(when)), time.gmtime(when).tm_hour // hours * hours
        path = guideblocks.block_path(cache_dir, date, offset) if cache_dir else None
        over = (int(when) // guideblocks.BLOCK_SECONDS + 1) * guideblocks.BLOCK_SECONDS <= time.time()
        kept = guideblocks.cached_block(path, None, date, offset, any_stations=True, fresh=float("inf") if over else LOOKUP_FRESH)
        if kept is not None and (station is None or station in kept):
            return kept
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        channels = self._block(date, offset, cache_dir, None)[0]
        if cache_dir:
            guideblocks.drop_old_blocks(cache_dir)
        return channels

    def epg_blocks(self, past_days=1, days_ahead=7, stations=None, cache_dir=None, progress=None, pause=None):
        """Return the guide from `past_days` before today (UTC) to `days_ahead` after it, block by block.

        Days ahead stop at the first day without programmes (13 days published when
        tried, 2026-10-27). A programme spanning two blocks is in both.

        :param stations: the station ids to keep (every block lists all of them)
        :param cache_dir: where the blocks are kept between calls (see GUIDE_FIELDS)
        :param progress: progress(done, total) is called after each block; what it raises ends the fetch
        :param pause: pause() is called before each block, by the thread fetching it; it may wait
        :return: ([(date, offset, guideblocks.GuideBlock), ...] in time order,
            {"fetched": blocks fetched, "cached": kept blocks used})
        """
        from concurrent.futures import ThreadPoolExecutor

        day_seconds = guideblocks.DAY_SECONDS
        offsets = guideblocks.BLOCK_OFFSETS
        today = int(time.time()) // day_seconds * day_seconds
        # Login and account first, so the parallel requests below only read them.
        if self._auth.authed:
            self._auth.valid_account()
            self._auth.valid_access_token()
        wanted = None if stations is None else set(stations)
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        counts = {"fetched": 0, "cached": 0}
        kept = set()
        days = range(-past_days, days_ahead + 1)
        total, done = len(days) * len(offsets), 0
        blocks = []
        # A week is ~70 blocks, a minute and a half one by one.
        with ThreadPoolExecutor(max_workers=EPG_WORKERS) as pool:
            for day in days:
                date = time.strftime("%Y-%m-%d", time.gmtime(today + day * day_seconds))
                kept.update(os.path.basename(guideblocks.block_path(cache_dir, date, offset)) for offset in offsets if cache_dir)
                fetch = functools.partial(self._kept_or_fetched, date, cache_dir=cache_dir, stations=wanted, pause=pause)
                found = 0
                for offset, (block, fetched) in zip(offsets, pool.map(fetch, offsets)):
                    counts["fetched" if fetched else "cached"] += 1
                    blocks.append((date, offset, block))
                    found += block.programmes
                    done += 1
                    if progress:
                        progress(done, total)
                if day > 0 and not found:
                    del blocks[-len(offsets) :]  # the first day without programmes: none ahead
                    break
        guideblocks.drop_blocks(cache_dir, kept)
        return blocks, counts

    def _block(self, date, offset, cache_dir, stations):
        """Return (programmes by station, whether fetched from the provider)."""
        path = guideblocks.block_path(cache_dir, date, offset) if cache_dir else None
        channels = guideblocks.cached_block(path, stations, date, offset)
        if channels is not None:
            return channels, False
        return self._fetch_block(date, offset, path, stations), True

    def _kept_or_fetched(self, date, offset, cache_dir, stations, pause=None):
        """Return (guideblocks.GuideBlock, whether fetched) for epg_blocks: a kept block is not read yet."""
        if pause:
            pause()
        path = guideblocks.block_path(cache_dir, date, offset) if cache_dir else None
        header = guideblocks.block_header(path, stations, date, offset)
        if header is not None:
            return guideblocks.GuideBlock(path, stations, header["programmes"]), False
        channels = self._fetch_block(date, offset, path, stations)
        if path and os.path.exists(path):
            # Backed by its file so the digest matches the next run's.
            return guideblocks.GuideBlock(path, stations, sum(map(len, channels.values()))), True
        return guideblocks.GuideBlock(channels=channels), True

    def _fetch_block(self, date, offset, path, stations):
        """Return a block's programmes by station, fetched (and kept at `path`)."""
        try:
            fetched, max_age = self._schedule_block(date, offset)
        except errors.ApiError as e:
            # A day out of range is refused (400), not empty; only today must exist.
            if e.status != 400 or date == time.strftime("%Y-%m-%d", time.gmtime()):
                raise
            fetched, max_age = {}, None
        channels = {
            station: [_guide_entry(p) for p in progs if p.get("slot_type") == "schedule" and p.get("start_time")]
            for station, progs in fetched.items()
            if stations is None or station in stations
        }
        if path:
            guideblocks.store_block(path, stations, channels, max_age)
        return channels

    def details(self, kind, item_id):
        """Return the info page of a programme ("program") or a series ("series"); public, no login."""
        return self._api.call("/details/%s/%s" % (kind, quote(item_id, safe="")), "DETAILS", "DETAILS")


def _at(progs, when):
    """Return (programme, its end as a timestamp) of these on air at `when`; (None, None) if none."""
    stamp = isotime.iso(when)
    for p in progs:
        if p.get("start_time", "") <= stamp < p.get("end_time", ""):
            return p, isotime.stamp(p["end_time"])
    return None, None


def _guide_entry(p):
    return {k: p[k] for k in GUIDE_FIELDS if k in p}
