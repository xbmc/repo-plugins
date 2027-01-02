"""IPTV Manager: the Adult Swim 24/7 channels in Kodi's Live TV section.

https://github.com/add-ons/service.iptv.manager/wiki/Integration

IPTV Manager finds this add-on through the iptv.* settings and calls its two
addresses with port=N added. The add-on connects back to 127.0.0.1:N and
writes one JSON document: the channels (JSON-STREAMS) or the guide (JSON-EPG).
No dialog may open from here, and nothing written means "not this time".

Each channel is a 24/7 marathon of one show, so the guide is that show across
the window -- there is no separate per-channel schedule to read. Channels play
through the add-on, so the NGTV token is still fetched the usual way.
"""

import json
import re
import socket
import time
from urllib.parse import urlencode

PLUGIN = "plugin://plugin.video.aswim/"
GROUP = "Adult Swim"
BLOCK = 4 * 3600                     # guide block length, seconds
OFF_AIR = "Off Air"                 # Adult Swim broadcasts overnight only
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(text):
    return _CONTROL.sub("", text or "").strip()     # these break XMLTV and M3U


def _iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(at))


def channel_id(stream):
    return "aswim.%s" % stream["id"]


def channels(api):
    out, n = [], 0
    for s in api.simulcasts():              # the live TV feeds (need a sign-in), first
        n += 1
        out.append({"id": "aswim.%s" % s["slug"], "name": _clean(s["title"]), "logo": s.get("poster") or "",
                    "group": [GROUP], "preset": n,
                    "stream": PLUGIN + "?" + urlencode({"action": "play_simulcast", "id": s["media_id"]})})
    for s in api.live_streams():            # the 24/7 marathons
        n += 1
        out.append({"id": channel_id(s), "name": _clean(s["title"]), "logo": s.get("poster") or "",
                    "group": [GROUP], "preset": n,
                    "stream": PLUGIN + "?" + urlencode({"action": "play_live", "id": s["stream"]})})
    return {"version": 1, "streams": out}


def epg(api, hours=24, now=None):
    start = int((now or time.time()) // 3600 * 3600)
    end_window = start + hours * 3600
    guide = {}
    for s in api.simulcasts():              # real programme guide from the NGTV rundown
        rows = sorted((api.rundown(feed=s["feed"], window=hours * 3600, limit=400) if s["feed"] else []),
                      key=lambda p: p["start"])
        progs, cursor = [], start
        for p in rows:
            ps, pe = max(p["start"], cursor), min(p["stop"], end_window)
            if pe <= cursor:                # already past, or clipped away
                continue
            if ps > cursor:                 # nothing scheduled here: Adult Swim is off air
                progs.append({"start": _iso(cursor), "stop": _iso(ps), "title": OFF_AIR})
            entry = {"start": _iso(ps), "stop": _iso(pe),
                     "title": _clean(p["show"]) or _clean(p["title"])}
            sub = _clean(p["title"])
            if sub and sub != entry["title"]:
                entry["subtitle"] = sub
            if p["desc"]:
                entry["description"] = _clean(p["desc"])
            m = re.search(r"S(\d+):E(\d+)", p["episode"] or "")
            if m:
                entry["episode"] = "S%02dE%02d" % (int(m.group(1)), int(m.group(2)))
            progs.append(entry)
            cursor = pe
        if cursor < end_window:             # trailing off-air stretch
            progs.append({"start": _iso(cursor), "stop": _iso(end_window), "title": OFF_AIR})
        guide["aswim.%s" % s["slug"]] = progs
    for s in api.live_streams():            # marathons loop one show: that show across the window
        title, desc, poster = _clean(s["title"]), _clean(s.get("description")), s.get("poster") or ""
        progs = []
        for at in range(start, start + hours * 3600, BLOCK):
            entry = {"start": _iso(at), "stop": _iso(at + BLOCK), "title": title}
            if desc:
                entry["description"] = desc
            if poster:
                entry["image"] = poster
            progs.append(entry)
        guide[channel_id(s)] = progs
    return {"version": 1, "epg": guide}


def answer(port, build, log):
    """Connect first (they wait 10 s for that), then fetch and write."""
    with socket.create_connection(("127.0.0.1", int(port)), timeout=30) as conn:
        started = time.time()
        data = build()
        conn.settimeout(None)
        conn.sendall(json.dumps(data).encode("utf-8"))
    streams = data.get("streams")
    log("IPTV Manager: %s in %.1fs" % (
        "%d channels" % len(streams) if streams is not None else
        "%d channels, %d programmes" % (len(data["epg"]), sum(len(v) for v in data["epg"].values())),
        time.time() - started))
