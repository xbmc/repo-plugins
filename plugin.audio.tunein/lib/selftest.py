"""Test connection: does TuneIn work here, with these settings?

Uses the add-on's own TuneIn client. The report holds counts, HTTP codes and
error types only (no station names, favourites or account names), so it can
be pasted into a bug report; the full errors go to Kodi's log. It changes
nothing: no favourites, no sign-in.
"""

import platform
import time

import requests
import xbmc
import xbmcaddon

from .api import flatten, guide_id_of

ADDON_ID = "plugin.audio.tunein"


class Canceled(Exception):
    pass


def _detail(exc):
    """What the log may hold of an error: the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    return getattr(getattr(exc, "response", None), "status_code", None) or ""


class Report(object):
    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or None
        when it failed."""
        if not self.on_step(name):
            raise Canceled
        start = time.monotonic()
        try:
            result, text = function()
        except Canceled:
            raise
        except Exception as exc:  # noqa: BLE001  any failure goes in the report
            xbmc.log("[%s] test, %s: %s %s" % (ADDON_ID, name, type(exc).__name__, _detail(exc)), xbmc.LOGWARNING)
            self.failed += 1
            self.lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (name, type(exc).__name__))
            return None
        spent = time.monotonic() - start
        self.lines.append("[COLOR limegreen]OK[/COLOR]  %s: %s (%.1f s)" % (name, text, spent))
        return result


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo("version")
    except RuntimeError:
        return "not installed"


def _directory(api):
    _title, body = api.browse()
    links = [b for b in body if b.get("URL")]
    if not links:
        raise RuntimeError("the directory is empty")
    return links, "%d sections" % len(links)


def _local(api, sections):
    link = next((b for b in sections if b.get("key") == "local"), sections[0])
    _title, body = api.browse(link["URL"])
    found = [o for _s, o in flatten(body)]
    if not found:
        raise RuntimeError("no local radio")
    return found, "%d entries" % len(found)


def _search(api):
    _title, body = api.search("news")
    stations = [b for b in body if b.get("type") == "audio" and guide_id_of(b).startswith("s")]
    if not stations:
        raise RuntimeError("no stations found")
    return stations, "%d stations" % len(stations)


def _stream(api, station):
    url, media = api.stream_url(guide_id_of(station))
    r = api.s.get(url, stream=True, timeout=15)
    try:
        first = next(r.iter_content(2048), b"")
    finally:
        r.close()
    if r.status_code != 200 or not first:
        raise RuntimeError("stream answered %s" % r.status_code)
    return True, "%s, %d" % (media or "stream", r.status_code)


def _now_playing(api, station):
    info = api.now_playing(guide_id_of(station))
    if not info.get("station"):
        raise RuntimeError("no now-playing answer")
    return True, "song on air" if info.get("artist") else "station line"


def _favourites(api, signed_in):
    if not signed_in:
        return True, "kept on this Kodi (not signed in)"
    count = len(flatten(api.presets()))
    return True, "%d on the account" % count


def run(on_step, api, signed_in, method=""):
    """Returns (number of failures, text). on_step(name) shows the progress
    and returns False to stop."""
    report = Report(on_step)
    report.note("%s %s" % (ADDON_ID, version_of(ADDON_ID)))
    report.note("Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()))
    report.note("requests %s" % requests.__version__)
    report.note("Account: %s" % (("signed in (%s)" % method) if signed_in else "not signed in"))
    report.note("")
    try:
        sections = report.step("TuneIn directory", lambda: _directory(api))
        if sections:
            report.step("Local radio", lambda: _local(api, sections))
        stations = report.step("Search", lambda: _search(api))
        if stations:
            report.step("Stream of a station", lambda: _stream(api, stations[0]))
            report.step("Now playing", lambda: _now_playing(api, stations[0]))
        report.step("Favourites", lambda: _favourites(api, signed_in))
    except Canceled:
        report.note("Canceled")
    report.note("")
    report.note("%d failed, Kodi's log has the details" % report.failed if report.failed else "No problem found")
    return report.failed, "\n".join(report.lines)
