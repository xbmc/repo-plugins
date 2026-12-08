"""IPTV Manager integration: iHeart stations as Kodi PVR radio channels.

https://github.com/add-ons/service.iptv.manager/wiki/Integration

IPTV Manager finds this add-on through the iptv.* settings, then calls
plugin://plugin.audio.iheart/iptv/channels?port=N and .../iptv/epg?port=N.
Each call opens a TCP connection back to 127.0.0.1:N and writes a JSON
document: JSON-STREAMS for the channels, JSON-EPG for the guide. Channels
marked "radio" go to Kodi's Radio section, not TV.

Which stations: My Stations (followed), the stations of my city, or both
(setting). The guide is each station's real song lineup from iHeart's live
metadata: the songs it played (about the last half day) and the one on air
when IPTV Manager refreshed. Ad and DJ breaks, talk stations, and the time
after the last known song show as the station itself (iHeart publishes no
upcoming songs, and its show schedules are not reachable from outside its
station sites).
"""

import json
import re
import socket
import time
from datetime import datetime, timezone

VERSION = 1
TIMEOUT = 30
CHANNELS_ROUTE = "/iptv/channels"
EPG_ROUTE = "/iptv/epg"
PLUGIN = "plugin://plugin.audio.iheart/"
GROUP = "iHeartRadio"
MAX_CITY = 150  # a big city has ~100 stations; enough without flooding the list
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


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


def _clean(text):
    # What reads this turns it into XMLTV / M3U; control characters break it.
    return _CONTROL.sub("", text or "").strip()


def channel_id(sid):
    return "iheart.%s" % sid


def lineup(api, source, market=None):
    """[(station, group)] for source: 'mine', 'city' or 'both'. market: the
    home city's id, else the nearest city."""
    out, seen = [], set()

    def add(stations, group):
        for st in stations:
            sid = str(st.get("id") or "")
            if sid and sid not in seen:
                seen.add(sid)
                out.append((st, group))

    if source in ("mine", "both"):
        try:
            add(api.my_stations(), "%s: My Stations" % GROUP)
        except Exception:  # noqa: BLE001  the city still lists without follows
            if source == "mine":
                raise
    if source in ("city", "both"):
        name = ""
        if not market:
            near = api.markets(nearby=True)
            if near:
                market, name = near[0]["marketId"], near[0].get("city", "")
        if market:
            found, total, offset = [], 1, 0
            while offset < min(total, MAX_CITY):
                page, total = api.stations(market=market, offset=offset)
                if not page:
                    break
                found += page
                offset += len(page)
            if not name:
                name = next((m.get("city") for st in found[:1] for m in st.get("markets") or [] if m.get("city")), "")
            add(found, "%s: %s" % (GROUP, name) if name else GROUP)
    return out


def channels(api, source, market=None, logo=lambda st: ""):
    streams = []
    for st, group in lineup(api, source, market):
        entry = {"id": channel_id(st["id"]), "name": _clean(st.get("name")), "radio": True,
                 "stream": PLUGIN + "?action=play&id=%s" % st["id"], "group": [group]}
        if logo(st):
            entry["logo"] = logo(st)
        streams.append(entry)
    return {"version": VERSION, "streams": streams}


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def station_guide(st, songs, start, stop, image=lambda u: u):
    """Programmes for one station from start to stop (epoch seconds): its
    songs as they played (and the one on air), and between them -- ads, DJ
    talk, and everything after the last known song -- the station itself."""
    name = _clean(st.get("name"))
    desc = " · ".join(x for x in (st.get("description"), " ".join(
        x for x in (st.get("freq"), st.get("band")) if x)) if x)
    genres = [g.get("name") for g in st.get("genres") or [] if g.get("name")]

    def block(a, b):
        out = []
        while a < b:  # day-sized pieces, so a guide shows them on each day
            nxt = min(b, (a // 86400 + 1) * 86400)
            p = {"start": _iso(a), "stop": _iso(nxt), "title": name}
            if desc:
                p["description"] = _clean(desc)
            if genres:
                p["genre"] = _clean(genres[0])
            out.append(p)
            a = nxt
        return out

    progs, t = [], start
    for song in sorted(songs, key=lambda x: x["startTime"]):
        a, b = int(song["startTime"]), int(song["endTime"])
        if b <= t or a >= stop:
            continue
        a = max(a, t)
        if a - t > 60:
            progs += block(t, a)
        elif progs and a > t:  # a few seconds' gap: close it
            a = t
        p = {"start": _iso(a), "stop": _iso(b), "title": _clean("%s - %s" % (song.get("artist") or "", song.get("title") or "")).strip(" -")}
        extra = " · ".join(x for x in (song.get("album"), name) if x)
        if extra:
            p["description"] = _clean(extra)
        if song.get("imagePath"):
            p["image"] = image(song["imagePath"])
        if genres:
            p["genre"] = _clean(genres[0])
        progs.append(p)
        t = b
    progs += block(t, stop)
    return progs


def epg(api, source, market=None, days=2, image=lambda u: u, workers=8):
    """Each station's real song lineup (about the last half day, and the
    song on air when IPTV Manager refreshed), the station itself around
    and after it."""
    from concurrent.futures import ThreadPoolExecutor
    now = int(time.time())
    start = (now // 86400 - 1) * 86400
    stop = (now // 86400 + days) * 86400
    stations = [st for st, _group in lineup(api, source, market)]
    with ThreadPoolExecutor(workers) as pool:
        histories = list(pool.map(lambda st: api.track_history(st["id"]), stations))
    return {"version": VERSION, "epg": {channel_id(st["id"]): station_guide(st, songs, start, stop, image)
                                        for st, songs in zip(stations, histories)}}


def handle(argv0, port, api, source, market=None, logo=lambda st: "", log=lambda m: None, image=lambda u: u):
    """Answer an IPTV Manager call. True when argv0 was one of its routes."""
    route = "/" + argv0.split("://", 1)[-1].split("/", 1)[-1].rstrip("/")
    if route not in (CHANNELS_ROUTE, EPG_ROUTE):
        return False
    if not port:
        log("IPTV Manager call without a port: %s" % argv0)
        return True
    started, outcome = time.time(), {}

    def produce():
        if route == CHANNELS_ROUTE:
            data = channels(api, source, market, logo)
            outcome["what"] = "%d radio channels" % len(data["streams"])
        else:
            data = epg(api, source, market, image=image)
            outcome["what"] = "%d channels, %d programmes" % (len(data["epg"]), sum(len(v) for v in data["epg"].values()))
        return data

    try:
        send(port, produce)
    finally:
        log("IPTV Manager: served %s: %s in %.1fs" % (route, outcome.get("what", "FAILED"), time.time() - started))
    return True
