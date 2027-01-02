"""Build the Kodi ListItem that plays a free Plex title through InputStream Adaptive.

Capture-confirmed behaviour (tools/probe.py):
  * Every title lists two Media: protocol "hls" and protocol "dash".
  * Clear titles (Media.drm false): plain fMP4 HLS. Only the manifest on
    vod.provider.plex.tv needs X-Plex-Token; the variants and segments on
    vod-content.plexvideos.com answer without any header.
  * DRM titles (~half the catalogue): the HLS part is FairPlay (useless here),
    the DASH part is CENC with a Widevine PSSH, licence at
    Part.license = /library/parts/<id>-dash/license on the VOD host.
  * The licence POST needs header X-Plex-DRM: widevine (else 400 "Missing
    DRM"); with it the raw Widevine challenge/response pass straight through,
    so ISA calls it directly -- no local licence proxy.
  * HTTP 451 on a manifest: "Playback is unavailable while using a VPN or
    proxy" -- some licensors block datacenter/VPN addresses per title.
  * Subtitles: the HLS master carries a WebVTT rendition whose URI has the
    real .vtt on vod-static.plex.tv in its url= parameter.
"""

import json
import time
import re
from urllib.parse import quote, urlparse, parse_qs, urljoin

import xbmc
import xbmcaddon
import xbmcgui

from . import kodiutils
from . import listing

MIME = {"hls": "application/vnd.apple.mpegurl", "dash": "application/dash+xml"}


class DrmUnavailable(Exception):
    pass


class Blocked(Exception):
    pass


class NotRented(Exception):
    """A store (TVOD) title with no active rental or purchase on this account.
    The manifest answers 404 "User has no active order for this rental"."""

    def __init__(self, item):
        Exception.__init__(self, item.get("title") or "")
        self.item = item


def _pick(item):
    """(media, part, protocol, is_drm): prefer clear HLS, else Widevine DASH."""
    medias = item.get("Media") or []
    clear = [m for m in medias if not m.get("drm")]
    for proto in ("hls", "dash"):
        for m in clear:
            if m.get("protocol") == proto and m.get("Part"):
                return m, m["Part"][0], proto, False
    for m in medias:
        part = (m.get("Part") or [{}])[0]
        if m.get("protocol") == "dash" and part.get("drm") == "widevine":
            return m, part, "dash", True
    return None, None, None, None


def _abs(api, path):
    return path if path.startswith("http") else api.base + path


def _header_str(headers):
    return "&".join("%s=%s" % (k, quote(str(v), safe="")) for k, v in headers.items())


def _subtitles(api, manifest_url, headers):
    """External .vtt URLs from the HLS master's subtitle renditions."""
    try:
        resp = api.session.get(manifest_url, headers=headers, timeout=20)
        if resp.status_code != 200:
            return []
        subs = []
        for uri in re.findall(r'TYPE=SUBTITLES[^\n]*URI="([^"]+)"', resp.text):
            real = parse_qs(urlparse(uri).query).get("url")
            subs.append(real[0] if real else urljoin(manifest_url, uri))
        return subs
    except Exception as exc:
        kodiutils.log_error("subtitle lookup failed: %s" % exc)
        return []


def _stream_subtitles(api, part):
    """Subtitle files listed on the Part (DRM DASH parts included): each
    /library/streams/<id>-<lang>?format=srt redirects to an open file."""
    subs = []
    for st in part.get("Stream") or []:
        if st.get("streamType") != 3 or not st.get("key"):
            continue
        try:
            u = api.subtitle_url(st["key"], "srt" if "srt" in (st.get("formats") or "srt") else "vtt")
            if u and u not in subs:
                subs.append(u)
        except Exception as exc:
            kodiutils.log_error("subtitle %s failed: %s" % (st.get("key"), exc))
    return subs


def _check(api, manifest_url, headers, item=None):
    resp = api.session.get(manifest_url, headers=headers, timeout=20, stream=True)
    status = resp.status_code
    message = ""
    if status >= 400:
        try:
            message = ((resp.json() or {}).get("Error") or {}).get("message") or ""
        except ValueError:
            pass
    resp.close()
    if status == 451:
        raise Blocked("HTTP 451")
    # Store titles: Plex checks the rental when the manifest is asked for.
    if status == 404 and "no active order" in message.lower():
        raise NotRented(item or {})
    if status >= 400:
        raise Exception("manifest HTTP %s %s" % (status, message))


def build(api, rating_key):
    item_meta = api.metadata(rating_key, markers=True)
    media, part, proto, drm = _pick(item_meta)
    if not part:
        raise DrmUnavailable()
    manifest = _abs(api, part["key"])
    headers = api.headers()
    _check(api, manifest, headers, item_meta)

    li = xbmcgui.ListItem(path=manifest)
    li.setProperty("inputstream", "inputstream.adaptive")
    li.setMimeType(MIME[proto])
    li.setContentLookup(False)
    # Token only matters on the manifest; segments are open, and sending Plex
    # headers to the CDN is harmless but unnecessary.
    li.setProperty("inputstream.adaptive.manifest_headers",
                   _header_str({"X-Plex-Token": headers["X-Plex-Token"],
                                "X-Plex-Client-Identifier": headers["X-Plex-Client-Identifier"]}))
    if kodiutils.get_setting_int("max_height", 0):
        li.setProperty("inputstream.adaptive.chooser_resolution_max",
                       "%dp" % kodiutils.get_setting_int("max_height"))

    if kodiutils.get_setting_bool("subtitles", True):
        subs = _stream_subtitles(api, part)
        if not subs and proto == "hls":
            subs = _subtitles(api, manifest, headers)
        if subs:
            li.setSubtitles(subs)

    if drm:
        _widevine(li, _abs(api, part["license"]), headers)

    li.setArt(listing.art(item_meta))
    listing.info(li, item_meta)
    if kodiutils.selftest_playing():
        # Test connection's play (kodiutils.SELFTEST_PLAY): no handoff, so the
        # service neither reports it to Plex nor counts down to a next episode
        xbmcgui.Window(10000).clearProperty("plexondemand.playing")
        return li
    nxt = None
    if item_meta.get("type") == "episode":
        try:
            nxt = api.next_item(item_meta["ratingKey"])
        except Exception as exc:
            kodiutils.log("up next lookup failed: %s" % exc)
    _remember(item_meta, nxt, manifest)
    return li


def _widevine(li, license_url, headers):
    try:
        import inputstreamhelper
        if not inputstreamhelper.Helper("mpd", drm="com.widevine.alpha").check_inputstream():
            raise DrmUnavailable()
    except ImportError:
        kodiutils.log("inputstreamhelper not installed; assuming Widevine is present")
    req = _header_str({"X-Plex-Token": headers["X-Plex-Token"],
                       "X-Plex-Client-Identifier": headers["X-Plex-Client-Identifier"],
                       "X-Plex-DRM": "widevine",
                       "Content-Type": "application/octet-stream"})
    android = xbmc.getCondVisibility("System.Platform.Android")
    if _isa_version() >= (22, 1, 5):
        cfg = {"priority": 1, "secure_decoder": bool(android),
               "license": {"server_url": license_url, "req_headers": req}}
        li.setProperty("inputstream.adaptive.drm", json.dumps({"com.widevine.alpha": cfg}))
    else:
        li.setProperty("inputstream.adaptive.license_type", "com.widevine.alpha")
        li.setProperty("inputstream.adaptive.license_key", "%s|%s|R{SSM}|" % (license_url, req))
        if android:
            # Before the JSON drm config (ISA < 22.1.5) the secure decoder is
            # asked for through license_flags; there is no secure_decoder
            # property on those versions (CompKodiProps.cpp, Omega branch).
            li.setProperty("inputstream.adaptive.license_flags", "force_secure_decoder")


def _version_parts(raw):
    """(major, minor, patch) from a version string.

    Some builds put a number in front of the real version: CoreELEC 21.3
    community builds call 21.5.26 "666.21.5.26-p3i.2" (#206). Real versions
    follow Kodi's (19-23), so a leading number of 100 or more is dropped, and
    each part is read up to its first non-digit ("26-p3i" is 26)."""
    parts = []
    for token in str(raw).split("."):
        num = ""
        for ch in token:
            if not ch.isdigit():
                break
            num += ch
        parts.append(int(num) if num else 0)
    while len(parts) > 1 and parts[0] >= 100:
        parts = parts[1:]
    return tuple((parts + [0, 0, 0])[:3])


def _isa_version():
    try:
        raw = xbmcaddon.Addon("inputstream.adaptive").getAddonInfo("version")
    except Exception:
        return (0, 0, 0)
    return _version_parts(raw)


def _remember(m, nxt=None, path=None):
    """Hand the playing title to service.py: /timeline progress reports,
    the credits marker and the next episode for the skip-buttons countdown."""
    markers = m.get("Marker") or []
    # Plex can send an early credits sequence and the final one; the final one
    # carries "final": true (every credits marker in the round-9 survey did).
    # Prefer it, else the latest start.
    marks = [mk for mk in markers if mk.get("type") == "credits" and mk.get("startTimeOffset") is not None]
    final = [mk for mk in marks if mk.get("final")] or marks
    credits = max(int(mk["startTimeOffset"]) for mk in final) / 1000.0 if final else None
    # No intro markers have been seen on these titles (survey: 0 of 657), but
    # Plex's format is the same; hand one over so Skip intro works if it comes.
    intro = next(((int(mk["startTimeOffset"]) / 1000.0, int(mk["endTimeOffset"]) / 1000.0)
                  for mk in markers
                  if mk.get("type") == "intro" and mk.get("startTimeOffset") is not None
                  and mk.get("endTimeOffset")), None)
    xbmcgui.Window(10000).setProperty("plexondemand.playing", json.dumps({
        "ratingKey": m.get("ratingKey"), "key": m.get("key") or "/library/metadata/%s" % m.get("ratingKey"),
        "duration": m.get("duration") or 0, "credits": credits, "intro": intro,
        "next": (nxt or {}).get("ratingKey"),
        # The service only takes this for the video it was meant for: the
        # same stream, started soon after. If playback never starts (stream
        # error), a later, unrelated video must not inherit it.
        "path": path, "at": time.time()}))
