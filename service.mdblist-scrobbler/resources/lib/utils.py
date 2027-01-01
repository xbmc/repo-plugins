import calendar
import datetime
import json
import time

import xbmc


def request_error(exception):
    """What to log or show for a failed HTTP request: the error's type only
    (e.g. ConnectTimeout). requests puts the full URL in its message, and
    that holds an API key or the login code, in logs users post publicly."""
    return type(exception).__name__


SUPPORTED_IDS = {
    "movie": {"imdb", "tmdb", "trakt", "tvdb", "kitsu", "mdblist"},
    "show": {"imdb", "tmdb", "trakt", "tvdb", "mdblist"},
    "episode": {"imdb", "tmdb", "trakt", "tvdb", "mdblist"},
}

ID_ALIASES = {
    "imdbnumber": "imdb",
    "imdb_id": "imdb",
    "themoviedb": "tmdb",
    "tmdb_id": "tmdb",
    "tvdb_id": "tvdb",
    "trakt_id": "trakt",
    "kitsu_id": "kitsu",
    "mdblist_id": "mdblist",
}


def _normalize_id_value(key: str, value):
    if key in ("tmdb", "tvdb", "trakt", "kitsu") and isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit():
            return int(cleaned)
        return cleaned

    return value


class JSONRPCError(Exception):
    pass


def jsonrpc_request(method: str, params=None):
    request = {
        "jsonrpc": "2.0",
        "method": method,
        "id": 1
    }

    if params is not None:
        request["params"] = params

    request_json = json.dumps(request)

    xbmc.log("Sending JSON-RPC request: {}".format(request_json), level=xbmc.LOGDEBUG)
    response_json = xbmc.executeJSONRPC(request_json)
    # Not the reply itself: it holds file paths, and the path of a network share
    # can hold its user name and password, in logs users post publicly
    xbmc.log("Response from JSON-RPC request: {} ({} characters)".format(method, len(response_json)), level=xbmc.LOGDEBUG)

    response = json.loads(response_json)
    if "error" in response:
        # Raise rather than fall back to {} -- callers that build a library
        # snapshot for diff-based reconciliation treat an empty result as
        # authoritative, so a real query failure needs to abort the sync
        # run rather than look like "the library is empty".
        raise JSONRPCError("{} failed: {}".format(method, response["error"]))
    return response.get("result", {})


def _coerce_unknown_id(unique_id, media_type: str):
    if unique_id is None:
        return None, None

    if isinstance(unique_id, str):
        cleaned = unique_id.strip()
        if not cleaned:
            return None, None

        if cleaned.startswith("tt"):
            return "imdb", cleaned
        if cleaned.isdigit():
            return ("tvdb", cleaned) if media_type in ("episode", "show") else ("tmdb", cleaned)
        return None, None

    if isinstance(unique_id, int):
        return ("tvdb", unique_id) if media_type in ("episode", "show") else ("tmdb", unique_id)

    return None, None


def fix_unique_ids(unique_ids: dict, media_type: str):
    if not isinstance(unique_ids, dict):
        return {}

    canonical = {}

    for raw_key, raw_value in unique_ids.items():
        if raw_value in (None, ""):
            continue

        key = str(raw_key).strip().lower()
        key = ID_ALIASES.get(key, key)

        if key == "unknown":
            continue

        canonical[key] = _normalize_id_value(key, raw_value)

    # Backward-compatible fallback: map Kodi "unknown" id when no canonical ids exist.
    if not canonical and "unknown" in unique_ids:
        mapped_key, mapped_value = _coerce_unknown_id(unique_ids.get("unknown"), media_type)
        if mapped_key:
            canonical[mapped_key] = mapped_value

    allowed = SUPPORTED_IDS.get(media_type, set())
    filtered = {key: value for key, value in canonical.items() if key in allowed}

    return filtered


def parse_datetime(value, fmt):
    """datetime.datetime.strptime, but safe in Kodi: the datetime C module
    caches _strptime once per process, and Kodi runs each addon invocation
    (script.py, the service) in its own sub-interpreter -- once the one that
    cached it exits, every later datetime.strptime fails with "'NoneType'
    object is not callable". time.strptime looks _strptime up per call."""
    return datetime.datetime(*time.strptime(value, fmt)[:6])


def _local_utc_offset():
    # Only the fallback for a time the platform's clock functions can't
    # convert (e.g. before 1970 on Windows): it's today's offset, off by an
    # hour for a time under the other side of DST.
    # The two clock reads land microseconds apart, which (truncated by
    # strftime) put a converted timestamp a second early; real UTC offsets
    # are whole minutes
    offset = datetime.datetime.now() - datetime.datetime.utcnow()
    return datetime.timedelta(minutes=round(offset.total_seconds() / 60))


def local_time_to_utc_iso(value):
    """Kodi's lastplayed/dateadded are naive local-time strings
    ('YYYY-MM-DD HH:MM:SS', no timezone info), while every MDBList API
    timestamp is UTC. Comparing or sending the raw string as if it were
    already UTC is wrong by the device's UTC offset -- confirmed as the
    cause of a real bug: on a UTC+3 (EEST) system, a local lastplayed could
    look "newer" than a UTC removal timestamp that actually happened later,
    silently blocking a real remote unwatch from applying. The offset is
    the one in effect at that time, not today's: a summer watch converted
    in winter would otherwise come out an hour off, and every watch from the
    other side of DST would read as changed and be pushed again after each
    switch.
    """
    if not value:
        return None
    try:
        local_dt = parse_datetime(value[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    try:
        # tm_isdst -1: the platform works out whether DST applied then
        utc = time.gmtime(time.mktime(local_dt.timetuple()))
    except (OverflowError, OSError, ValueError):
        return (local_dt - _local_utc_offset()).strftime("%Y-%m-%dT%H:%M:%S")
    return time.strftime("%Y-%m-%dT%H:%M:%S", utc)


def utc_iso_to_local_time(value):
    """Inverse of local_time_to_utc_iso -- convert a UTC timestamp from
    MDBList into a naive local-time string suitable for writing back to
    Kodi's lastplayed/dateadded fields."""
    if not value:
        return None
    cleaned = value.replace("Z", "").replace("T", " ")[:19]
    try:
        utc_dt = parse_datetime(cleaned, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    try:
        local = time.localtime(calendar.timegm(utc_dt.timetuple()))
    except (OverflowError, OSError, ValueError):
        return (utc_dt + _local_utc_offset()).strftime("%Y-%m-%d %H:%M:%S")
    return time.strftime("%Y-%m-%d %H:%M:%S", local)
