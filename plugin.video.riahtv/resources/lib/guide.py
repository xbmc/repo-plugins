# SPDX-License-Identifier: MIT
"""Read what's on now (and next) from the Riah TV XMLTV guide.

The guide is large (several days of programmes), so it is read as a stream and
reading stops as soon as the current and next programmes are found. Any error
returns None; the caller then shows only the live item.
"""

import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

GUIDE_URL = "https://riahstudio.github.io/riah-tv/guide.xml"
USER_AGENT = "Kodi plugin.video.riahtv/1.0.0"
TIMEOUT_SECONDS = 4
TIME_BUDGET_SECONDS = 6
MAX_PROGRAMMES = 5000


def parse_xmltv_time(value):
    """Turn '20261208183309 +0000' into an aware datetime, or None."""
    try:
        parts = value.strip().split()
        stamp = datetime(*(time.strptime(parts[0][:14], "%Y%m%d%H%M%S")[:6]))
        offset = timedelta(0)
        if len(parts) > 1:
            sign = -1 if parts[1].startswith("-") else 1
            digits = parts[1].lstrip("+-")
            offset = sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
        return stamp.replace(tzinfo=timezone(offset))
    except (ValueError, IndexError, AttributeError):
        return None


def _describe(programme):
    title = (programme.findtext("title") or "").strip()
    if not title:
        return None
    year = (programme.findtext("date") or "").strip()[:4]
    label = "%s (%s)" % (title, year) if year.isdigit() else title
    return {"label": label, "desc": (programme.findtext("desc") or "").strip()}


def find_now_and_next(stream, now=None):
    """Scan an XMLTV stream; return (now, next) dicts, or (None, None)."""
    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    current = None
    seen = 0
    for _event, element in ET.iterparse(stream, events=("end",)):
        if element.tag != "programme":
            continue
        seen += 1
        start = parse_xmltv_time(element.get("start", ""))
        stop = parse_xmltv_time(element.get("stop", ""))
        if current is not None:
            return current, _describe(element)
        if start and stop and start <= now < stop:
            current = _describe(element)
            if current is None:
                return None, None
        elif start and start > now:
            # Past the present without a match: the guide has a gap here.
            return None, None
        element.clear()
        if seen >= MAX_PROGRAMMES or time.monotonic() - started > TIME_BUDGET_SECONDS:
            break
    return current, None


def fetch_now_and_next(url=GUIDE_URL):
    """Download and scan the guide. Never raises; returns (None, None) on any error."""
    try:
        request = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return find_now_and_next(response)
    except Exception:  # pylint: disable=broad-except
        return None, None
