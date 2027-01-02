"""Local playlist and licence proxy between InputStream Adaptive and Apple.

  /master.m3u8  a one-variant master around the song's playlist, since the
                webPlayback asset is a media playlist (gamdl reads its keys
                directly) and ISA's HLS support starts from a master
  /media.m3u8   the song's playlist, rewritten for ISA:
                  - Widevine key lines get a full PSSH and a KEYID (the
                    Apple TV addon found ISA needs both from Apple's keys)
                  - the prefetch placeholder key and FairPlay/PlayReady
                    lines are dropped; the song's key covers every segment
                  - the init segment is routed through /init
                  - relative URIs are made absolute
  /init         the init segment, with an all-zero tenc key id replaced by
                the real one (the Apple TV addon's "kNoKey" fix)
  /license      wraps ISA's raw Widevine challenge in Apple's JSON body
                (gamdl's acquireWebPlaybackLicense call) and returns the
                decoded licence

Everything it does is logged, since this is a test build.
"""

import base64
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests

from . import kodiutils
from .api import Api, UA

# Test connection plays a song for a few seconds and reads how its licence
# went: this proxy runs in the service, so the result is handed over in a
# home-window property, as JSON {"ok": bool, "detail": short text, "t": time}.
# Codes and sizes only, never Apple's own text.
TEST_LICENCE = "plugin.audio.applemusic.test.licence"


def note_for_test(ok, detail):
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(TEST_LICENCE, json.dumps(
            {"ok": bool(ok), "detail": detail, "t": time.time()}))
    except Exception:
        pass

PORT = 57813
WV = "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
WV_SYSTEM_ID = bytes.fromhex("edef8ba979d64acea3c827dcd51d21ed")

_KEYS = {}            # kid hex -> the key URI exactly as Apple sent it
_LOCK = threading.Lock()


TOKEN_PROP = "applemusic.proxytoken"


def _token():
    """The proxy's per-run path token: set by the service when the proxy
    starts, so only Kodi (which gets these URLs from this addon) can use it,
    not any other local process or a web page."""
    try:
        import xbmcgui
        return xbmcgui.Window(10000).getProperty(TOKEN_PROP)
    except Exception:
        return ""


def base():
    return "http://127.0.0.1:%d/%s" % (PORT, _token())


def master_url(asset_url, adam_id, is_library, codecs="mp4a.40.2"):
    return "%s/master.m3u8?u=%s&adam=%s&lib=%d&c=%s" % (base(), quote(asset_url, safe=""),
                                                        quote(adam_id, safe=""), 1 if is_library else 0,
                                                        quote(codecs, safe=""))


def license_url(adam_id, is_library):
    return "%s/license?adam=%s&lib=%d" % (base(), quote(adam_id, safe=""), 1 if is_library else 0)


# Ported from plugin.video.appletv's licence proxy, where it was measured:
# Apple tags each variant with HDCP-LEVEL and output-restricts its key to
# match, so a CDM that cannot attest that protection gets kNoKey -- the music
# video test showed exactly that on a TYPE-0 1080p variant. L3 plays NONE;
# L1 also plays TYPE-0. TYPE-1 is left out.
_WV_LEVEL = None


def widevine_level():
    global _WV_LEVEL
    if _WV_LEVEL is not None:
        return _WV_LEVEL
    level = ""
    try:
        import xbmcdrm
        session = xbmcdrm.CryptoSession(
            "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed", "AES/CBC/NoPadding", "HmacSHA256")
        level = (session.GetPropertyString("securityLevel") or "").strip()
    except Exception as exc:
        kodiutils.log("Widevine level probe unavailable: %s" % exc)
    _WV_LEVEL = level or "unknown"
    kodiutils.log("Widevine security level: %s" % _WV_LEVEL)
    return _WV_LEVEL


def hdcp_allowed():
    if widevine_level() == "L1":
        return {"NONE", "TYPE-0"}
    return {"NONE"}


def mv_master_url(url, adam_id=""):
    return "%s/mv/master.m3u8?u=%s&adam=%s" % (base(), quote(url, safe=""), quote(adam_id, safe=""))


def live_master_url(url):
    return "%s/live/master.m3u8?u=%s" % (base(), quote(url, safe=""))


def live_license_url(key_server_url):
    return "%s/license_live?ks=%s" % (base(), quote(key_server_url, safe=""))


_LIVE_KEYS = {}       # live radio: kid hex -> key URI as Apple sent it, newest last


def _apple(url):
    """Whether requests would really send this to an Apple https host. The
    check reads the URL as requests prepares it: urlparse alone took
    "https://attacker.example\\@x.apple.com/" for x.apple.com while requests
    connected to attacker.example, which would have sent the tokens there."""
    if not url or "\\" in url or "@" in url:
        return False
    try:
        prepared = urlparse(requests.Request("GET", url).prepare().url)
    except Exception:
        return False
    host = (prepared.hostname or "").lower()
    return prepared.scheme == "https" and (host == "apple.com" or host.endswith(".apple.com"))


def pssh_and_kid(uri):
    """(pssh box bytes, kid hex) from a Widevine key's data: URI.

    The payload is either a whole PSSH box or, as gamdl's reconstruct_pssh
    handles, just the key id (30 bytes or fewer)."""
    payload = uri.split(",")[-1]
    raw = base64.b64decode(kodiutils.b64_padded(payload))
    if len(raw) > 30:
        i = raw.find(b"\x12\x10")
        kid = raw[i + 2:i + 18].hex() if i >= 0 and len(raw) >= i + 18 else None
        return raw, kid
    kid = raw[-16:]
    data = b"\x08\x01\x12\x10" + kid
    box = b"pssh" + b"\x00\x00\x00\x00" + WV_SYSTEM_ID + len(data).to_bytes(4, "big") + data
    return (len(box) + 4).to_bytes(4, "big") + box, kid.hex()


def patch_tenc(data, kid_hex):
    """Replace an all-zero default_KID in any tenc box with kid_hex."""
    patched = 0
    out = bytearray(data)
    pos = out.find(b"tenc")
    while pos >= 0:
        k = pos + 12          # 'tenc' + version/flags(4) + reserved(1) + crypt/skip(1) + protected(1) + iv size(1)
        if len(out) >= k + 16 and out[k:k + 16] == b"\x00" * 16 and kid_hex:
            out[k:k + 16] = bytes.fromhex(kid_hex)
            patched += 1
        elif len(out) >= k + 16:
            kodiutils.log("tenc key id left as %s (patch kid %s)" % (bytes(out[k:k + 16]).hex(), kid_hex))
        pos = out.find(b"tenc", pos + 4)
    return bytes(out), patched


def _id3_frames(tag):
    """{frame id: text} from an ID3v2.3/2.4 tag: text frames and WXXX."""
    if len(tag) < 10 or tag[:3] != b"ID3":
        return {}
    version = tag[3]
    size = ((tag[6] & 0x7f) << 21) | ((tag[7] & 0x7f) << 14) | ((tag[8] & 0x7f) << 7) | (tag[9] & 0x7f)
    pos, end, out = 10, min(len(tag), 10 + size), {}
    while pos + 10 <= end:
        fid = tag[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break
        raw = tag[pos + 4:pos + 8]
        if version >= 4:
            fsize = ((raw[0] & 0x7f) << 21) | ((raw[1] & 0x7f) << 14) | ((raw[2] & 0x7f) << 7) | (raw[3] & 0x7f)
        else:
            fsize = int.from_bytes(raw, "big")
        body = tag[pos + 10:pos + 10 + fsize]
        pos += 10 + fsize
        name = fid.decode("latin-1")
        if not body:
            continue
        enc = body[0]
        codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "utf-8")
        text = body[1:]
        if name == "WXXX":
            # description (encoded, NUL-terminated), then a latin-1 URL
            sep = b"\x00\x00" if enc in (1, 2) else b"\x00"
            idx = text.find(sep)
            url_part = text[idx + len(sep):] if idx >= 0 else b""
            out[name] = url_part.decode("latin-1", "replace").strip("\x00").strip()
        elif name.startswith("T"):
            out[name] = text.decode(codec, "replace").strip("\x00").strip()
        elif name == "PRIV":
            # owner (latin-1, NUL-terminated), then the owner's data. Apple's
            # live radio puts the song's catalogue ids in owner
            # "com.apple.radio.adamid" as "storefront:adamId,..." (MusicKit
            # reads it into storefrontAdamIds, the web player's
            # streamingItemId: the song its lyrics view shows).
            owner, _, data = body.partition(b"\x00")
            if owner == b"com.apple.radio.adamid":
                ids = {}
                for pair in data.decode("utf-8", "replace").strip("\x00").strip().split(","):
                    sf, _, adam = pair.partition(":")
                    sf, adam = sf.strip(), adam.strip()
                    if sf and adam and adam != "0" and sf not in ids:
                        ids[sf] = adam
                out["adamids"] = ids
    return out


def emsg_metadata(data):
    """The song on air from a live segment's emsg boxes (ID3 in the message
    data), as music-assistant reads Apple's live radio: TIT2 title, TPE1
    artist, TALB album, WXXX artwork URL."""
    # Each emsg box is one ID3 tag for one moment of the stream. A segment
    # can hold the previous item's tag and the next one's (a station clip
    # whose tag has only a title and artwork), so tags are not merged
    # across moments: the latest moment with a title wins, and only boxes
    # for that same moment are combined.
    pos, boxes = 0, []
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        box = data[pos + 4:pos + 8]
        if size < 8:
            break
        if box == b"emsg":
            body = data[pos + 8:pos + size]
            version = body[0]
            b = body[4:]
            try:
                if version == 0:
                    _, _, rest = b.partition(b"\x00")
                    _, _, rest = rest.partition(b"\x00")
                    when = int.from_bytes(rest[4:8], "big")
                    message = rest[16:]
                else:
                    when = int.from_bytes(b[4:12], "big")
                    rest = b[20:]
                    _, _, rest = rest.partition(b"\x00")
                    _, _, message = rest.partition(b"\x00")
                frames = _id3_frames(message)
                if frames:
                    boxes.append((version, when, frames))
            except Exception:
                pass
        elif box in (b"moof", b"mdat"):
            break
        pos += size
    titled = [bx for bx in boxes if bx[2].get("TIT2")]
    if len(boxes) > 1:
        kodiutils.log("Live emsg tags in one segment: %s" % [
            (v, w, sorted(f)) for v, w, f in boxes])
    found = {}
    if titled:
        latest = titled[-1][:2]
        for v, w, f in boxes:
            if (v, w) == latest:
                found.update(f)
    if not found.get("TIT2"):
        return None
    return {"title": found.get("TIT2", ""), "artist": found.get("TPE1", ""),
            "album": found.get("TALB", ""), "art": found.get("WXXX", ""),
            "adamids": found.get("adamids") or {},
            "frames": {k: (v[:80] if isinstance(v, str) else v) for k, v in found.items()}}


_NOW = {}


def now_playing(meta):
    """Show the live station's current song in Kodi's player info."""
    key = (meta["title"], meta["artist"])
    if _NOW.get("key") == key:
        return
    _NOW["key"] = key
    kodiutils.log("Live now playing: %s - %s" % (meta["artist"], meta["title"]))
    # Every tag the station sends: if one carries a song id or timing,
    # live lyrics could be matched or synced from it.
    kodiutils.log("Live ID3 frames: %s" % meta.get("frames"))
    try:
        import json
        import xbmc
        import xbmcgui
        # For the lyrics (default.py's live lyrics read it).
        xbmcgui.Window(10000).setProperty("applemusic.live", json.dumps(
            {k: meta.get(k, "") for k in ("title", "artist", "album", "art", "adamids")}))
        player = xbmc.Player()
        if not player.isPlaying():
            return
        li = xbmcgui.ListItem(meta["title"])
        tag = li.getMusicInfoTag()
        tag.setTitle(meta["title"])
        tag.setArtist(meta["artist"])
        tag.setAlbum(meta["album"])
        art = (meta.get("art") or "").replace("{w}", "600").replace("{h}", "600").replace("{f}", "jpg")
        if art:
            li.setArt({"thumb": art, "icon": art})
        player.updateInfoTag(li)
    except Exception as exc:
        kodiutils.log_error("Could not update the player info: %s" % exc)


class Handler(BaseHTTPRequestHandler):
    token = ""
    api = None

    def log_message(self, *args):
        pass

    def _q(self):
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

    def _route(self):
        """The request's path without the per-run token, or None when the
        token is missing or wrong."""
        path = urlparse(self.path).path
        prefix = "/" + Handler.token
        if not Handler.token or not (path == prefix or path.startswith(prefix + "/")):
            return None
        return path[len(prefix):] or "/"

    def _reply(self, code, body=b"", ctype="application/octet-stream", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = self._route()
        if path is None:
            return self._reply(404)
        q = self._q()
        target = q.get("u", "")
        if not _apple(target):
            return self._reply(403)
        try:
            if path == "/master.m3u8":
                child = "%s/media.m3u8?u=%s" % (base(), quote(target, safe=""))
                codecs = re.sub(r"[^A-Za-z0-9.,-]", "", q.get("c") or "mp4a.40.2")
                text = ("#EXTM3U\n#EXT-X-INDEPENDENT-SEGMENTS\n"
                        '#EXT-X-STREAM-INF:BANDWIDTH=280000,CODECS="%s"\n%s\n' % (codecs, child))
                return self._reply(200, text.encode(), "application/vnd.apple.mpegurl")
            if path == "/media.m3u8":
                return self._media(target)
            if path == "/init":
                return self._init(target, q.get("kid"))
            if path == "/mv/master.m3u8":
                return self._mv_master(target)
            if path == "/mv/media.m3u8":
                return self._live_media(target, store=_KEYS)
            if path == "/live/seg":
                return self._live_segment(target)
            if path == "/live/master.m3u8":
                # A station (re)starting: its first song must be announced
                # even if the last station ended on the same one.
                _NOW.clear()
                return self._live_master(target)
            if path == "/live/media.m3u8":
                return self._live_media(target)
        except Exception as exc:
            kodiutils.log_error("Proxy %s failed: %r" % (path, exc))
            return self._reply(502)
        return self._reply(404)

    def _media(self, target):
        resp = requests.get(target, headers={"User-Agent": UA}, timeout=30)
        kodiutils.log("Song playlist: HTTP %s, %d bytes" % (resp.status_code, len(resp.text)))
        if resp.status_code != 200:
            return self._reply(resp.status_code)
        lines = resp.text.splitlines()
        # Which key lines are the song's Widevine key, as gamdl picks them
        # (interface/song.py): a KEYFORMAT=Widevine line, or else an
        # untyped one (no KEYFORMAT) with a data: URI. Apple puts segment 1
        # of some playlists under a prefetch key (skd://.../P000000000/s1/e1,
        # key id zero in its first 8 bytes); gamdl skips it and decrypts the
        # whole file with the song's key, so ISA is given that key for every
        # segment. ISA only treats KEYFORMAT=Widevine as Widevine
        # (CHLSTree::ProcessEncryption), so the chosen line is rewritten.
        # Dolby Atmos playlists are different: segment 1 sits under the
        # prefetch key and Apple gives that key its own Widevine entry
        # (KEYFORMAT=Widevine, key id ...73312f6531202020, "s1/e1"). Given
        # the song's key instead, segment 1 decoded as garbage (Kodi saw 4-
        # then 2-channel audio and held the sound ~14.5 s, one segment, in a
        # test). So when the prefetch key is Widevine-typed it is kept, and
        # InputStream Adaptive asks Apple for its licence like any other key.
        real, untyped, prefetch = [], [], []
        for line in lines:
            s = line.strip()
            if not s.startswith("#EXT-X-KEY"):
                continue
            kodiutils.log("Key line: %s" % s[:200])
            fmt = re.search(r'KEYFORMAT="([^"]*)"', s)
            uri = re.search(r'URI="([^"]+)"', s)
            if not uri or not uri.group(1).startswith("data:"):
                continue
            if fmt and fmt.group(1) != WV:
                continue
            _, this_kid = pssh_and_kid(uri.group(1))
            if not this_kid or this_kid.startswith("0" * 16):
                if fmt and this_kid and this_kid not in [k for k, _ in prefetch]:
                    prefetch.append((this_kid, uri.group(1)))
                    kodiutils.log("Key %s: Widevine prefetch key (segment 1), kept" % this_kid)
                else:
                    kodiutils.log("Key %s: prefetch placeholder, skipped" % this_kid)
                continue
            target_list = real if fmt else untyped
            if this_kid not in [k for k, _ in real + untyped]:
                target_list.append((this_kid, uri.group(1)))
        keys = real or untyped
        if not real:
            prefetch = []          # only Atmos-style (Widevine-typed) playlists
        kodiutils.log("Song keys: %s (%s)%s" % ([k for k, _ in keys], "Widevine-typed" if real else "untyped",
                                                ", prefetch %s" % [k for k, _ in prefetch] if prefetch else ""))
        keys = prefetch + keys
        method = self._scheme_method(lines, target)
        out, kid, emitted, dropped, map_line = [], None, set(), 0, None
        for line in lines:
            s = line.strip()
            if s.startswith("#EXT-X-KEY") or s.startswith("#EXT-X-SESSION-KEY"):
                dropped += 1
                uri = re.search(r'URI="([^"]+)"', s)
                this_kid = None
                if uri and uri.group(1).startswith("data:"):
                    try:
                        this_kid = pssh_and_kid(uri.group(1))[1]
                    except Exception:
                        this_kid = None
                if not emitted and keys:
                    kid = keys[0][0]
                elif this_kid and this_kid not in emitted and any(k == this_kid for k, _ in keys):
                    kid = this_kid
                else:
                    continue
                if kid in emitted:
                    continue
                emitted.add(kid)
                key_uri = next(u for k, u in keys if k == kid)
                with _LOCK:
                    # Newest last (the licence fallback uses it); the oldest
                    # dropped so a long session doesn't keep every song's.
                    _KEYS.pop(kid, None)
                    _KEYS[kid] = key_uri
                    while len(_KEYS) > 200:
                        _KEYS.pop(next(iter(_KEYS)))
                pssh = pssh_and_kid(key_uri)[0]
                fixed = ('#EXT-X-KEY:METHOD=%s,URI="data:text/plain;base64,%s",KEYFORMAT="%s",'
                         'KEYFORMATVERSIONS="1",KEYID=0x%s'
                         % (method, base64.b64encode(pssh).decode(), WV, kid))
                kodiutils.log("Key line for ISA: METHOD=%s KEYID=0x%s" % (method, kid))
                out.append(fixed)
                if map_line and len(emitted) > 1:
                    # The key changed after the init segment: repeat it with
                    # its tenc key id set to the new key.
                    out.append(self._map(map_line, target, kid))
                continue
            if s.startswith("#EXT-X-MAP"):
                map_line = s
                out.append(self._map(s, target, kid))
                continue
            if s and not s.startswith("#"):
                out.append(urljoin(target, s))
                continue
            out.append(line)
        kodiutils.log("Song playlist rewritten: Widevine key(s) %s, %d original key line(s) replaced"
                      % (sorted(emitted), dropped))
        self._reply(200, "\n".join(out).encode() + b"\n", "application/vnd.apple.mpegurl")

    @staticmethod
    def _map(line, target, kid):
        m = re.search(r'URI="([^"]+)"', line)
        if not m:
            return line
        init = "%s/init?u=%s&kid=%s" % (base(), quote(urljoin(target, m.group(1)), safe=""), kid or "")
        return line.replace(m.group(0), 'URI="%s"' % init)

    def _fetch(self, target):
        resp = requests.get(target, headers={"User-Agent": UA, "Origin": "https://music.apple.com",
                                             "Referer": "https://music.apple.com/"}, timeout=30)
        return resp

    def _live_master(self, target):
        """Apple's live radio master reduced to its highest-bandwidth variant
        (what music-assistant plays), routed through /live/media. Apple
        Music 1's master names AUDIO groups it never defines, which ISA
        warns about ("Undefined GROUP-ID"), so AUDIO= is dropped."""
        resp = self._fetch(target)
        kodiutils.log("Live master: HTTP %s, %d bytes" % (resp.status_code, len(resp.text)))
        if resp.status_code != 200:
            return self._reply(resp.status_code)
        lines = resp.text.splitlines()
        best, inf = None, None
        for line in lines:
            s = line.strip()
            if s.startswith("#") and not s.startswith("#EXTM3U"):
                kodiutils.log("Live master: %s" % re.sub(r'URI="[^"]*"', 'URI=..', s)[:200])
            if s.startswith("#EXT-X-STREAM-INF"):
                inf = s
            elif inf and s and not s.startswith("#"):
                bw = int((re.search(r"[:,]BANDWIDTH=(\d+)", inf) or re.search(r"(\d+)", "0")).group(1))
                if best is None or bw > best[0]:
                    best = (bw, inf, urljoin(target, s))
                inf = None
        if not best:
            kodiutils.log_error("Live master has no variant")
            return self._reply(502)
        bw, inf, child = best
        codecs = re.search(r'CODECS="([^"]+)"', inf)
        kodiutils.log("Live master: playing the %d bps variant" % bw)
        text = ("#EXTM3U\n#EXT-X-INDEPENDENT-SEGMENTS\n#EXT-X-STREAM-INF:BANDWIDTH=%d%s\n%s/live/media.m3u8?u=%s\n"
                % (bw, ',CODECS="%s"' % codecs.group(1) if codecs else "", base(), quote(child, safe="")))
        self._reply(200, text.encode(), "application/vnd.apple.mpegurl")

    def _mv_master(self, target):
        """A music video master reduced to one video and one audio rendition,
        as gamdl picks them (interface/music_video.py): H.264 (avc1) first,
        else HEVC, the highest resolution up to 1080p; the audio group by
        priority audio-stereo-256, -128, audio-HE-stereo-64, -32. Both
        child playlists go through /mv/media for their key lines; their
        Widevine keys are licensed by /license like a song's."""
        resp = self._fetch(target)
        kodiutils.log("Music video master: HTTP %s, %d bytes" % (resp.status_code, len(resp.text)))
        if resp.status_code != 200:
            return self._reply(resp.status_code)
        lines = resp.text.splitlines()
        media, variants, inf = {}, [], None
        for line in lines:
            s = line.strip()
            if s.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in s:
                gid = re.search(r'GROUP-ID="([^"]+)"', s)
                if gid and 'URI="' in s:
                    media.setdefault(gid.group(1), s)
            elif s.startswith("#EXT-X-STREAM-INF"):
                inf = s
            elif inf and s and not s.startswith("#"):
                variants.append((inf, urljoin(target, s)))
                inf = None
        kodiutils.log("Music video master: audio groups %s, %d video variant(s)" % (sorted(media), len(variants)))

        def height(v):
            m = re.search(r"RESOLUTION=\d+x(\d+)", v[0])
            return int(m.group(1)) if m else 0

        def bandwidth(v):
            m = re.search(r"[:,]BANDWIDTH=(\d+)", v[0])
            return int(m.group(1)) if m else 0
        allowed = hdcp_allowed()
        kodiutils.log("Music video variants: %s" % ", ".join(
            "%sp/%s/%s" % (height(v), (re.search(r"HDCP-LEVEL=([A-Z0-9-]+)", v[0]) or re.search("(-)", "-")).group(1),
                           (re.search(r'CODECS="([a-z0-9]{4})', v[0]) or re.search("(-)", "-")).group(1))
            for v in variants))

        def playable(v):
            hdcp = re.search(r"HDCP-LEVEL=([A-Z0-9-]+)", v[0])
            return not hdcp or hdcp.group(1) in allowed
        kept = [v for v in variants if playable(v)]
        kodiutils.log("Music video master: %d of %d variant(s) within HDCP %s"
                      % (len(kept), len(variants), sorted(allowed)))
        variants = kept or variants
        chosen = None
        for fourcc in ("avc1", "hvc1"):
            pool = [v for v in variants if re.search(r'CODECS="%s' % fourcc, v[0]) and height(v) <= 1080]
            if pool:
                chosen = max(pool, key=lambda v: (height(v), bandwidth(v)))
                break
        if not chosen:
            kodiutils.log_error("Music video master: no avc1/hvc1 variant up to 1080p")
            return self._reply(502)
        group = next((g for g in ("audio-stereo-256", "audio-stereo-128", "audio-HE-stereo-64",
                                  "audio-HE2-stereo-32") if g in media), None)
        out = ["#EXTM3U", "#EXT-X-INDEPENDENT-SEGMENTS"]
        inf = re.sub(r',?AUDIO="[^"]*"', "", chosen[0])
        if group:
            m = media[group]
            m = re.sub(r'URI="([^"]+)"', lambda x: 'URI="%s/mv/media.m3u8?u=%s"' % (
                base(), quote(urljoin(target, x.group(1)), safe="")), m)
            m = re.sub(r"DEFAULT=NO", "DEFAULT=YES", m)
            out.append(m)
            inf += ',AUDIO="%s"' % group
        out += [inf, "%s/mv/media.m3u8?u=%s" % (base(), quote(chosen[1], safe=""))]
        kodiutils.log("Music video: %s, audio %s" % (re.sub(r'URI="[^"]*"', "", chosen[0])[:200], group))
        self._reply(200, "\n".join(out).encode() + b"\n", "application/vnd.apple.mpegurl")

    def _live_media(self, target, store=None):
        """A live media playlist: Widevine key lines kept (keyInfo stripped,
        KEYID added -- what ISA needed for Apple TV), the rest dropped (as
        music-assistant does), URIs made absolute. Keys rotate, so every
        key seen is remembered for the licence handler."""
        resp = self._fetch(target)
        if resp.status_code != 200:
            kodiutils.log_error("Live playlist: HTTP %s" % resp.status_code)
            return self._reply(resp.status_code)
        out, new, cur_kid = [], [], None
        lines = resp.text.splitlines()
        # The init segment goes through /init with the playlist's key id, as
        # for songs: Apple TV's init segments carry an all-zero tenc key id,
        # which makes ISA fail every sample. Patched only when zero.
        for line in lines:
            if line.startswith("#EXT-X-KEY") and 'KEYFORMAT="%s"' % WV in line:
                cur_kid = pssh_and_kid(re.search(r'URI="([^"]+)"', line).group(1))[1]
                break
        for line in lines:
            s = line.strip()
            if s.startswith("#EXT-X-KEY"):
                if 'KEYFORMAT="%s"' % WV not in s:
                    if "METHOD=NONE" in s:
                        out.append(s)
                    continue
                uri = re.search(r'URI="([^"]+)"', s).group(1)
                _, kid = pssh_and_kid(uri)
                cur_kid = kid
                with _LOCK:
                    keystore = _LIVE_KEYS if store is None else store
                    if kid and kid not in keystore:
                        new.append(kid)
                        kodiutils.log("Live key line: %s" % re.sub(r'URI="[^"]*"', 'URI=..', s)[:200])
                    keystore.pop(kid, None)
                    keystore[kid] = uri
                    while len(keystore) > 200:
                        keystore.pop(next(iter(keystore)))
                fixed = re.sub(r";keyInfo=[^;,\"]*", "", s)
                if kid and "KEYID=" not in fixed:
                    fixed += ",KEYID=0x" + kid
                out.append(fixed)
                continue
            if s.startswith("#EXT-X-MAP"):
                s = re.sub(r'URI="([^"]+)"', lambda m: 'URI="%s/init?u=%s&kid=%s"' % (
                    base(), quote(urljoin(target, m.group(1)), safe=""), cur_kid or ""), s)
            elif s and not s.startswith("#"):
                s = urljoin(target, s)
                if store is None:
                    # Live radio segments pass through /live/seg so their
                    # emsg ID3 tags (the song on air) can be read.
                    s = "%s/live/seg?u=%s" % (base(), quote(s, safe=""))
            out.append(s)
        if new:
            kodiutils.log("Live playlist: new Widevine key(s) %s" % new)
        self._reply(200, "\n".join(out).encode() + b"\n", "application/vnd.apple.mpegurl")

    def _live_segment(self, target):
        headers = {"User-Agent": UA, "Origin": "https://music.apple.com", "Referer": "https://music.apple.com/"}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        resp = requests.get(target, headers=headers, timeout=30)
        data = resp.content
        extra = {}
        if resp.headers.get("Content-Range"):
            extra["Content-Range"] = resp.headers["Content-Range"]
        self._reply(resp.status_code, data, resp.headers.get("Content-Type", "audio/mp4"), extra)
        try:
            meta = emsg_metadata(data)
            if meta:
                now_playing(meta)
        except Exception as exc:
            kodiutils.log_error("Live metadata: %s" % exc)

    def _scheme_method(self, lines, target):
        """The HLS METHOD matching the init segment's protection scheme:
        cenc (AES-CTR) -> SAMPLE-AES-CTR, cbcs (AES-CBC) -> SAMPLE-AES, the
        two ISA maps to its crypto modes. Read from the schm box rather than
        assumed; falls back to SAMPLE-AES-CTR (gamdl treats ctrp as cenc)."""
        for line in lines:
            if not line.startswith("#EXT-X-MAP"):
                continue
            m = re.search(r'URI="([^"]+)"', line)
            br = re.search(r'BYTERANGE="(\d+)@(\d+)"', line)
            headers = {"User-Agent": UA}
            if br:
                start = int(br.group(2))
                headers["Range"] = "bytes=%d-%d" % (start, start + int(br.group(1)) - 1)
            try:
                data = requests.get(urljoin(target, m.group(1)), headers=headers, timeout=30).content
                i = data.find(b"schm")
                scheme = data[i + 8:i + 12].decode("ascii", "replace") if i >= 0 else None
            except Exception as exc:
                kodiutils.log_error("Init scheme read failed: %s" % exc)
                scheme = None
            kodiutils.log("Init segment protection scheme: %s" % scheme)
            if scheme in ("cbcs", "cbc1"):
                return "SAMPLE-AES"
            return "SAMPLE-AES-CTR"
        return "SAMPLE-AES-CTR"

    def _init(self, target, kid):
        headers = {"User-Agent": UA}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        resp = requests.get(target, headers=headers, timeout=30)
        data, patched = patch_tenc(resp.content, kid)
        i = data.find(b"schm")
        scheme = data[i + 8:i + 12].decode("ascii", "replace") if i >= 0 else None
        kodiutils.log("Init segment: HTTP %s, %d bytes, range %s, scheme %s, patched %d tenc key id(s)"
                      % (resp.status_code, len(data), headers.get("Range"), scheme, patched))
        extra = {}
        if resp.headers.get("Content-Range"):
            extra["Content-Range"] = resp.headers["Content-Range"]
        self._reply(resp.status_code, data, resp.headers.get("Content-Type", "audio/mp4"), extra)

    def do_POST(self):
        path = self._route()
        if path == "/license_live":
            return self._license_live()
        if path != "/license":
            return self._reply(404)
        q = self._q()
        challenge = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with _LOCK:
            keys = dict(_KEYS)
        uri = None
        for kid, key_uri in keys.items():
            if bytes.fromhex(kid) in challenge:
                uri = key_uri
                kodiutils.log("Licence challenge (%d bytes) for key %s" % (len(challenge), kid))
                break
        if not uri and keys:
            kid, uri = list(keys.items())[-1]
            kodiutils.log("Licence challenge (%d bytes): no known key id in it, using %s" % (len(challenge), kid))
        if not uri:
            kodiutils.log_error("Licence challenge with no Widevine key seen in the playlist")
            return self._reply(500)
        try:
            lic = Handler.api.license(base64.b64encode(challenge).decode(), uri,
                                      q.get("adam", ""), q.get("lib") == "1")
        except Exception as exc:
            kodiutils.log_error("Licence failed: %s" % exc)
            m = re.search(r"HTTP (\d{3})", str(exc))
            note_for_test(False, "HTTP %s" % m.group(1) if m else str(exc).split(":")[0][:40])
            return self._reply(500)
        body = base64.b64decode(lic)
        kodiutils.log("Licence OK, %d bytes" % len(body))
        note_for_test(True, "%d bytes" % len(body))
        self._reply(200, body)


    def _license_live(self):
        ks = self._q().get("ks", "")
        if not _apple(ks):
            return self._reply(403)
        challenge = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with _LOCK:
            keys = list(_LIVE_KEYS.items())
        uri = next((u for k, u in keys if k and bytes.fromhex(k) in challenge), None)
        if uri is None and keys:
            uri = keys[-1][1]
            kodiutils.log("Live licence: no known key id in the challenge, using the newest key")
        if not uri:
            kodiutils.log_error("Live licence challenge before any key was seen")
            return self._reply(500)
        try:
            lic = Handler.api.license_live(ks, base64.b64encode(challenge).decode(), uri)
        except Exception as exc:
            kodiutils.log_error("Live licence failed: %s" % exc)
            return self._reply(500)
        body = base64.b64decode(lic)
        kodiutils.log("Live licence OK, %d bytes" % len(body))
        self._reply(200, body)


class Proxy:
    def __init__(self):
        self.server = None

    def start(self):
        import secrets
        import xbmcgui
        Handler.api = Api()
        Handler.token = secrets.token_hex(16)
        self.server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        xbmcgui.Window(10000).setProperty(TOKEN_PROP, Handler.token)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        kodiutils.log("Proxy listening on 127.0.0.1:%d" % PORT)

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
