"""IPTV Manager integration (same approach as plugin.video.fawesome / tubitv).

https://github.com/add-ons/service.iptv.manager/wiki/Integration

IPTV Manager finds this add-on through the iptv.* settings, then calls
plugin://plugin.video.shoutfactorytv/iptv/channels?port=N and .../iptv/epg?port=N.
Each call opens a TCP connection back to 127.0.0.1:N and writes a JSON
document: JSON-STREAMS for the channels, JSON-EPG for the guide.

Shout! TV's guide is one paged call for every channel (/api/v4/epg), so
unlike Fawesome there is no per-channel fan-out.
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
PLUGIN = "plugin://plugin.video.shoutfactorytv/"
GROUP = "Shout! TV"
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def send(port, produce):
    # Connect first: IPTV Manager gives up if the add-on has not connected
    # within ten seconds, and the guide can take longer than that.
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    conn.settimeout(TIMEOUT)
    try:
        conn.connect(("127.0.0.1", int(port)))
        conn.settimeout(None)
        conn.sendall(json.dumps(produce()).encode("utf-8"))
    finally:
        conn.close()


def _clean(text):
    # What reads this turns it into XMLTV; control characters break it.
    return _CONTROL.sub("", text or "").strip()


def _iso(value):
    """A programme time (ISO string or epoch ms) -> ISO 8601 UTC."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value or "").replace(".000Z", "Z")


def channel_id(event_id):
    return "shouttv.%s" % event_id


def play_url(event_id):
    return PLUGIN + "?action=play_live&id=%s" % event_id


def channels(api):
    streams = []
    for ch in api.channels():
        entry = {"id": channel_id(ch["id"]), "name": _clean(ch["name"]), "stream": play_url(ch["id"]),
                 "group": GROUP}
        if ch.get("logo"):
            entry["logo"] = ch["logo"]
        streams.append(entry)
    return {"version": VERSION, "streams": streams}


def programme(p, fallback=""):
    entry = {"start": _iso(p.get("startDate")), "stop": _iso(p.get("endDate")),
             "title": _clean(p.get("episode") or p.get("title") or p.get("programmeTitle")) or fallback}
    if p.get("description"):
        entry["description"] = _clean(p["description"])
    if p.get("thumbnailUrl"):
        entry["image"] = p["thumbnailUrl"]
    # No per-programme "stream": Kodi would mark every programme as playable
    # (catch-up). Only what is on now plays, via the channel.
    return entry


def epg(api, log=lambda m: None):
    lineup = api.channels()
    try:
        guide = api.guide()
    except Exception as exc:  # noqa: BLE001  channels still list without a guide
        log("IPTV EPG: %r" % exc)
        guide = {}
    out = {}
    for ch in lineup:
        progs = guide.get(ch.get("channel")) or []
        if not progs and ch.get("now"):
            progs = [ch["now"]]               # at least what is on now
        out[channel_id(ch["id"])] = [programme(p, ch["name"]) for p in progs
                                     if p.get("startDate") and p.get("endDate")]
    return {"version": VERSION, "epg": out}


def handle(argv0, port, api, log=lambda m: None):
    """Answer an IPTV Manager call. True when argv0 was one of its routes."""
    route = "/" + argv0.split("://", 1)[-1].split("/", 1)[-1].rstrip("/")
    if route not in (CHANNELS_ROUTE, EPG_ROUTE):
        return False
    if not port:
        log("IPTV Manager call without a port: %s" % argv0)
        return True
    started, outcome = time.time(), {}

    def produce():
        data = channels(api) if route == CHANNELS_ROUTE else epg(api, log)
        if "streams" in data:
            outcome["what"] = "%d channels" % len(data["streams"])
        else:
            outcome["what"] = "%d channels, %d programmes" % (
                len(data["epg"]), sum(len(v) for v in data["epg"].values()))
        return data

    try:
        send(port, produce)
    finally:
        log("IPTV Manager: served %s: %s in %.1fs" % (route, outcome.get("what", "FAILED"), time.time() - started))
    return True
