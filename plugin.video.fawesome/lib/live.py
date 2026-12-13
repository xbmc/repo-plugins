"""Fawesome's live channels -- the line-up the Fawesome TV apps show.

The website has none; the Android TV app (19.7) gets them from Future
Today's API with the app's own public client ids (GlobalObject.initApis),
no account and no token header. Confirmed live from GitHub's runners, see
docs/recon.md "Live TV":

* index.php -> "Home" -> its row with row_type "live"
  (recipes.php?searchType=live&keys=46053): ~190 channels, 20 a page,
  start-index = page number, like the rest of the API.
* Each channel's video_url is its HLS stream (Amagi and similar playouts,
  no DRM); its epg_url (epg.php) answers {"channel": {...}, "epg": [...]}
  with about two days of programmes: title, description, image, category,
  rating, start_time (epoch s), duration (s).
"""

import json
import os
import re
import time
import uuid

import requests

BASE = "https://rapi.ifood.tv/"
# The Android TV app's public client ids (not secrets, not tied to a user).
APP = {"appId": "7", "siteId": "1285", "auth-token": "1216525", "version": "sv6.0"}
# Where the line-up was on 2026-11-29; used when the Home row cannot be found.
FALLBACK_ROW = BASE + "recipes.php?searchType=live&keys=46053"
UA = "okhttp/4.9.2"
LINEUP_TTL = 6 * 3600
MAX_PAGES = 30

# Ad / device macros the app fills before playback
# (Utilities.replaceWURLMacros, replaceVastTagURL). Anything left is blanked.
_MACRO = re.compile(r"\[[A-Za-z_:]+\]|%5B[A-Za-z_:]+%5D", re.I)


class LiveError(Exception):
    pass


def device_id(seed):
    """The app sends ANDROID_ID: 16 hex characters. Derived from the add-on's
    own device id so it stays the same across runs."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "fawesome-live:" + str(seed)).hex[:16]


def fill_macros(url, did):
    rep = {"[WURL:DEVICELANGUAGE]": "English", "[US_PRIVACY]": "1---", "[FT_US_PRIVACY]": "1---",
           "[WURL:NAME]": "Fawesome", "[WURL:BUNDLE]": "com.future.moviesByFawesomeAndroidTV",
           "[WURL:OPT]": "0", "[WURL:IFA]": str(uuid.uuid4()), "[FT_DID]": did}
    for k, v in rep.items():
        url = url.replace(k, v)
    return _MACRO.sub("", url).replace(" ", "%20")


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _text(v):
    v = "" if v is None else str(v).strip()
    return "" if v in ("None", "null") else v


class LiveApi(object):

    def __init__(self, seed, cache_dir=None, log=None):
        self.did = device_id(seed)
        self.cache = os.path.join(cache_dir, "live_lineup.json") if cache_dir else None
        self.log = log or (lambda m: None)
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA

    # -- HTTP ---------------------------------------------------------------

    def _get(self, url, **extra):
        if not url.startswith("http"):
            url = BASE + url
        params = dict((k, v) for k, v in APP.items() if k + "=" not in url)
        if "deviceId=" not in url:
            params["deviceId"] = self.did
        params.update(extra)
        r = self.s.get(url, params=params, timeout=20)
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            raise LiveError("not JSON from %s" % url.split("?", 1)[0])
        if isinstance(data, dict) and data.get("status") == "fail":
            raise LiveError("%s: %s" % (url.split("?", 1)[0], (data.get("data") or {}).get("description")))
        return data

    # -- line-up ------------------------------------------------------------

    def _row_url(self):
        """The Home section's live row, found the way the app finds it."""
        try:
            for sec in self._get("index.php").get("channels") or []:
                if _text(sec.get("name") or sec.get("title")).lower() == "home" and sec.get("url"):
                    for row in self._get(sec["url"]).get("channels") or []:
                        if row.get("row_type") == "live" and row.get("url"):
                            return row["url"]
        except (requests.RequestException, LiveError) as exc:
            self.log("live: Home row lookup failed: %r" % (exc,))
        return FALLBACK_ROW

    def _fetch_lineup(self):
        url, out, seen, size = self._row_url(), [], set(), 0
        for page in range(MAX_PAGES):
            try:
                data = self._get(url, **{"start-index": page})
            except LiveError:
                # Past the last page the API answers "No Recipe found".
                if page:
                    break
                raise
            items = data.get("results") or []
            if isinstance(items, dict):
                items = list(items.values())
            for it in items:
                ch = channel_from(it)
                if ch and ch["id"] not in seen:
                    seen.add(ch["id"])
                    out.append(ch)
            # Page size from the first page (the last one is short).
            size = size or len(items)
            if not items or (page + 1) * max(size, 1) >= _num(data.get("count")):
                break
        if not out:
            raise LiveError("no live channels")
        return out

    def lineup(self, fresh=False):
        """[{id, name, description, genre, logo, fanart, video_url, epg_url}],
        cached for a few hours (IPTV Manager and the channel list both use it)."""
        if self.cache and not fresh:
            try:
                with open(self.cache) as f:
                    cached = json.load(f)
                if time.time() - cached.get("at", 0) < LINEUP_TTL and cached.get("channels"):
                    return cached["channels"]
            except (IOError, OSError, ValueError):
                pass
        chans = self._fetch_lineup()
        if self.cache:
            try:
                with open(self.cache, "w") as f:
                    json.dump({"at": time.time(), "channels": chans}, f)
            except (IOError, OSError):
                pass
        return chans

    def channel(self, cid):
        for fresh in (False, True):
            for ch in self.lineup(fresh=fresh):
                if ch["id"] == str(cid):
                    return ch
        raise LiveError("channel %s not found" % cid)

    # -- playback and guide -------------------------------------------------

    def stream(self, ch):
        url = ch.get("video_url") or ""
        if not url.startswith("http"):
            raise LiveError("channel %s has no stream" % ch.get("id"))
        return fill_macros(url, self.did)

    def guide(self, ch):
        """The channel's programmes, oldest first: [{start, stop (epoch s),
        title, description, image, genre, rating}]."""
        if not ch.get("epg_url"):
            return []
        data = self._get(ch["epg_url"])
        progs = data.get("epg") if isinstance(data, dict) else data
        out = []
        for p in progs or []:
            if not isinstance(p, dict):
                continue
            start, dur = _num(p.get("start_time")), _num(p.get("duration"))
            if not start or dur <= 0:
                continue
            out.append({"start": start, "stop": start + dur, "title": _text(p.get("title")),
                        "description": _text(p.get("description")), "image": _text(p.get("image")),
                        "genre": _text(p.get("category")), "rating": _text(p.get("rating"))})
        out.sort(key=lambda p: p["start"])
        return out


def channel_from(item):
    """A line-up entry from one API result, or None when it is not a live channel."""
    if item.get("feed_type") != "live" and item.get("actiontype") != "live":
        return None
    cid = _text(item.get("node_id") or item.get("id"))
    if not cid:
        return None
    return {"id": cid, "name": _text(item.get("title")) or cid,
            "description": _text(item.get("description")),
            "genre": _text(item.get("primary_genre")),
            "logo": _text(item.get("squareIcon")) or _text(item.get("main_picture")),
            "fanart": _text(item.get("hero_image")) or _text(item.get("bg_image_landscape")),
            "video_url": _text(item.get("video_url")) or _text(item.get("url")),
            "epg_url": _text(item.get("epg_url"))}


def now_on(programmes, now=None):
    now = now or time.time()
    for p in programmes:
        if p["start"] <= now < p["stop"]:
            return p
    return None
