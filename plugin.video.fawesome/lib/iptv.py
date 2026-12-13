"""IPTV Manager integration (same approach as plugin.video.starz / tubitv).

https://github.com/add-ons/service.iptv.manager/wiki/Integration

IPTV Manager finds this add-on through the iptv.* settings, then calls
plugin://plugin.video.fawesome/iptv/channels?port=N and .../iptv/epg?port=N.
Each call opens a TCP connection back to 127.0.0.1:N and writes a JSON
document: JSON-STREAMS for the channels, JSON-EPG for the guide.

The guide is one epg.php call per channel (~190), fetched a few at a time.
The socket is opened first: IPTV Manager gives up if the add-on has not
connected within ten seconds, and the guide takes longer than that.
"""

import json
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

VERSION = 1
TIMEOUT = 30
CHANNELS_ROUTE = "/iptv/channels"
EPG_ROUTE = "/iptv/epg"
PLUGIN = "plugin://plugin.video.fawesome/"
WORKERS = 8
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def send(port, produce):
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    conn.settimeout(TIMEOUT)
    try:
        conn.connect(("127.0.0.1", int(port)))
        conn.settimeout(None)
        conn.sendall(json.dumps(produce()).encode("utf-8"))
    finally:
        conn.close()


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean(text):
    # What reads this turns it into XMLTV; control characters break it.
    return _CONTROL.sub("", text or "").strip()


def channel_id(cid):
    return "fawesome.%s" % cid


def play_url(cid):
    return PLUGIN + "?action=play_live&id=%s" % cid


def channels(live):
    streams = []
    for ch in live.lineup():
        entry = {"id": channel_id(ch["id"]), "name": _clean(ch["name"]),
                 "stream": play_url(ch["id"]), "group": "Fawesome"}
        if ch.get("logo"):
            entry["logo"] = ch["logo"]
        if ch.get("genre"):
            entry["group"] = ["Fawesome", "Fawesome " + ch["genre"]]
        streams.append(entry)
    return {"version": VERSION, "streams": streams}


def _programmes(live, ch, log):
    try:
        progs = live.guide(ch)
    except Exception as exc:  # noqa: BLE001  one channel never sinks the guide
        log("IPTV EPG %s: %r" % (ch["id"], exc))
        return []
    out = []
    for p in progs:
        entry = {"start": _iso(p["start"]), "stop": _iso(p["stop"]), "title": _clean(p["title"]) or ch["name"]}
        if p.get("description"):
            entry["description"] = _clean(p["description"])
        if p.get("genre"):
            entry["genre"] = _clean(p["genre"])
        if p.get("image"):
            entry["image"] = p["image"]
        # No per-programme "stream": Kodi would mark every programme as
        # playable (catch-up). Only what is on now plays, via the channel.
        out.append(entry)
    return out


def epg(live, log=lambda m: None):
    lineup = live.lineup()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(lambda ch: _programmes(live, ch, log), lineup))
    return {"version": VERSION, "epg": {channel_id(ch["id"]): progs for ch, progs in zip(lineup, results)}}


def handle(argv0, port, live, log=lambda m: None):
    """Answer an IPTV Manager call. True when argv0 was one of its routes."""
    route = "/" + argv0.split("://", 1)[-1].split("/", 1)[-1].rstrip("/")
    if route not in (CHANNELS_ROUTE, EPG_ROUTE):
        return False
    if not port:
        log("IPTV Manager call without a port: %s" % argv0)
        return True
    started, outcome = time.time(), {}

    def produce():
        data = channels(live) if route == CHANNELS_ROUTE else epg(live, log)
        if "streams" in data:
            outcome["what"] = "%d channels" % len(data["streams"])
        else:
            outcome["what"] = "%d channels, %d programmes" % (
                len(data["epg"]), sum(len(v) for v in data["epg"].values()))
        return data

    try:
        send(port, produce)
    finally:
        log("IPTV Manager: served %s: %s in %.1fs" % (
            route, outcome.get("what", "FAILED"), time.time() - started))
    return True
