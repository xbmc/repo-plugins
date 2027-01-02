"""IPTV Manager and IPTV Merge: Spectrum's channels in Kodi's TV section.

https://github.com/add-ons/service.iptv.manager/wiki/Integration

They find this add-on through the iptv.* settings and call its two addresses
with port=N added. The add-on connects back to 127.0.0.1:N and writes one JSON
document: JSON-STREAMS (the channels) or JSON-EPG (the guide). No dialog may
open from here, and nothing written means "not this time". Channels play
through the add-on, so a parental PIN is still asked for.
"""

import json
import re
import socket
import time
from urllib.parse import urlencode

PLUGIN = "plugin://plugin.video.spectrum/"
GROUP = "Spectrum TV"
STEP = 6                             # hours of guide per request, as the website asks
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(text):
    return _CONTROL.sub("", text or "").strip()     # these break XMLTV and M3U


def _iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(at))


def channel_id(c):
    return "spectrum.%s" % c["id"]


def lineup(api, favourites_only=False):
    """The channels to offer, by number."""
    chans = sorted(api.playable_channels(), key=lambda c: c["number"] or 99999)
    if favourites_only:
        wanted = set(api.favourite_channels())
        chans = [c for c in chans if c["tmsId"] in wanted]
    return chans


def channels(api, favourites_only=False):
    out = []
    for c in lineup(api, favourites_only):
        entry = {"id": channel_id(c), "name": _clean(c["name"]), "logo": c["logo"],
                 "group": [GROUP] + ["%s: %s" % (GROUP, _clean(g)) for g in c["genres"][:1]],
                 "stream": PLUGIN + "?" + urlencode({"action": "play_live", "id": c["id"], "name": c["name"],
                                                     "image": c["logo"]})}
        if c["number"]:
            entry["preset"] = c["number"]
        out.append(entry)
    return {"version": 1, "streams": out}


def epg(api, favourites_only=False, hours=24, now=None):
    chans = lineup(api, favourites_only)
    ids = sorted({c["tmsId"] for c in chans if c["tmsId"]})
    start = int((now or time.time()) // 3600 * 3600)
    found = {}
    for at in range(start, start + hours * 3600, STEP * 3600):
        for tms, progs in api.guide(ids, hours=STEP, start=at).items():
            for p in progs:                    # a show over the edge comes twice
                if p["start"] and p["duration"]:
                    found.setdefault(tms, {})[p["start"]] = p
    guide = {}
    for c in chans:
        out, end = [], 0
        for p in sorted(found.get(c["tmsId"], {}).values(), key=lambda p: p["start"]):
            if p["start"] < end:
                continue
            end = p["start"] + p["duration"]
            entry = {"start": _iso(p["start"]), "stop": _iso(end), "title": _clean(p["title"]) or _clean(c["name"])}
            if p["episode_title"] and p["episode_title"] != p["title"]:
                entry["subtitle"] = _clean(p["episode_title"])
            if p["desc"]:
                entry["description"] = _clean(p["desc"])
            if p["season"] and p["episode"]:
                entry["episode"] = "S%02dE%02d" % (p["season"], p["episode"])
            if p["genres"]:
                entry["genre"] = _clean(p["genres"][0])
            if p["image"]:
                entry["image"] = p["image"]
            out.append(entry)
        if out:
            guide[channel_id(c)] = out
    return {"version": 1, "epg": guide}


def answer(port, build, log):
    """Connect first (they wait 10 s for that), then fetch and write."""
    with socket.create_connection(("127.0.0.1", int(port)), timeout=30) as conn:
        started = time.time()
        data = build()
        conn.settimeout(None)
        conn.sendall(json.dumps(data).encode("utf-8"))
    what = data.get("streams")
    log("IPTV Manager: %s in %.1fs" % ("%d channels" % len(what) if what is not None else "%d channels, %d programmes" % (
        len(data["epg"]), sum(len(v) for v in data["epg"].values())), time.time() - started))
