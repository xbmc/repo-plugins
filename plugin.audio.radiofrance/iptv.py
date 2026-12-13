"""Kodi PVR support: the live radios as an M3U playlist and their programme guide as XMLTV, for IPTV Simple.

Radio France publishes a programme grid per station and day (`/<station>/grille-programmes?date=DD-MM-YYYY`,
a "radio day" runs from 05:00 to about 04:00 the next day). This module turns the home page's radios and
those grids into the two files IPTV Simple reads. Every programme that can be played back gets a
`catchup-id` (a plugin URL), which IPTV Simple's `catchup="vod"` mode plays from the guide: past programmes
through the site's player endpoint, the one on air (or just finished) from its start through the stream's
timeshift. See README.md for how to point IPTV Simple at the files.
"""
import datetime
import os
from urllib.parse import urlencode

from utils import RADIOFRANCE_PAGE, TIMESHIFT_LOOKBACK, Model, image_src, live_url, typename

PLUGIN_URL = "plugin://plugin.audio.radiofrance/"
CHANNEL_SUFFIX = ".radiofrance"
GROUP = "Radio France"
MAX_PROGRAMME = 6 * 3600   # a longer step between two programmes means a day is missing from the guide
LAST_PROGRAMME = 3600      # length given to the last programme when the grid does not say
M3U_NAME, XMLTV_NAME = "radiofrance.m3u", "radiofrance.xml"


# ------------------------------------------------------------------------------------------------ time
def _last_sunday(year, month):
    last_day = datetime.date(year, month, 31)  # March and October both have 31 days
    return last_day - datetime.timedelta(days=(last_day.weekday() + 1) % 7)


def paris_utc_offset(timestamp):
    """Seconds between UTC and Paris time at `timestamp`: CET (+1 h), or CEST (+2 h) from the last Sunday
    of March to the last Sunday of October, both switching at 01:00 UTC (no time zone database needed)."""
    year = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).year
    utc = datetime.timezone.utc
    summer_start = datetime.datetime(year, 3, _last_sunday(year, 3).day, 1, tzinfo=utc).timestamp()
    summer_end = datetime.datetime(year, 10, _last_sunday(year, 10).day, 1, tzinfo=utc).timestamp()
    return 7200 if summer_start <= timestamp < summer_end else 3600


def paris_date(timestamp):
    return datetime.datetime.fromtimestamp(timestamp + paris_utc_offset(timestamp), datetime.timezone.utc).date()


def xmltv_time(timestamp):
    return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).strftime("%Y%m%d%H%M%S +0000")


# (not xml.sax.saxutils: importing it imports urllib.request and ssl, ~20 ms of start-up for two small functions)
def escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def quoteattr(text):
    return '"' + escape(text).replace('"', "&quot;").replace("\n", "&#10;").replace("\r", "&#13;").replace("\t", "&#9;") + '"'


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) and value.strip() else ""


# ------------------------------------------------------------------------------------------------ channels
def channels_from_page(page):
    """The live radios of the home page: [{id, name, logo, lookup (stream lookup url), href, grid}]."""
    found = {}

    def walk(node):
        if isinstance(node, dict):
            if typename(node) == Model.BRAND.name and node.get("id") is not None and isinstance(node.get("brand"), str):
                found.setdefault(str(node["id"]), node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(page)
    channels = []
    for brand_id, node in sorted(found.items(), key=lambda item: (not item[0].isdigit(), int(item[0]) if item[0].isdigit() else 0)):
        props = node.get("titleProps") if isinstance(node.get("titleProps"), dict) else {}
        href = _text(props.get("href")) or _text(node.get("href"))
        href = "/" + href.strip("/") if href else ""
        channels.append({
            "id": node["brand"] + CHANNEL_SUFFIX,
            "name": _text(node.get("title")) or _text(props.get("title")) or node["brand"],
            "logo": image_src(node.get("visual")),
            "lookup": live_url(brand_id),
            "href": href,
            "grid": href.count("/") == 1,  # "/franceinter" has a grid; "/podcasts/enfants" is not a station page
        })
    return channels


# ------------------------------------------------------------------------------------------------ guide
def grid_url(href, day=None):
    url = f"{RADIOFRANCE_PAGE}{href}/grille-programmes/__data.json"
    return url + f"?date={day:%d-%m-%Y}" if day else url


def programmes_from_grid(page):
    """The programmes of one grid page: [{start, title, subtitle, image, player, audio, duration}]."""
    content = page.get("content") if isinstance(page, dict) else None
    programmes = []
    for entry in (content or {}).get("programs") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("startTimeUnix"), (int, float)):
            continue
        props = entry.get("titleProps") if isinstance(entry.get("titleProps"), dict) else {}
        title = _text(props.get("title")) or _text(entry.get("title"))
        if not title:
            continue
        subtitle = _text(props.get("text"))
        manifestation = entry.get("manifestation") if isinstance(entry.get("manifestation"), dict) else {}
        programmes.append({
            "start": int(entry["startTimeUnix"]),
            "title": title,
            "subtitle": subtitle if subtitle != title else "",
            "image": image_src(entry.get("visual")),
            "player": _text(entry.get("playerId")),  # the key of the site's player endpoint (transistor/aod/<playerId>)
            "audio": bool(entry.get("hasManifestationAudio")),
            "duration": int(manifestation.get("duration") or 0),
        })
    return programmes


def timeline(days):
    """Programmes of several days as one gapless list: each one ends when the next starts."""
    by_start = {}
    for day in days:
        for programme in day:
            by_start.setdefault(programme["start"], programme)
    items = [dict(by_start[start]) for start in sorted(by_start)]
    for index, item in enumerate(items):
        step = items[index + 1]["start"] - item["start"] if index + 1 < len(items) else None
        item["stop"] = item["start"] + step if step is not None and 0 < step <= MAX_PROGRAMME \
            else item["start"] + (item["duration"] or LAST_PROGRAMME)
    return [item for item in items if item["stop"] > item["start"]]


def catchup_id(channel, programme, now, lookback=TIMESHIFT_LOOKBACK):
    """Plugin URL that plays a programme (IPTV Simple `catchup="vod"`), or None when it cannot be played yet
    or any more: it must have started, and either its audio be published, or part of it still be within the
    stream's history (it ended less than `lookback` seconds ago). replay() in default.py tries the published
    audio first, then the stream from the programme's start, or from the earliest point the stream allows."""
    if programme["start"] > now or not programme["player"]:
        return None
    end = programme.get("stop") or programme["start"]
    if not programme["audio"] and now - end > lookback:
        return None
    query = {"mode": "replay", "player": programme["player"], "start": programme["start"]}
    if programme.get("stop"):
        query["stop"] = programme["stop"]
    query["url"] = channel["lookup"]
    return PLUGIN_URL + "?" + urlencode(query)


# ------------------------------------------------------------------------------------------------ files
def m3u(channels):
    lines = ["#EXTM3U"]
    for channel in channels:
        attributes = {"tvg-id": channel["id"], "tvg-name": channel["name"], "tvg-logo": channel["logo"] or "",
                      "group-title": GROUP, "radio": "true", "catchup": "vod"}
        rendered = " ".join(f'{key}="{value.replace(chr(34), chr(39))}"' for key, value in attributes.items() if value)
        lines.append(f"#EXTINF:-1 {rendered},{channel['name']}")
        lines.append(PLUGIN_URL + "?" + urlencode({"mode": "brand", "url": channel["lookup"]}))
    return "\n".join(lines) + "\n"


def xmltv(channels, timelines, now, lookback=TIMESHIFT_LOOKBACK):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="plugin.audio.radiofrance">']
    for channel in channels:
        out.append(f"  <channel id={quoteattr(channel['id'])}>")
        out.append(f"    <display-name lang=\"fr\">{escape(channel['name'])}</display-name>")
        if channel["logo"]:
            out.append(f"    <icon src={quoteattr(channel['logo'])}/>")
        out.append("  </channel>")
    for channel in channels:
        for programme in timelines.get(channel["id"], []):
            attributes = f'start="{xmltv_time(programme["start"])}" stop="{xmltv_time(programme["stop"])}" channel={quoteattr(channel["id"])}'
            replay = catchup_id(channel, programme, now, lookback)
            if replay:
                attributes += f" catchup-id={quoteattr(replay)}"
            out.append(f"  <programme {attributes}>")
            out.append(f"    <title lang=\"fr\">{escape(programme['title'])}</title>")
            if programme["subtitle"]:
                out.append(f"    <sub-title lang=\"fr\">{escape(programme['subtitle'])}</sub-title>")
                out.append(f"    <desc lang=\"fr\">{escape(programme['subtitle'])}</desc>")
            if programme["image"]:
                out.append(f"    <icon src={quoteattr(programme['image'])}/>")
            out.append("  </programme>")
    out.append("</tv>")
    return "\n".join(out) + "\n"


def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(temporary, path)  # IPTV Simple never sees a half-written file


def update(directory, fetch_page, now, days_back=3, days_forward=2, workers=4, lookback=TIMESHIFT_LOOKBACK):
    """Write the playlist and the guide into `directory`; returns a report.

    `fetch_page(url, day)` returns a decoded page (`day`: the date asked for, None for other pages). The
    home page failing aborts (nothing is written); a grid failing only leaves that day out; with no
    programme at all (offline) an existing guide is kept rather than replaced by an empty one.
    """
    from concurrent.futures import ThreadPoolExecutor  # only this (service) code path needs threads

    channels = channels_from_page(fetch_page(RADIOFRANCE_PAGE + "/__data.json", None))
    if not channels:
        raise ValueError("no live radio found on the home page")
    today = paris_date(now)
    days = [today + datetime.timedelta(days=offset) for offset in range(-max(1, days_back), max(0, days_forward) + 1)]
    jobs = [(channel, day) for channel in channels if channel["grid"] for day in days + [None]]  # None: the site's own "today"
    errors = []

    def fetch(job):
        channel, day = job
        try:
            return channel["id"], programmes_from_grid(fetch_page(grid_url(channel["href"], day), day)), None
        except Exception as e:  # a missing day must not cost the others
            return channel["id"], [], f"{channel['id']} {day or 'today'}: {type(e).__name__}: {e}"

    collected = {channel["id"]: [] for channel in channels}
    with ThreadPoolExecutor(workers) as pool:
        for channel_id, programmes, error in pool.map(fetch, jobs):
            collected[channel_id].append(programmes)
            if error:
                errors.append(error)
    timelines = {channel_id: timeline(day_lists) for channel_id, day_lists in collected.items()}
    total = sum(len(items) for items in timelines.values())
    replayable = {"published": 0, "stream": 0}  # what the guide lets Kodi play, and from where
    for channel in channels:
        for programme in timelines[channel["id"]]:
            if catchup_id(channel, programme, now, lookback):
                replayable["published" if programme["audio"] else "stream"] += 1

    m3u_path, xmltv_path = os.path.join(directory, M3U_NAME), os.path.join(directory, XMLTV_NAME)
    kept_previous_guide = not total and os.path.exists(xmltv_path)
    write_atomic(m3u_path, m3u(channels))
    if not kept_previous_guide:
        write_atomic(xmltv_path, xmltv(channels, timelines, now, lookback))
    return {"channels": len(channels), "programmes": total, "errors": errors,
            "kept_previous_guide": kept_previous_guide, "replayable": replayable, "m3u": m3u_path, "xmltv": xmltv_path}
