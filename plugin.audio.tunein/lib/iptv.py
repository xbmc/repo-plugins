"""IPTV Manager integration: TuneIn stations as Kodi PVR radio channels.

https://github.com/add-ons/service.iptv.manager/wiki/Integration

IPTV Manager (and IPTV Merge) finds this add-on through the iptv.* settings,
then calls plugin://plugin.audio.tunein/iptv/channels?port=N and
.../iptv/epg?port=N. Each call opens a TCP connection back to 127.0.0.1:N and
writes a JSON document: JSON-STREAMS for the channels, JSON-EPG for the guide.
Channels marked "radio" go to Kodi's Radio section, not TV.

Which stations: My Favourites, local radio, or both (setting). The guide is
the station's own show schedule, which TuneIn has for some stations (mostly
talk, news and sports); the others, and the gaps, show as the station itself.
"""

import json
import re
import socket
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from lib import kodiutils as ku
from lib.api import OPML, ApiError, flatten, guide_id_of

VERSION = 1
TIMEOUT = 30
CHANNELS_ROUTE = "/iptv/channels"
EPG_ROUTE = "/iptv/epg"
PLUGIN = "plugin://plugin.audio.tunein/"
GROUP = "TuneIn"
DAYS = 2                    # the guide: today and this many days after
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(text):
    # What reads this turns it into XMLTV / M3U; control characters break it.
    return _CONTROL.sub("", text or "").strip()


def _channel(outline, group):
    """A station (or the listener's own stream address) as a channel; None
    for anything else (shows, folders)."""
    gid, name = guide_id_of(outline), _clean(outline.get("text"))
    image, url = outline.get("image") or "", outline.get("URL") or ""
    if outline.get("type") == "audio" and gid.startswith("s"):
        cid, params = gid, {"action": "play", "id": gid}
    elif outline.get("item") == "url" and url.startswith(("http://", "https://")):
        key = ku.url_key(url)
        cid, params = "url" + key, {"action": "play_url", "key": key}
    else:
        return None
    params.update({"name": name, "image": image})
    entry = {"id": "tunein.%s" % cid, "name": name, "radio": True, "group": [group],
             "stream": PLUGIN + "?" + urllib.parse.urlencode(params)}
    if image:
        entry["logo"] = image
    return entry, (gid if cid == gid else ""), _clean(outline.get("subtext"))


def lineup(api, source, favourites):
    """[(channel, station id or "", line about it)] for source: 'mine',
    'local' or 'both'. favourites: returns the listener's outlines."""
    out, seen = [], set()

    def add(outlines, group):
        for o in outlines:
            got = _channel(o, group)
            if got and got[0]["id"] not in seen:
                seen.add(got[0]["id"])
                out.append(got)

    if source in ("mine", "both"):
        try:
            add(favourites(), "%s: My Favourites" % GROUP)
        except ApiError:
            if source == "mine":      # else local radio still lists
                raise
    if source in ("local", "both"):
        _title, body = api.browse(OPML + "Browse.ashx?c=local")
        add([o for _section, o in flatten(body)], "%s: Local Radio" % GROUP)
    return out


def _iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def guide(name, about, shows, start, stop):
    """Programmes from start to stop (datetimes, UTC): the schedule's shows,
    and the station itself where there is none."""
    progs, at = [], start

    def station(until):
        nonlocal at
        while at < until:             # day-sized pieces, so each day shows one
            nxt = min(until, at.replace(hour=0, minute=0, second=0) + timedelta(days=1))
            p = {"start": _iso(at), "stop": _iso(nxt), "title": name}
            if about:
                p["description"] = about
            progs.append(p)
            at = nxt

    for show in sorted(shows, key=lambda s: s["start"]):
        begin, end = max(show["start"], at), min(show["stop"], stop)
        if end <= begin or not _clean(show["title"]):
            continue
        station(begin)
        p = {"start": _iso(begin), "stop": _iso(end), "title": _clean(show["title"]), "description": name}
        if show["image"]:
            p["image"] = show["image"]
        progs.append(p)
        at = end
    station(stop)
    return progs


def channels(api, source, favourites):
    return {"version": VERSION, "streams": [c for c, _gid, _about in lineup(api, source, favourites)]}


def epg(api, source, favourites):
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    stop = start + timedelta(days=DAYS + 1)
    stations = lineup(api, source, favourites)

    def shows(gid):
        try:
            return api.schedule(gid, start, stop) if gid else []
        except ApiError:
            return []                 # the station itself, then

    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(shows, [gid for _c, gid, _about in stations]))
    return {"version": VERSION, "epg": {c["id"]: guide(c["name"], about, s, start, stop)
                                        for (c, _gid, about), s in zip(stations, found)}}


def send(port, produce):
    # Connect first: IPTV Manager gives up if the add-on has not connected
    # within ten seconds.
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    conn.settimeout(TIMEOUT)
    try:
        conn.connect(("127.0.0.1", int(port)))
        conn.settimeout(None)
        conn.sendall(json.dumps(produce()).encode("utf-8"))
    finally:
        conn.close()


def handle(base, port, api, source, favourites, log):
    """Answer an IPTV Manager call. True when base was one of its routes."""
    route = "/" + base.split("://", 1)[-1].partition("/")[2].rstrip("/")
    if route not in (CHANNELS_ROUTE, EPG_ROUTE):
        return False
    api.timeout = (3, 5)      # in the background: Kodi's exit waits for a running request
    if not port:
        log("IPTV Manager call without a port")
        return True
    started, outcome = time.time(), {}

    def produce():
        if route == CHANNELS_ROUTE:
            data = channels(api, source, favourites)
            outcome["what"] = "%d radio channels" % len(data["streams"])
        else:
            data = epg(api, source, favourites)
            outcome["what"] = "%d channels, %d programmes" % (len(data["epg"]),
                                                              sum(len(v) for v in data["epg"].values()))
        return data

    try:
        send(port, produce)
    finally:
        log("IPTV Manager: served %s: %s in %.1fs" % (route, outcome.get("what", "FAILED"), time.time() - started))
    return True
