"""Apple TV catalogue and playback API (reconstructed from the web client).

Captured from a real tv.apple.com session:

  Catalogue (anonymous browse works):
    GET tv.apple.com/api/uts/v3/configurations
    GET tv.apple.com/api/uts/v3/canvases/channels/tvs.sbd.4000   (TV+ Originals)
    GET tv.apple.com/api/uts/v3/search?q=...
  Tokens scraped from the tv.apple.com HTML shell:
    developerToken -> Bearer app token
    utsk           -> UTS session token
  Playback: the server-rendered title page embeds everything needed:
    "hlsUrl"          -> the HLS manifest URL (already carries the ?t= token)
    "userToken"       -> the account media-user-token (present when signed in)
    "fpsKeyServerUrl" -> the Widevine licence endpoint (JSON-wrapped, proxied)
    "assetAdamId"/"svcId"/"isExternal" -> licence-request parameters

Apple serves Widevine (not FairPlay) to non-Apple clients: the HLS manifest
carries a Widevine PSSH, so InputStream Adaptive can decrypt it.
"""

import json
import re
import time
from urllib.parse import parse_qs

from . import kodiutils
from . import license_proxy

UTS_BASE = "https://tv.apple.com/api/uts/v3"
# The same UTS API, asked as Apple's desktop TV app rather than the website.
# It matters for one thing only, and it is the thing tv.apple.com cannot do:
# an owned iTunes title's detail comes back with personalizedOffers, whose
# hlsUrl is the purchase's own stream. The web caller is sent the buy and rent
# offers and nothing else, which is why the website will not play a purchase.
UTS_STORE_BASE = "https://uts-api.itunes.apple.com/uts/v3"
UTS_STORE_CALLER = "wlk"
UTS_STORE_PFM = "windows"
UTS_STORE_VERSION = "94"
# The Android TV app's caller. A capture of it shows the account-wide Continue
# Watching shelf populated only for this caller -- caller=vz with vz=true,
# pfm=vz and mfr=AndroidTV -- while the web and Windows-store callers get an
# empty shell. It authenticates with the ordinary Apple TV+ bearer and
# media-user-token -- no store cookie needed.
UTS_ANDROID_CALLER = "vz"
UTS_ANDROID_PFM = "vz"
UTS_ANDROID_VERSION = "76"
# The exact User-Agent the Android TV app sends on the vz caller, read off a
# capture of its top-shelf request -- Android/11, model RaspberryPi4, and the
# firmware token, none of which the earlier approximation had.
UTS_ANDROID_UA = ("ATVE/16.4.1 Android/11 build/J34A130 maker/Raspberry "
                  "model/RaspberryPi4 FW/RQ3A.211001.001eng.tuomas."
                  "20211123.165647")
# The placeholder id the debug menu entry plays under. Only this id gets the
# pasted manifest; a real title always resolves through the catalogue.
DEBUG_CONTENT_ID = "debug"
WEB_HOME = "https://tv.apple.com"
WIDEVINE_CERT_URL = "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/widevineCert"

DEFAULT_STOREFRONT = "143441"
DEFAULT_LOCALE = "en-US"
UTS_VERSION = "96"
UTS_CLIENT_FLAGS = "OjAAAAEAAAAAAAIAEAAAACMAKwAtAA~~"
APPLE_TV_PLUS_CHANNEL = "tvs.sbd.4000"

# Store content. Its playables say whether the account owns a title but carry
# no assets: the stream comes from the store's own download service, which
# this addon reaches through the Windows-store/Android callers. See
# docs/itunes-library.md.
ITUNES_CHANNEL = "tvs.sbd.9001"
# The purchase key server for an iTunes-catalogue title ("iTunes US Catalog",
# seen stated as serviceId on a purchase playable). Only ever context here --
# the lean licence body for a purchase sends adamId alone -- but kept named so
# a MediaAPI-sourced offer, which carries no serviceId of its own, still labels
# its key params the way a UTS-sourced one does.
ITUNES_CATALOG_SVC_ID = "tvs.vds.9023"
# The MediaAPI host the Apple TV app's Library page reads owned titles from --
# GET /v1/me/purchases (movies) and /v1/me/purchases/tv-episodes -- read off the
# app's own LibraryPage.js (MediaAPIPurchaseLoader). Authenticated by the same
# web bearer + media-user-token this addon already holds, so the library lists
# with no store-page or Android session at all. Each item carries its own
# personalizedOffers, so listing and the redownload offer come together.
MEDIA_API_HOST = "amp-api.videos.apple.com"

# The account-wide resume row. Unlike the per-channel ChannelUpNext shelf (which
# the brand tabs already carry, scoped to Apple TV+), this one is cross-service
# and mixes in iTunes films the account is part-way through. The Android caller
# fetches it by the slug; the web/store callers by the shelf id.
CONTINUE_WATCHING_SHELF = "uts.col.ContinueWatching"
CONTINUE_WATCHING_SLUG = "continue-watching"
# The "Apple Original Shows and Movies" hero row the TV app leads with. Public
# (a capture returns it with auth-token-valid false), so it needs no session.
FEATURED_SLUG = "top-shelf"

# The brand tabs tv.apple.com puts along the top of the home page. Each is a
# canvas of its own under /canvases/channels/{id}; the ids and names are the
# ones Apple returns in the "channels" map of those responses.
MLS_CHANNEL = "tvs.sbd.7000"
F1_CHANNEL = "tvs.sbd.241000"
CHANNELS = (
    (APPLE_TV_PLUS_CHANNEL, "Apple TV+"),
    (MLS_CHANNEL, "MLS"),
    (F1_CHANNEL, "Formula 1"),
)
# Bumped whenever the discovered-channels source changes shape, so a cache an
# older build wrote is ignored instead of served for its last hour.
CHANNELS_CACHE_VERSION = "tabs2"

# MLB has no brand channel of its own the way MLS and F1 do. On tv.apple.com it
# is an editorial room that lives under Apple TV+ -- verified: its games carry
# channelId tvs.sbd.4000 (Apple TV+), and the "MLB" tab opens this room. So it
# is linked as a room rather than a CHANNELS entry. An editorial id can be
# reissued by Apple; if the tab ever comes up empty, this is what to refresh.
MLB_ROOM = "edt.item.62327df1-6874-470e-98b2-a5bbeac509a2"

# How long a scraped utsk is reused before the shell is fetched again.
# Apple reports a two-hour life; refreshing at one keeps a wide margin.
BOOT_CACHE_SECONDS = 3600

CANVAS_CACHE = "canvas_cache_%s.json"
# Streams found inline on shelf items. The sports channels list clip types
# (NotableMoment, Interview, KeyPlay, ...) that have no detail endpoint of
# their own but carry a full set of playable assets in the shelf itself.
STREAM_CACHE = "stream_cache.json"
# Descriptions, ratings and cast of listed titles (add_title_details)
TITLE_DETAILS_CACHE = "title_details.json"
TITLE_DETAILS_AGE = 7 * 24 * 3600
DETAILS_WAIT = 8
STREAM_CACHE_LIMIT = 600

# Shelf entries that are navigation, not something to play. Apple gives these
# no playables at all, so listing them as items would only produce dead ones.
# Room, Team and GrandPrix are not here: each has a canvas of its own.
# MovieBundle is a store collection -- a trilogy pack, a director's set --
# and store search returns them alongside films. It is not playable: its id is
# umc.cmr.its.bun.*, which /movies/ answers with "movie not found", and no
# capture shows any client fetching one, so there is nothing to copy. Listed
# as a container so it is skipped rather than offered as a dead end.
CONTAINER_TYPES = ("Brand", "Upsell", "Preview", "Person", "Originals", "MLS",
                   "MovieBundle")

# Canvas shelves on a title's detail page that hold its extra videos.
TRAILER_SHELF_PREFIX = "uts.col.Trailers"
BONUS_SHELF_PREFIX = "uts.col.BonusContent"

# Apple ships several artworks per item in two shapes: tall/portrait posters
# (e.g. posterArt, 2000x3000) and wide/landscape stills (e.g. coverArt16X9,
# 3840x2160). Each entry declares the source width/height, so the shape is
# read from those rather than assumed, and the requested box is given the same
# aspect ratio as its source -- asking mzstatic for a box of a different shape
# is what cut the posters off.
# Some keys (notably shelfItemImage) are tall for one title and wide for the
# next, so these lists only order candidates of a shape that has already been
# determined from the declared dimensions; a key may appear in both.
PORTRAIT_IMAGE_KEYS = (
    "posterArt", "showPosterArt", "contentImageTall", "shelfItemImageTall",
    "shelfItemImage", "shelfImageBackgroundTall", "epicStageTallImage",
)
WIDE_IMAGE_KEYS = (
    "coverArt16X9", "contentImage16X9", "contentImage", "contentImageLive",
    "contentImagePost", "shelfItemImage", "shelfItemImageLive",
    "shelfItemImagePost", "posterImageLive", "posterImagePost", "coverArt",
    "previewFrame", "shelfImageBackground", "epicStageWideImage",
    "transitionImage",
)
# Logos, glyphs and badges: never usable as poster/thumb/fanart.
IMAGE_KEY_DENYLIST = (
    "logo", "glyph", "icon", "badge", "overlay", "header", "splash",
)

# Long edge requested per Kodi art type. The short edge is derived from the
# source's own aspect ratio, so nothing is cropped or letterboxed.
POSTER_HEIGHT = 900
THUMB_WIDTH = 1280
FANART_WIDTH = 1920

# Body the web app posts to /configurations to obtain a utsk session token.
CLIENT_FEATURE_FLAGS = {"featureFlags": {"clientFeatures": [
    {"name": "catch_up_to_live", "domain": "tvapp", "enabled": True},
    {"name": "opal", "domain": "tvapp", "enabled": True},
    {"name": "plato", "domain": "tvapp", "enabled": True},
    {"name": "server_side_one_tap_multiview", "domain": "tvapp", "enabled": False},
    {"name": "simple_profiles", "domain": "tvapp", "enabled": False},
]}}

# Watch-history reporting ("now playing").
NOW_PLAYING_URL = "https://tv.apple.com/api/np/play/json"
ACCOUNT_INFO_URL = "https://buy.tv.apple.com/account/web/infoRefresh"
PLAYBACK_REPORT_CACHE = "now_playing.json"
# Where the plugin leaves the key-play seek offsets for the service to act on.
SEEK_CONTEXT = "seek_context.json"
# Where the plugin asked playback to open (past Apple's pre-roll ident), for
# the service to jump to if Kodi ignored the item's StartOffset.
PREROLL_SKIP = "preroll_skip.json"
# Subtitle tracks the plugin left for the service to fill in during playback.
SUBTITLE_FILL = "subtitle_fill.json"
# A subtitle file with no cues yet: Kodi takes it as an empty WebVTT track
# (CDVDFactorySubtitle::CreateParser checks the first line).
EMPTY_VTT = "WEBVTT\n"


def rebase_vtt(text, origin):
    """A merged WebVTT (cues timed from the stream's start) timed from origin
    instead: every cue moved origin seconds earlier, and the cues that then
    end at or before 0 dropped. Kodi times external subtitles from the start
    of the section the last seek landed in (see AppleTVApi._fetch_subtitles),
    so the service retimes the files when a seek changes section."""
    import re
    if not origin:
        return text
    ts_re = re.compile(r"((?:\d{2}:)?\d{2}:\d{2}\.\d{3})")

    def to_sec(ts):
        bits = ts.split(":")
        h, m, sec = (bits if len(bits) == 3 else ["0"] + bits)
        return int(h) * 3600 + int(m) * 60 + float(sec)

    def fmt(sec):
        return "%02d:%02d:%06.3f" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    out = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
        lines = block.split("\n")
        keep = True
        for i, line in enumerate(lines):
            if "-->" in line:
                times = [to_sec(t) - origin for t in ts_re.findall(line)[:2]]
                if len(times) < 2 or times[1] <= 0:
                    keep = False
                else:
                    lines[i] = ts_re.sub(
                        lambda mt: fmt(max(0.0, to_sec(mt.group(1)) - origin)), line)
        if keep and any(ln.strip() for ln in lines):
            out.append("\n".join(lines))
    return "\n\n".join(out) + "\n"


def write_track(path, timeline_text, origin):
    """A subtitle track: kept as timed from the stream's start beside it
    (<path>.abs, which Kodi is never given) and written timed from origin."""
    write_vtt(path + ".abs", timeline_text)
    write_vtt(path, rebase_vtt(timeline_text, origin))


def write_vtt(path, text):
    """Write a subtitle file whole: to a temporary name, then renamed over the
    real one, so Kodi never reads it half-written."""
    import os
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)

SUBSCRIPTION_STATUS_URL = \
    "https://speedysub.tv.apple.com/subscription/v1/web/status/tv"


class AppleTVApi(object):
    def __init__(self, auth):
        self.auth = auth
        self.session = auth.session
        self._boot = None
        # Message explaining the most recent playback failure, when there is a
        # better one than "could not be resolved" (e.g. an event not yet live).
        self.last_error = None

    # -- bootstrap (scrape tokens from the web shell) --------------------

    def _bootstrap(self, force=False):
        if self._boot is not None and not force:
            return self._boot

        # A pasted developer token wins over anything scraped or cached: it is
        # the escape hatch for the day tv.apple.com changes its shell and the
        # scrape below stops finding one. The scrape is the front door and the
        # API sits behind the very token it yields, so there is no way to ask
        # Apple for a developer token -- a hand-supplied one is the only
        # fallback that does not depend on the scrape still working.
        override = (kodiutils.get_setting("developer_token") or "").strip()

        # Kodi runs a fresh process for every navigation, so an in-memory
        # cache saves nothing between screens. Apple says a utsk lasts two
        # hours (expirationInSeconds on /configurations), so a token kept on
        # disk is reused until it is nearly due, and the 1 MB page shell is
        # fetched once an hour instead of once per directory listing.
        if not force:
            cached = self.auth.tokens.get("boot") or {}
            if cached.get("utsk") and cached.get("developer_token"):
                age = time.time() - (cached.get("stamp") or 0)
                if 0 <= age < BOOT_CACHE_SECONDS:
                    self._boot = {
                        "utsk": cached["utsk"],
                        "developer_token": override or cached["developer_token"],
                        "storefront": cached.get("storefront") or DEFAULT_STOREFRONT,
                        "user_token": self.auth.tokens.get("media_user_token"),
                    }
                    return self._boot

        boot = {"utsk": None, "developer_token": None, "storefront": DEFAULT_STOREFRONT,
                "user_token": None}
        try:
            # Fetch the page as a browser would. The shared session carries
            # idmsa API headers (Accept: application/json, X-Requested-With,
            # Origin) which, once signed in, make tv.apple.com return a non-HTML
            # response with no embedded tokens. Override them per request.
            html = self.session.get(WEB_HOME, headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Content-Type": None,
                "X-Requested-With": None,
                "Origin": None,
                "Referer": None,
            }, timeout=30).text
            m = re.search(r'"utsk"\s*:\s*"([^"]+)"', html)
            if m:
                boot["utsk"] = m.group(1)
            m = re.search(r'"developerToken"\s*:\s*"([A-Za-z0-9_.\-]{20,})"', html)
            if m:
                boot["developer_token"] = m.group(1)
            m = re.search(r'"storefrontId"\s*:\s*"?(\d+)"?', html)
            if m:
                boot["storefront"] = m.group(1)
            # Present only when the session is signed in to tv.apple.com; this
            # is the account media-user-token needed for playback.
            m = re.search(r'"userToken"\s*:\s*"([^"]+)"', html)
            if m:
                boot["user_token"] = m.group(1)
                self.auth.tokens["media_user_token"] = m.group(1)
                self.auth.save()
        except Exception as exc:
            kodiutils.log_error("Bootstrap scrape failed: %s" % type(exc).__name__)
        # The pasted token wins over the scrape: if it is set, use it even when
        # the scrape found one, since the point of overriding is to replace a
        # token the scrape can no longer be trusted to read.
        if override:
            boot["developer_token"] = override
            kodiutils.log("Using pasted developer token override")
        # Fall back to the last good tokens if this scrape came up empty.
        cached = self.auth.tokens.get("boot") or {}
        if not boot["utsk"]:
            boot["utsk"] = cached.get("utsk")
        if not boot["developer_token"]:
            boot["developer_token"] = cached.get("developer_token")
        if not boot["utsk"] and boot["developer_token"]:
            # The shell no longer carried one; ask for a session token the way
            # the web app itself does.
            boot["utsk"] = self._request_utsk(boot["developer_token"],
                                              boot["storefront"])
        if not boot["utsk"]:
            kodiutils.log_error("Could not obtain utsk token from tv.apple.com")
        else:
            self.auth.tokens["boot"] = {"utsk": boot["utsk"],
                                        "developer_token": boot["developer_token"],
                                        "storefront": boot["storefront"],
                                        "stamp": time.time()}
            self.auth.save()
        self._boot = boot
        return boot

    def _request_utsk(self, developer_token, storefront):
        """Ask Apple for a UTS session token instead of scraping one.

        The web app posts its feature flags to /configurations and reads utsk
        back from utskProps. Scraping the HTML shell is still tried first
        because it also yields the developer token, which this does not.
        """
        headers = {"authorization": "Bearer " + developer_token,
                   "Content-Type": "application/json",
                   "Origin": WEB_HOME}
        mut = self._media_user_token()
        if mut:
            headers["media-user-token"] = mut
        params = {"caller": "web", "locale": self._locale(), "pfm": "web",
                  "sfh": storefront, "v": UTS_VERSION}
        try:
            resp = self.session.post(
                UTS_BASE + "/configurations", params=params, headers=headers,
                data=json.dumps(CLIENT_FEATURE_FLAGS, separators=(",", ":")),
                timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("configurations -> %s %s"
                                    % (resp.status_code, resp.text[:200]))
                return None
            props = ((resp.json().get("data") or {}).get("utskProps")) or {}
            if props.get("utsk"):
                kodiutils.log("Obtained utsk from /configurations")
                return props["utsk"]
        except Exception as exc:
            kodiutils.log_error("configurations request failed: %s" % type(exc).__name__)
        return None

    def _media_user_token(self):
        # Stripped: a pasted line break makes the request fail, with the token
        # in the error
        tok = ((kodiutils.get_setting("media_user_token") or "").strip()
               or self._bootstrap().get("user_token")
               or self.auth.tokens.get("media_user_token"))
        if tok:
            return tok
        # Signed in but no token yet: mint one via the store-login exchange.
        if self.auth.tokens.get("authenticated"):
            dev = self._bootstrap().get("developer_token")
            if dev:
                return self.auth.authorize_media(dev)
        return None

    def _storefront(self):
        return kodiutils.get_setting("storefront") or self._bootstrap().get("storefront") or DEFAULT_STOREFRONT

    def _locale(self):
        return kodiutils.get_setting("locale") or DEFAULT_LOCALE

    def _params(self, extra=None):
        params = {
            "caller": "web",
            "pfm": "web",
            "v": UTS_VERSION,
            "locale": self._locale(),
            "sf": self._storefront(),
            "utscf": UTS_CLIENT_FLAGS,
            "utsk": self._bootstrap().get("utsk") or "",
        }
        if extra:
            params.update(extra)
        return params

    def _uts_headers(self):
        """Identify the account on catalogue requests.

        Without these the responses are the signed-out ones: a canvas comes
        back with no personalised shelves (no Continue Watching) and the
        watchlist shelf is empty. The site sends both on every UTS call.
        """
        headers = {"Origin": WEB_HOME}
        token = self._bootstrap().get("developer_token")
        if token:
            headers["authorization"] = "Bearer " + token
        mut = self._media_user_token()
        if mut:
            headers["media-user-token"] = mut
        return headers

    def _get_json(self, path, extra_params=None, _retried=False, quiet_404=False):
        try:
            resp = self.session.get(UTS_BASE + path, params=self._params(extra_params),
                                    headers=self._uts_headers(), timeout=30)
            if resp.status_code in (401, 403) and not _retried:
                # The cached session token has been rejected: get a fresh one
                # and try once more, so a stale cache costs a retry rather
                # than a failed screen.
                kodiutils.log("UTS %s -> %s; refreshing tokens" % (path, resp.status_code))
                self._bootstrap(force=True)
                return self._get_json(path, extra_params, _retried=True,
                                      quiet_404=quiet_404)
            if resp.status_code != 200:
                # A 404 is expected on some calls (a game with no key plays),
                # so the caller can ask for it not to be logged as an error.
                if not (quiet_404 and resp.status_code == 404):
                    kodiutils.log_error("UTS %s -> %s %s"
                                        % (path, resp.status_code, resp.text[:200]))
                return None
            return resp.json()
        except Exception as exc:
            kodiutils.log_error("UTS request error %s: %s" % (path, type(exc).__name__))
            return None

    # -- catalogue -------------------------------------------------------

    def get_channels(self):
        """The brand tabs Apple lists across the top of its home page -- Apple
        TV+ and each sports brand (MLS, Formula 1, and any Apple adds later).

        Read live from the same place the web app reads its navigation from:
        /configurations returns data.applicationProps.tabs, one Brand target
        per tab, each with the brand's channel id and a localised title.
        Discovering them means a league Apple launches needs no code change and
        every name comes straight from Apple. Cached on disk for an hour; on any
        failure (or a response naming no brand tab) the built-in list stands in
        so the tabs never vanish.
        """
        cached = self.auth.tokens.get("channels") or {}
        items = cached.get("items")
        stamp = cached.get("stamp") or 0
        # The marker moves when the source changes, so a cache written by an
        # older build (e.g. the /channels catalogue that mislisted every
        # subscription channel) is ignored rather than shown for its last hour.
        fresh = (cached.get("src") == CHANNELS_CACHE_VERSION
                 and 0 <= time.time() - stamp < BOOT_CACHE_SECONDS)
        if items and fresh:
            return [(c["id"], c["name"]) for c in items]
        found = self._fetch_channels()
        if found:
            self.auth.tokens["channels"] = {
                "items": [{"id": i, "name": n} for i, n in found],
                "stamp": time.time(), "src": CHANNELS_CACHE_VERSION}
            self.auth.save()
            return found
        # A stale but same-source cache still beats the built-in list if the
        # fetch just failed; a mismatched-source one is dropped.
        if items and cached.get("src") == CHANNELS_CACHE_VERSION:
            return [(c["id"], c["name"]) for c in items]
        return list(CHANNELS)

    def _fetch_channels(self):
        """The brand tabs, plus the Apple TV Channels the account subscribes to.

        Two sources, because they answer two different questions. The web app's
        navigation (/configurations -> applicationProps.tabs) lists the brand
        tabs -- Apple TV+, MLS, Formula 1 -- and is the reliable source for
        those. The Android app's /uts/v3/channels returns the whole Apple TV
        Channels catalogue (Paramount+, STARZ, MGM+, ... some 36 of them), far
        too many to list and most not watchable, so it is filtered to the ones
        the account is actually subscribed to and those are appended. A title in
        a channel you do not subscribe to has no entitled stream -- Apple only
        offers to buy or rent it through iTunes -- which is why listing only
        subscribed channels keeps the menu to what will actually play.
        """
        tabs = self._channels_from_config()
        out, seen = [], set()
        for cid, name in tabs + self._subscribed_channels():
            if cid in seen:
                continue
            seen.add(cid)
            out.append((cid, name))
        # Anchor Apple TV+ even if the tab read failed but subscribed channels
        # came back, so the main brand is never dropped from the menu.
        if out and not any(cid == APPLE_TV_PLUS_CHANNEL for cid, _ in out):
            out.insert(0, (APPLE_TV_PLUS_CHANNEL, "Apple TV+"))
        return out

    def _subscribed_channels(self):
        """The Apple TV Channels the account subscribes to, from /channels.

        Response shape is data.channels, a map of channel id -> channel; only
        the subscribed ones are wanted. The field name is logged from a live
        sample (isSubscribed on the canvas channel map) so a differing key shows
        up rather than silently listing nothing.
        """
        data = self._vz_json("/channels", quiet=True)
        node = ((data or {}).get("data") or {}) if isinstance(data, dict) else {}
        channels = node.get("channels")
        if not isinstance(channels, dict) or not channels:
            return []
        sample = next((v for v in channels.values() if isinstance(v, dict)), {})
        kodiutils.log("channels endpoint: %d channel(s); sample keys=%s"
                      % (len(channels), sorted(sample.keys())))
        # Sanity check the flag against a channel the account is known to hold:
        # Apple TV+ itself. If its isSubscribed is not true here, the flag is not
        # populated for this caller and the empty subscribed list is a false
        # negative rather than a genuine "no add-on channels".
        atvp = channels.get(APPLE_TV_PLUS_CHANNEL)
        if isinstance(atvp, dict):
            kodiutils.log("channels endpoint: Apple TV+ isSubscribed=%s"
                          % atvp.get("isSubscribed"))
        out = []
        for cid, ch in channels.items():
            if not isinstance(ch, dict):
                continue
            if cid == APPLE_TV_PLUS_CHANNEL or cid == ITUNES_CHANNEL \
                    or ch.get("isItunes") or ch.get("isAppleTvPlus"):
                continue
            if not (ch.get("isSubscribed") or ch.get("subscribed")):
                continue
            out.append((cid, ch.get("name") or ch.get("title") or cid))
        kodiutils.log("Subscribed channels: %s"
                      % (", ".join(n for _, n in out) or "(none)"))
        return out

    def _channels_from_config(self):
        """Read the brand tabs off /configurations (applicationProps.tabs)."""
        boot = self._bootstrap()
        if not boot.get("developer_token"):
            return []
        # The web nav call keys the storefront as sfh and sends no utsk/utscf,
        # so this asks exactly as the site does rather than via _params.
        params = {"caller": "web", "locale": self._locale(), "pfm": "web",
                  "sfh": self._storefront(), "v": UTS_VERSION}
        try:
            resp = self.session.get(UTS_BASE + "/configurations", params=params,
                                    headers=self._uts_headers(), timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("configurations (channels) -> %s %s"
                                    % (resp.status_code, resp.text[:200]))
                return []
            tabs = (((resp.json().get("data") or {})
                     .get("applicationProps") or {}).get("tabs")) or []
        except Exception as exc:
            kodiutils.log_error("Channels fetch failed: %s" % type(exc).__name__)
            return []
        out, seen = [], set()
        for tab in tabs:
            target = tab.get("target") or {}
            if target.get("type") != "Brand":
                continue
            cid = target.get("id")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            # Apple names the originals brand "Apple TV"; the addon has always
            # called it "Apple TV+", so keep that clearer label and take Apple's
            # own title for every other brand.
            name = ("Apple TV+" if cid == APPLE_TV_PLUS_CHANNEL
                    else (tab.get("title") or cid))
            out.append((cid, name))
        # The Apple TV+ brand anchors the menu, so make sure it leads even if it
        # is ever absent from the tab list.
        if not any(cid == APPLE_TV_PLUS_CHANNEL for cid, _ in out):
            out.insert(0, (APPLE_TV_PLUS_CHANNEL, "Apple TV+"))
        kodiutils.log("Channels via tabs: %d brand tab(s): %s"
                      % (len(out), ", ".join(n for _, n in out)))
        return out

    def get_originals_shelves(self):
        return self.get_channel_shelves(APPLE_TV_PLUS_CHANNEL)

    def get_channel_shelves(self, channel_id, max_pages=10):
        """Shelves of one brand tab (Apple TV+, MLS, Formula 1, ...)."""
        return self._canvas_shelves(
            "/canvases/channels/%s" % channel_id,
            {"includePlatter": "true", "platterPassThrough": "true"},
            channel_id, max_pages)

    def get_room_shelves(self, room_id, channel_id=None, max_pages=10):
        """Shelves of a room -- a browse category such as Kids & Family.

        Rooms are canvases like the channel tabs, keyed by canvasType: the
        site opens one with /canvases/rooms/{id}?ctx_brand={channel}.
        """
        return self._canvas_shelves(
            "/canvases/rooms/%s" % room_id,
            {"ctx_brand": channel_id or APPLE_TV_PLUS_CHANNEL},
            room_id, max_pages)

    def get_grand_prix_shelves(self, gp_id, channel_id=None, max_pages=10):
        """Shelves of one Grand Prix weekend (its sessions and highlights)."""
        return self._canvas_shelves(
            "/canvases/grandPrix/%s" % gp_id,
            {"ctx_brand": channel_id or F1_CHANNEL},
            gp_id, max_pages)

    def get_team_shelves(self, team_id, max_pages=10):
        """Shelves of a team page (an MLS club).

        Another canvas type; the site asks for it with no ctx parameters at
        all, unlike a room.
        """
        return self._canvas_shelves(
            "/canvases/teams/%s" % team_id, {}, team_id, max_pages)

    def set_team_favourite(self, team_id, favourite=True):
        """Follow or unfollow a club, as the heart on its page does."""
        return self._list_request("/favorite-teams", team_id, favourite)

    def mark_cached_favourite(self, team_id, favourite):
        """Flip a club's cached follow flag so a follow shows on refresh.

        The Following folder and the club tiles read the follow state from the
        canvas cache, not the server, so following a club otherwise shows no
        change until the tab is fetched afresh (leaving to the main menu and
        back). Patch every cached canvas that lists the club, which is what
        lets a refresh of the current screen reflect the change at once.
        """
        if not team_id:
            return
        for channel_id, _name in CHANNELS:
            cache_name = self._canvas_cache_name(channel_id)
            cache = kodiutils.read_json(cache_name, default=None)
            if not isinstance(cache, dict):
                continue
            changed = False
            for entry in cache.values():
                items = entry.get("items") if isinstance(entry, dict) else entry
                for item in items or []:
                    if (isinstance(item, dict) and item.get("id") == team_id
                            and item.get("favourite") != favourite):
                        item["favourite"] = favourite
                        changed = True
            if changed:
                kodiutils.write_json(cache_name, cache)

    def set_watchlisted(self, content_id, watchlisted=True):
        """Add a title or event to the account's Up Next list, or remove it."""
        return self._list_request("/watchlist", content_id, watchlisted)

    def set_watched(self, content_id):
        """Mark a title watched on the account, as the web 'Mark as Watched' does.

        Apple records it with POST /play-history {"id": ...} -- the same request
        shape as the watchlist and favourite-clubs writes (captured on the web
        client marking an episode watched).
        """
        return self._list_request("/play-history", content_id, True)

    def get_related(self, content_id, league_id=None):
        """"More like this" for a title, or the other games in a league.

        Both are ordinary shelves keyed by the content id, differing only in
        the context parameter each wants.
        """
        if league_id:
            shelf = "uts.col.SportsRelated.%s" % content_id
            params = {"ctx_league": league_id}
        else:
            shelf = "uts.col.ContentRelated.%s" % content_id
            params = {"ctx_contentId": content_id}
        data = self._get_json("/shelves/%s" % shelf, params)
        node = ((data or {}).get("data") or {}).get("shelf")
        if not isinstance(node, dict):
            return []
        return self._extract_items(node.get("items"))

    # -- discovery and standings (uts/v3/mcp/*, /leagues, /league-standings) --
    # Routes from Apple's UTS endpoint registry (/configurations), each
    # answering the web caller's ordinary params and headers.

    def get_mcp_shelf(self, path, max_pages=5):
        """A discovery list (/mcp/trending, /mcp/apple-tv-browse-by-genre/{id},
        ...): (title, entries), following its nextToken.

        Trending spans every channel and the store: of 100 titles, 36 were
        only on other services or for sale, and can't be played here. Those
        are left out; one whose record didn't arrive stays."""
        items, seen, title, token = [], set(), "", None
        for _ in range(max_pages):
            data = self._get_json("/mcp/%s" % path, {"nextToken": token} if token else {})
            shelf = ((data or {}).get("data") or {}).get("shelf")
            if not isinstance(shelf, dict):
                break
            title = title or ((shelf.get("header") or {}).get("title") or "")
            page = self._extract_items(shelf.get("items"))
            for item in page:
                if item.get("id") not in seen:
                    seen.add(item.get("id"))
                    items.append(item)
            token = shelf.get("nextToken") or None
            if not token or not page:
                break
        self.add_title_details(items)
        shown = [e for e in items if e.get("offered") is not False]
        if len(shown) < len(items):
            kodiutils.log("%s: %d title(s) not on Apple TV+ left out"
                          % (path, len(items) - len(shown)))
        return title, shown

    def add_title_details(self, items):
        """Fill in what a list item lacks (description, rating, studio, cast,
        every genre) from each title's own record, /mcp/content-details/{id},
        or /episodes/{id} for an episode, which the first answers empty for.

        Apple's lists send a title, one genre, a date and a length, and the
        batch route (/contents?ids=) has no descriptions either. The records
        are fetched 16 at a time and kept for a week; after DETAILS_WAIT
        seconds the list is shown with what has arrived.
        """
        wanted = [e for e in items if e.get("type") in ("Movie", "Show")
                  or (e.get("type") == "Episode" and not e.get("plot"))]
        if not wanted:
            return items
        scope = "%s_%s" % (self._storefront(), self._locale())
        cache = kodiutils.read_json(TITLE_DETAILS_CACHE, default={}) or {}
        now = time.time()
        known = cache.get("titles") if cache.get("scope") == scope else None
        known = {k: v for k, v in (known or {}).items()
                 if now - v.get("at", 0) < TITLE_DETAILS_AGE and "premiered" in v}
        missing = {e["id"]: e["type"] for e in wanted if e["id"] not in known}
        if missing:
            import concurrent.futures
            params, headers = self._params(), self._uts_headers()

            def fetch(content_id):
                route = ("episodes" if missing[content_id] == "Episode"
                         else "mcp/content-details")
                resp = self.session.get(
                    "%s/%s/%s" % (UTS_BASE, route, content_id),
                    params=params, headers=headers, timeout=DETAILS_WAIT)
                if resp.status_code != 200:
                    return None
                return resp.json().get("data") or None

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=16)
            jobs = {pool.submit(fetch, cid): cid for cid in missing}
            done, late = concurrent.futures.wait(jobs, timeout=DETAILS_WAIT)
            for job in late:
                job.cancel()
            pool.shutdown(wait=False)
            failed = len(late)
            for job in done:
                try:
                    data = job.result()
                except Exception:
                    data = None
                if data and data.get("content"):
                    known[jobs[job]] = dict(self._title_details(data), at=now)
                else:
                    failed += 1
            kodiutils.log("Title details: %d fetched, %d not available"
                          % (len(missing) - failed, failed))
            kodiutils.write_json(TITLE_DETAILS_CACHE, {"scope": scope, "titles": known})
        for entry in wanted:
            for key, value in (known.get(entry["id"]) or {}).items():
                if key == "offered":
                    entry[key] = value
                # The record has every genre and the real description, where
                # the item has one genre and at most a marketing line
                elif key != "at" and value and (key in ("genres", "plot") or not entry.get(key)):
                    entry[key] = value
        return items

    def _title_details(self, data):
        content = data["content"]
        playables = data.get("playables") or {}
        if isinstance(playables, dict):
            playables = list(playables.values())
        # On Apple TV+, or something in it is free elsewhere (a first episode).
        # Not the account's own entitlement: Apple's answers to this route
        # differed for one account from request to request.
        offered = any(p.get("channelId") == APPLE_TV_PLUS_CHANNEL or p.get("isEntitledToPlay")
                      for p in playables if isinstance(p, dict)) if playables else None
        premiered = self._release_date(content.get("releaseDate"))
        rating = content.get("rating")
        cast = []
        for person in self._as_list((content.get("rolesSummary") or {}).get("castDetails")):
            name = person.get("title") or person.get("name") if isinstance(person, dict) else None
            if name:
                cast.append({"name": name, "role": person.get("characterName") or "",
                             "art": self._person_art(person.get("images") or {})})
        return {
            "plot": content.get("description") or content.get("heroDescription"),
            "tagline": content.get("heroDescription"),
            "genres": [g["name"] for g in self._as_list(content.get("genres"))
                       if isinstance(g, dict) and g.get("name")],
            "mpaa": rating.get("displayName") if isinstance(rating, dict) else None,
            "studio": content.get("studio"),
            "duration": content.get("duration"),
            "premiered": premiered,
            "year": premiered[:4] if premiered else None,
            "cast": cast,
            "offered": offered,
        }

    def get_genres(self):
        """[(identifier, name)] of the discovery genres (/mcp/genres)."""
        data = self._get_json("/mcp/genres", {})
        return [(g["identifier"], g.get("name") or g["identifier"])
                for g in ((data or {}).get("data") or {}).get("genres") or [] if g.get("identifier")]

    # A brand tab's league, by the league's abbreviation in /leagues.
    LEAGUE_CHANNELS = {"mls": MLS_CHANNEL, "formula1": F1_CHANNEL}

    def get_league_for_channel(self, channel_id):
        """The /leagues id of a sports brand tab (MLS, Formula 1), or None."""
        data = self._get_json("/leagues", {})
        for league in ((data or {}).get("data") or {}).get("leagues") or []:
            if self.LEAGUE_CHANNELS.get(league.get("abbreviation")) == channel_id:
                return league.get("id")
        return None

    def get_standings(self, league_id):
        """A league's tables: [{"title", "rows", "cutoffs"}], rows as Apple
        sends them (ranking, title, points, wins/ties/losses, gamesPlayed,
        goalDifference, teamLogo, id, type); cutoffs are the rankings after
        which Apple draws a playoff line, with its kind."""
        data = self._get_json("/league-standings/%s" % league_id, {})
        out = []
        for group in ((data or {}).get("data") or {}).get("standings") or []:
            out.append({"title": group.get("title") or "",
                        "rows": group.get("teams") or [],
                        "cutoffs": {c.get("index"): c.get("type") for c in group.get("playoffCutoffs") or []}})
        return out

    # A match page carries these alongside its clubs and related games. Like
    # the clubs shelf they take no context parameters, and their items are the
    # clip types that carry their stream inline rather than having a page.
    EVENT_SHELVES = {"highlights": "uts.col.SportsHighlights",
                     "spotlight": "uts.col.MatchSpotlight",
                     "weekend": "uts.col.F1GrandPrixWeekendSchedule"}

    def get_event_extras(self, event_id, kind="highlights"):
        """One of the shelves on a match or race page.

        The shelf is found on the event's own page rather than addressed
        directly, because two of the three cannot be addressed: highlights and
        spotlight are keyed by the event, but a Grand Prix weekend is keyed by
        a league id that appears nowhere else -- the races it lists report a
        different league of their own.

        Not every event has every shelf. Of three MLS matches captured, all
        had highlights and one had a spotlight; both F1 races had all three,
        and neither had the clubs or related shelves an MLS match carries.
        """
        prefix = self.EVENT_SHELVES.get(kind)
        if not prefix:
            return []
        data = self._get_json("/sporting-events/%s" % event_id, {})
        canvas = ((data or {}).get("data") or {}).get("canvas") or {}
        for shelf in canvas.get("shelves") or []:
            if str(shelf.get("id") or "").startswith(prefix):
                return self._extract_items(shelf.get("items"))
        return []

    def get_event_clubs(self, event_id):
        """The clubs playing in a match; it takes no context parameters."""
        data = self._get_json("/shelves/uts.col.Teams.%s" % event_id, {})
        node = ((data or {}).get("data") or {}).get("shelf")
        if not isinstance(node, dict):
            return []
        return self._extract_items(node.get("items"))

    def logout(self):
        """End the session with Apple as well as forgetting it locally.

        The site posts to both the v1 and v2 endpoints; each takes the bearer
        token, no body. Failure is not fatal -- the local tokens are cleared
        either way -- so this only reports whether Apple acknowledged.
        """
        bearer = self._bootstrap().get("developer_token")
        if not bearer:
            return False
        ok = False
        for path in ("/auth/v2/web/logout", "/auth/v1/web/logout"):
            try:
                resp = self.session.post(
                    "https://auth.tv.apple.com" + path,
                    headers={"authorization": "Bearer " + bearer,
                             "Origin": WEB_HOME},
                    timeout=30)
                ok = ok or resp.status_code in (200, 204)
            except Exception as exc:
                kodiutils.log_error("logout %s failed: %s" % (path, type(exc).__name__))
        return ok

    def subscription_status(self):
        """Apple TV+ subscription state, or None when it cannot be read."""
        bearer = self._bootstrap().get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            return None
        try:
            resp = self.session.get(
                SUBSCRIPTION_STATUS_URL,
                headers={"authorization": "Bearer " + bearer,
                         "media-user-token": mut,
                         "Origin": WEB_HOME},
                timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("subscription status -> %s" % resp.status_code)
                return None
            return resp.json()
        except Exception as exc:
            kodiutils.log_error("subscription status failed: %s" % type(exc).__name__)
            return None

    def _list_request(self, path, item_id, add=True):
        """Add to or remove from one of Apple's per-account lists.

        Both the favourite-clubs and watchlist endpoints take the same shape:
        the id goes in a query parameter, POST adds (repeating the id in a
        JSON body) and DELETE removes. Needs a signed-in account.
        """
        bearer = self._bootstrap().get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            kodiutils.log_error("%s needs a signed-in account" % path)
            return False
        headers = {"authorization": "Bearer " + bearer,
                   "media-user-token": mut,
                   "Origin": WEB_HOME}
        url = UTS_BASE + path
        params = self._params({"id": item_id})
        try:
            if add:
                headers["Content-Type"] = "application/json"
                resp = self.session.post(
                    url, params=params, headers=headers,
                    # Compact, to match the body the web client sends byte for
                    # byte rather than only semantically.
                    data=json.dumps({"id": item_id}, separators=(",", ":")),
                    timeout=30)
            else:
                resp = self.session.delete(url, params=params, headers=headers,
                                           timeout=30)
        except Exception as exc:
            kodiutils.log_error("%s request failed: %s" % (path, type(exc).__name__))
            return False
        if resp.status_code != 200:
            kodiutils.log_error("%s -> %s %s"
                                % (path, resp.status_code, resp.text[:200]))
            return False
        return True

    # -- watch history ("now playing") -----------------------------------

    def _consumer_id(self):
        """The account id the now-playing report is filed under (pldfltcid)."""
        cached = self.auth.tokens.get("consumer_id")
        if cached:
            return cached
        bearer = self._bootstrap().get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            return None
        try:
            resp = self.session.get(
                ACCOUNT_INFO_URL,
                headers={"authorization": "Bearer " + bearer,
                         "media-user-token": mut,
                         "Origin": WEB_HOME},
                timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("account infoRefresh -> %s" % resp.status_code)
                return None
            cid = (resp.json() or {}).get("pldfltcid")
        except Exception as exc:
            kodiutils.log_error("account infoRefresh failed: %s" % type(exc).__name__)
            return None
        if cid:
            self.auth.tokens["consumer_id"] = cid
            self.auth.save()
        return cid

    def now_playing_token(self, assets, duration_secs):
        """Exchange a playable's assets for a now-playing pass-through token.

        Apple mints the token that identifies this playback session from the
        playable's own pass-through, its external id and the stream duration.
        """
        passthrough = assets.get("playable_passthrough")
        external_id = assets.get("external_id")
        if not passthrough or not external_id:
            return None
        # A live game (including its start-over stream for Watch from Start,
        # Catch Up, Key Plays and Resume) has a linear-scoped external id that
        # the VOD now-playing endpoint rejects with HTTP 400. Live watch history
        # is Apple's own to keep -- via the streaming lease and its own clients
        # -- so this VOD report never worked for a live event; skip it rather
        # than fire a request that can only fail.
        if assets.get("live"):
            return None
        bearer = self._bootstrap().get("developer_token")
        headers = {"Origin": WEB_HOME}
        if bearer:
            headers["authorization"] = "Bearer " + bearer
        mut = self._media_user_token()
        if mut:
            headers["media-user-token"] = mut
        params = self._params({
            "brandId": assets.get("brand_id") or APPLE_TV_PLUS_CHANNEL,
            "externalId": external_id,
            "hlsAssetDuration": str(int(duration_secs or 0)),
            "playablePassThrough": passthrough,
        })
        # The web client sends utscf here but no utsk; match it.
        params.pop("utsk", None)
        try:
            resp = self.session.get(UTS_BASE + "/contents/play-metadata/vod",
                                    params=params, headers=headers, timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("play-metadata -> %s %s"
                                    % (resp.status_code, resp.text[:200]))
                return None
            return ((resp.json().get("data") or {}).get("nowPlayingPassThrough"))
        except Exception as exc:
            kodiutils.log_error("play-metadata failed: %s" % type(exc).__name__)
            return None

    def report_now_playing(self, token, position_secs, duration_secs, finished=False):
        """Tell Apple where playback has reached, updating Up Next.

        This is what makes a title appear in Continue Watching and resume at
        the right place on Apple's own clients.
        """
        if not token:
            return False
        bearer = self._bootstrap().get("developer_token")
        mut = self._media_user_token()
        consumer = self._consumer_id()
        if not bearer or not mut or not consumer:
            return False
        head = int(max(0, position_secs) * 1000)
        length = int(max(0, duration_secs) * 1000)
        body = {
            "context": {
                "user": {"id": consumer, "keyspace": "cid"},
                "userAgent": self.session.headers.get("User-Agent", ""),
                "appleStoreFront": int(self._storefront()),
                "source": "Client_Device",
                "cadence": "Contract",
                "bundleId": "com.apple.tv",
                "millisecondsSinceEvent": 0,
            },
            "event": {"vodEvent": {
                "playHeadInMilliseconds": head,
                "mediaLengthInMilliseconds": length,
                "mainContentInfo": {
                    "isDone": "Done" if finished else "Not_Done",
                    "playHeadInMilliseconds": head,
                    "lengthInMilliseconds": length,
                    "passThrough": token,
                },
            }},
        }
        try:
            resp = self.session.post(
                NOW_PLAYING_URL,
                headers={"authorization": "Bearer " + bearer,
                         "media-user-token": mut,
                         # Apple's own client sends text/plain here, not JSON.
                         "Content-Type": "text/plain;charset=UTF-8",
                         "Origin": WEB_HOME},
                data=json.dumps(body, separators=(",", ":")), timeout=30)
        except Exception as exc:
            kodiutils.log_error("now-playing report failed: %s" % type(exc).__name__)
            return False
        if resp.status_code not in (200, 202, 204):
            kodiutils.log_error("now-playing -> %s %s"
                                % (resp.status_code, resp.text[:200]))
            return False
        return True

    def _canvas_shelves(self, path, params, cache_key, max_pages=10):
        """Walk a canvas to its last page and cache each shelf's first page.

        A canvas is paged: the response carries canvas.nextToken, an offset to
        hand back as the nextToken parameter for the next batch of shelves.
        The site itself walks this until a page comes back with no shelves and
        no token, which is where the last one stops.
        """
        shelves = []
        seen = set()
        token = None
        for _ in range(max_pages):
            request = dict(params)
            if token:
                request["nextToken"] = token
            data = self._get_json(path, request)
            if not data:
                break
            page = self._extract_shelves(data)
            for shelf in page:
                if shelf["id"] not in seen:
                    seen.add(shelf["id"])
                    shelves.append(shelf)
            token = self._canvas_next_token(data)
            if not token or not page:
                break
        # Cache each shelf's first page and what is needed to fetch the rest.
        # Kept per canvas so opening another does not evict this one's.
        cache = {s["id"]: {"items": s["items"], "next": s.get("next"),
                           "ctx": s.get("ctx") or {}}
                 for s in shelves if s.get("id")}
        kodiutils.write_json(self._canvas_cache_name(cache_key), cache)
        return shelves

    @staticmethod
    def _canvas_next_token(data):
        """The canvas' own paging offset, absent once the shelves run out."""
        root = data.get("data") if isinstance(data, dict) and "data" in data else data
        canvas = root.get("canvas") if isinstance(root, dict) else None
        token = canvas.get("nextToken") if isinstance(canvas, dict) else None
        return str(token) if token not in (None, "") else None

    def get_shelf_items(self, shelf_id, channel_id=None, max_pages=20):
        """A shelf's items, following its own paging to the end.

        The canvas only sends a shelf's first page. Handing its nextToken back
        to /shelves/{id}, along with the ctx_* parameters the shelf's url
        spells out, returns the next batch; the last page carries no token.
        """
        cache = kodiutils.read_json(
            self._canvas_cache_name(channel_id or APPLE_TV_PLUS_CHANNEL),
            default={}) or {}
        entry = cache.get(shelf_id)
        if not entry:
            return []
        if isinstance(entry, list):
            return entry  # cache written by an older version of the addon

        cached = entry.get("items") or []
        ctx = entry.get("ctx") or {}
        if not ctx:
            return cached

        # Fetch the shelf afresh rather than continuing from the copy the
        # canvas embedded. Personalised shelves return a different selection
        # each time, so pairing a stale first page with freshly-paged ones
        # would leave holes; the site refetches from the start too.
        items = []
        seen = set()
        token = None
        for _ in range(max_pages):
            params = dict(ctx)
            if token:
                params["nextToken"] = token
            data = self._get_json("/shelves/%s" % shelf_id, params)
            shelf = ((data or {}).get("data") or {}).get("shelf")
            if not isinstance(shelf, dict):
                break
            page = self._extract_items(self._filter_upnext_raw(shelf, shelf.get("items")))
            for item in page:
                if item.get("id") not in seen:
                    seen.add(item.get("id"))
                    items.append(item)
            # Never build a token: the format varies by shelf (20:0:20,
            # 1:0:20, then 40:0:40) and only Apple's reply knows the next one.
            token = shelf.get("nextToken") or None
            if not token or not page:
                break
        return items or cached

    def _canvas_cache_name(self, channel_id):
        """Cache a signed-in canvas apart from a signed-out one.

        The two are different documents -- only the signed-in one carries the
        personalised shelves, Continue Watching among them -- so sharing a
        file meant signing in kept serving the anonymous copy until it aged
        out, and signing out kept serving the personalised one.
        """
        who = "user" if self._media_user_token() else "anon"
        return CANVAS_CACHE % ("%s_%s" % (str(channel_id).replace("/", "_"), who))

    def search(self, query):
        """Everything Apple finds for a term, not just the type-ahead.

        topResultsOnly is what the site sends while someone is still typing:
        one shelf of ten mixed hits. The full search returns Top Results plus
        a Movies shelf plus a TV Shows shelf, and the shelves overlap, so a
        title in Top Results and again under Movies is listed once.

        Which catalogue is searched is the caller's doing. tv.apple.com's
        search answers with Apple TV+ titles, while the same API asked as the
        store app also returns titles that exist only as purchases (Green Book,
        Oppenheimer, ...). Purchases license under FairPlay's device-keybag
        wall and may not play here, so by default the store is left out and
        search lists what can actually be watched; turning "Search Apple TV+
        only" off searches everything. Filtering the store results down to what
        the account owns would cost one request per hit and is not attempted.
        """
        if kodiutils.get_setting_bool("search_appletv_only", True):
            return self._search_results(
                self._get_json("/search", {"searchTerm": query}))
        data = self._store_json("/search", {"searchTerm": query})
        if not data:
            kodiutils.log("Store search unavailable; falling back to the web "
                          "search, which lists Apple TV+ titles only")
            data = self._get_json("/search", {"searchTerm": query})
        return self._search_results(data)

    def _search_results(self, data):
        """Flatten a search response's shelves, keeping each title once."""
        items = []
        seen = set()
        for shelf in self._extract_shelves(data):
            for item in shelf["items"]:
                key = item.get("id")
                if key:
                    if key in seen:
                        continue
                    seen.add(key)
                items.append(item)
        return self._stamp_resume(items)

    def search_hints(self, term):
        """Apple's search suggestions for a partly-typed term."""
        data = self._get_json("/search/hints", {"searchTerm": term})
        hints = ((data or {}).get("data") or {}).get("hints")
        out = []
        for hint in hints or []:
            if isinstance(hint, dict) and hint.get("searchTerm"):
                out.append({"term": hint["searchTerm"],
                            "label": hint.get("displayTerm") or hint["searchTerm"]})
        return out

    def get_search_landing(self):
        """The browse page Apple shows before anything is typed."""
        return self._canvas_shelves("/search/landing", {}, "search_landing")

    def get_show_seasons(self, show_id):
        """A show's seasons, when it has more than one.

        Asking for the episode list with includeSeasonSummary returns a
        seasonSummaries array alongside it, which is where the site gets the
        season picker. Returns [] for a show with a single season, so the
        caller can go straight to the episodes.
        """
        data = self._get_json("/shows/%s/episodes" % show_id,
                              {"includeSeasonSummary": "true"})
        summaries = self._deep_find(data, "seasonSummaries") if data else None
        seasons = []
        for raw in self._as_list(summaries):
            if not isinstance(raw, dict) or raw.get("seasonNumber") is None:
                continue
            seasons.append({
                "number": raw.get("seasonNumber"),
                "title": raw.get("title") or "Season %s" % raw.get("seasonNumber"),
                "count": raw.get("episodeCount"),
            })
        return seasons if len(seasons) > 1 else []

    def get_show_episodes(self, show_id, page=30, max_pages=25, season=None):
        """Return a show's episodes (paginated via nextToken 'offset:size').

        A season is filtered from the full list rather than requested: the
        capture shows the site paging every episode with
        selectedSeasonEpisodesOnly=false, and no per-season request to copy.
        """
        episodes = []
        offset = 0
        for _ in range(max_pages):
            data = self._get_json(
                "/shows/%s/episodes" % show_id,
                {"nextToken": "%d:%d" % (offset, page),
                 "includeSeasonSummary": "false",
                 "selectedSeasonEpisodesOnly": "false"},
            )
            raw_eps = self._deep_find(data, "episodes") if data else None
            if not raw_eps:
                break
            for raw in raw_eps:
                item = self._map_item(raw, force_type="Episode")
                if item:
                    episodes.append(item)
            if len(raw_eps) < page:
                break
            offset += page
        if season is not None:
            episodes = [e for e in episodes if str(e.get("season")) == str(season)]
        return self._stamp_resume(self._harvest_streams(episodes))

    def next_episode_id(self, content_id):
        """The content id of the episode after this one in its show, or None."""
        nxt = self.next_episode(content_id)[1]
        return nxt.get("id") if nxt else None

    def next_episode(self, content_id):
        """(this episode, the next one) as episode items, either None.

        Reads the playing episode's show, season and number from its detail
        document, lists the show's episodes and returns the next one in
        (season, episode) order. Best-effort: returns None (and logs what it
        was missing) rather than guess, so a lookup that cannot resolve simply
        leaves the Next-episode button off.
        """
        data, _mut = self._detail_json(content_id, "Episode")
        if not data:
            return None, None
        show_id = (self._deep_find(data, "showId")
                   or self._deep_find(data, "showContentId"))
        cur_season = self._deep_find(data, "seasonNumber")
        cur_episode = self._deep_find(data, "episodeNumber")
        if not show_id or cur_season is None or cur_episode is None:
            kodiutils.log("Next episode: show/season/episode not found "
                          "(show=%s season=%s episode=%s)"
                          % (show_id, cur_season, cur_episode))
            return None, None
        try:
            cur = (int(cur_season), int(cur_episode))
        except (TypeError, ValueError):
            return None, None
        ordered = []
        for e in self.get_show_episodes(show_id):
            try:
                ordered.append(((int(e["season"]), int(e["episode"])), e))
            except (KeyError, TypeError, ValueError):
                continue
        ordered.sort(key=lambda pair: pair[0])
        for idx, (key, item) in enumerate(ordered):
            if key == cur:
                nxt = ordered[idx + 1][1] if idx + 1 < len(ordered) else None
                if nxt:
                    kodiutils.log("Next episode of %s: %s" % (content_id, nxt.get("id")))
                return item, nxt
        return None, None

    # -- playback --------------------------------------------------------

    def list_playables(self, content_id, item_type="Movie"):
        """The feeds a title offers and whether it is airing live.

        Returns {"feeds": [...], "live": bool}. A match is published several
        times over: a full replay beside a ten minute recap, and one feed per
        commentary language, differing by externalId. While a game is airing,
        each feed is marked airingType Live -- which is when "watch from the
        start" (the startOver stream) applies.
        """
        self.last_error = None
        data, _mut = self._detail_json(content_id, item_type)
        if data is None:
            return {"feeds": [], "live": False}
        playables = self._deep_find(data, "playables")
        candidates = list(playables.values()) if isinstance(playables, dict) \
            else (playables or [])
        feeds = []
        live = False
        for playable in candidates:
            if not isinstance(playable, dict):
                continue
            assets = playable.get("assets")
            if not isinstance(assets, dict) or not assets.get("hlsUrl"):
                continue
            if not playable.get("isEntitledToPlay"):
                continue
            if playable.get("airingType") == "Live":
                live = True
            locale = playable.get("primaryLocale") or {}
            feeds.append({
                "external_id": playable.get("externalId"),
                "title": playable.get("title") or "",
                "duration": playable.get("duration"),
                "language": locale.get("displayName") or "",
                "locale": locale.get("locale") or "",
            })
        # Offer the configured language first: Apple lists the feeds in no fixed
        # order (Spanish came before English on an MLS game), so the top of the
        # picker was as likely to be a language you did not want as one you did.
        pref = (kodiutils.get_setting("locale") or "en-US").split("-")[0].lower()
        feeds.sort(key=lambda f: 0 if (f.get("locale") or "").lower().startswith(pref) else 1)
        return {"feeds": feeds, "live": live}

    def _live_playable(self, data, external_id=None):
        """The live, entitled playable of an event (optionally a named feed)."""
        playables = self._deep_find(data, "playables")
        candidates = list(playables.values()) if isinstance(playables, dict) \
            else (playables or [])
        live = [p for p in candidates if isinstance(p, dict)
                and p.get("airingType") == "Live" and p.get("isEntitledToPlay")]
        if external_id:
            for p in live:
                if p.get("externalId") == external_id:
                    return p
        return live[0] if live else None

    def get_key_plays(self, content_id, item_type="SportingEvent", external_id=None):
        """The key moments of a live game, its paging followed to the end.

        Apple lists them in a key-play shelf keyed by a playablePassThrough that
        names the playable and its key-play collection (referenceId:serviceId).
        Each item states when it happened (startTime/endTime, epoch ms) -- a
        position in the live DVR. Returns [] when there are none yet (a game
        that has only just kicked off), and follows nextToken so a game full of
        them is listed complete.
        """
        import base64
        data, _mut = self._detail_json(content_id, item_type)
        if data is None:
            return []
        playable = self._live_playable(data, external_id)
        if not playable:
            return []
        qp = (playable.get("assets") or {}).get("fpsKeyServerQueryParameters") or {}
        ref = qp.get("reference-id")
        svc = qp.get("service-id") or qp.get("svcId")
        playable_id = playable.get("id")
        if not (playable_id and ref and svc):
            return []
        ppt = base64.b64encode(json.dumps({
            "playableId": playable_id,
            "keyPlayCollectionId": "%s:%s" % (ref, svc),
            "includeGrevyOnPostPlay": True,
            "prioritizeGrevyOnPostPlay": False,
        }, separators=(",", ":")).encode("utf-8")).decode("ascii")
        plays = []
        token = None
        for _ in range(20):
            params = {"playablePassThrough": ppt}
            if token:
                params["nextToken"] = token
            # A game with no key plays (or paged to its end) answers 404; that
            # is not an error worth logging.
            resp = self._get_json("/shelves/key-play", params, quiet_404=True)
            shelf = ((resp or {}).get("data") or {}).get("shelf")
            if not isinstance(shelf, dict):
                break
            for it in shelf.get("items") or []:
                if not isinstance(it, dict) or not it.get("startTime"):
                    continue
                plays.append({
                    "title": it.get("title") or "",
                    "plot": it.get("description") or "",
                    "start_time": it.get("startTime"),
                    "end_time": it.get("endTime"),
                    "art": self._item_art(it.get("images") or {}, "SportingEvent"),
                    "external_id": playable.get("externalId"),
                })
            token = shelf.get("nextToken") or None
            if not token:
                break
        return plays

    @staticmethod
    def _parse_pdt_ms(value):
        """An EXT-X-PROGRAM-DATE-TIME (ISO 8601) as epoch milliseconds."""
        import re, calendar
        m = re.match(r'(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?',
                     value or "")
        if not m:
            return None
        y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
        frac = m.group(7) or "0"
        ms = int((frac + "000")[:3])
        return calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)) * 1000 + ms

    def _manifest_start_ms(self, master_url, headers):
        """Epoch ms of the stream's first segment, for turning a key play's
        wall-clock time into a seek offset. None if it cannot be read."""
        import re
        try:
            resp = self.session.get(master_url, headers=headers, timeout=30)
            if resp.status_code != 200:
                return None
            base = master_url.rsplit("/", 1)[0] + "/"
            lines = resp.text.splitlines()
            variant = None
            for i, ln in enumerate(lines):
                if ln.strip().startswith("#EXT-X-STREAM-INF"):
                    uri = next((x.strip() for x in lines[i + 1:i + 3]
                                if x.strip() and not x.strip().startswith("#")), None)
                    if uri:
                        variant = uri if uri.startswith("http") else base + uri
                        break
            if not variant:
                return None
            vresp = self.session.get(variant, headers=headers, timeout=30)
            m = re.search(r'#EXT-X-PROGRAM-DATE-TIME:(\S+)', vresp.text)
            return self._parse_pdt_ms(m.group(1)) if m else None
        except Exception as exc:
            kodiutils.log_error("Could not read stream start time: %s" % type(exc).__name__)
            return None

    def get_playback(self, content_id, item_type="Movie", external_id=None,
                     start_over=False, seek_plays=None, seek_seconds=None,
                     subtitles=True, from_feature=True):
        # subtitles=False skips the subtitle files (Test connection's play).
        """Resolve a title to an ISA-playable dict, or None.

        start_over asks a live event's manifest for the broadcast from its
        beginning (the web player's "Watch from Start") rather than the live
        edge. seek_seconds jumps the start-over stream straight to a position
        (seconds from that beginning) -- how Resume lands on the saved point.
        """
        self.last_error = None
        # Key plays and a resume position are both offsets into the DVR from the
        # broadcast start, so a play that seeks to one must be the start-over
        # stream.
        if seek_plays or seek_seconds:
            start_over = True
        assets = self._prepare_playback(content_id, item_type, external_id)
        if not assets:
            # A deliberate reason was given -- an event that has not started
            # yet -- so stop and let the caller show it, rather than falling
            # through to an inline stream that does not exist and 404s.
            if self.last_error:
                return None
            # Sports clips have no detail endpoint; fall back to the stream the
            # shelf listed inline, which is the only one Apple ever offers.
            inline = self._cached_stream(content_id)
            if not inline:
                return None
            kodiutils.log("Using the stream listed inline for %s" % content_id)
            self.last_error = None
            assets = self._prepared_from_assets(inline, self._media_user_token())
        if assets.get("manifest") and "linear.tv.apple.com" in assets["manifest"]:
            assets["manifest"] = self._linear_playback_url(assets["manifest"])
        if start_over and assets.get("manifest"):
            assets["manifest"] = self._with_start_over(assets["manifest"])
        # A manifest pasted into the override setting is not a catalogue
        # stream, so an Apple TV+ account token is not what authorises it.
        return self._build_playback(
            assets, require_user_token=not assets.get("override"),
            seek_plays=seek_plays, seek_seconds=seek_seconds,
            subtitles=subtitles, from_feature=from_feature)

    def _write_seek_context(self, manifest_url, headers, seek_plays,
                            seek_seconds=None):
        """Record where the service should seek, or clear it.

        A key play states when it happened as wall-clock time; the stream's
        first segment carries the same clock (PROGRAM-DATE-TIME), so the
        difference is the seek offset in seconds. seek_seconds is already such
        an offset (Resume's saved position), so it is written straight through.
        Written for the service, which owns the player. Cleared when a normal
        play carries neither, so a later stream does not inherit an old seek.
        """
        segments = []
        if seek_seconds and seek_seconds > 0:
            segments = [{"start": float(seek_seconds), "title": "resume"}]
            kodiutils.log("Resume seek: %.1fs from stream start" % seek_seconds)
        elif seek_plays and manifest_url:
            first_ms = self._manifest_start_ms(manifest_url, headers)
            if first_ms:
                for kp in seek_plays:
                    start = kp.get("start_time")
                    if not start:
                        continue
                    seg = {"start": max(0.0, (start - first_ms) / 1000.0),
                           "title": kp.get("title") or ""}
                    end = kp.get("end_time")
                    if end:
                        seg["end"] = max(seg["start"], (end - first_ms) / 1000.0)
                    segments.append(seg)
                kodiutils.log(
                    "Key play offsets: stream starts %d, offsets(s)=%s"
                    % (first_ms, [round(s["start"], 1) for s in segments]))
            else:
                kodiutils.log_error(
                    "Key play: could not read stream start time; no seek")
        kodiutils.write_json(SEEK_CONTEXT, {
            "segments": segments,
            # More than one means "catch up": play each in turn. One means
            # "jump here and carry on".
            "chain": len(segments) > 1,
        })

    @staticmethod
    def _linear_playback_url(url):
        """Match the web player's live-manifest request.

        Apple hands the addon a bare linear hlsUrl (serviceId, l, referenceId).
        The web client, on every live manifest it fetches, additionally sends
        linearScrubbingSupported=true plus the webbrowser/xapsub capability
        flags. linearScrubbingSupported is what makes Apple serve the deep DVR
        window -- the whole broadcast so far rather than only the last minute
        at the live edge -- so Watch from Start reaches the real start and a
        live game can be scrubbed back through its key plays. Without it Apple
        returns a live-edge-only window and any seek clamps to now. Verified
        against the web client's HAR; added idempotently.
        """
        for key, param in (
                ("linearScrubbingSupported=", "linearScrubbingSupported=true"),
                ("webbrowser=", "webbrowser=true"),
                ("xapsub=", "xapsub=accepts-css")):
            if key not in url:
                url += ("&" if "?" in url else "?") + param
        return url

    @staticmethod
    def _with_start_over(url):
        """Ask Apple's linear manifest for the broadcast start.

        A live event served with startOver=true begins at the top of the
        broadcast instead of the live edge -- the request the web player makes
        for its "Watch from Start" button.
        """
        if "startOver=" in url:
            return url
        return url + ("&" if "?" in url else "?") + "startOver=true"

    SUBTITLE_DIR = "subtitles"
    SUBTITLE_BUDGET_SECS = 10

    def _fetch_subtitles(self, master_url, headers, wanted, from_feature=True):
        """Fetch Apple's WebVTT subtitle tracks as local .vtt files.

        InputStream Adaptive lists Apple's WebVTT renditions but does not render
        their cues -- the segments carry an X-TIMESTAMP-MAP its parser
        mishandles, so the track shows in the menu and stays blank. The wanted
        languages are fetched here instead and handed to Kodi as external
        subtitles, which its own renderer displays. Returns local file paths;
        empty when the stream has no WebVTT subtitles (a live event's captions
        are CEA-608 inside the video and cannot be fetched as a file).
        """
        self.feature_start = None
        import os
        import re
        from urllib.parse import urljoin
        try:
            resp = self.session.get(master_url, headers=headers, timeout=30)
            if resp.status_code != 200:
                return []
            lines = resp.text.splitlines()
        except Exception as exc:
            kodiutils.log_error("Subtitle master fetch failed: %s" % type(exc).__name__)
            return []
        # The player is served this same master (license_proxy.share_master),
        # so the subtitles and the video share one pre-roll and one timeline.
        license_proxy.share_master(master_url, resp.text)
        # Each subtitle asset is placed where the video has it (see
        # _subtitle_vtt): one fetch of the lowest video variant.
        starts = self._video_section_starts(master_url, lines, headers)
        # Kodi times an external subtitle by a clock that counts from the
        # start of the stream section the last seek landed in, plus Apple's
        # 10 s timestamp base (measured on Kodi 22 with a test file whose cues
        # name their own time: +10 s with no seek; 48-49 s behind after a jump
        # that landed in Tehran S1E2's recap at 58 s; 145 s behind after one
        # that landed in its episode at 154.5 s). A play that skips the
        # pre-roll or resumes runs in the feature's section, so every cue is
        # placed from the feature's start (origin); one that plays the
        # pre-roll counts from 0. Cues before the origin are dropped.
        origin = 0.0
        pre = license_proxy.pre_roll_seconds(resp.text)
        if from_feature and pre and starts:
            later = [st for st in starts if st >= pre - 1.0]
            origin = later[0] if later else 0.0
        kodiutils.log("Subtitles: from a master with pre-roll %s; %s; timed from %s"
                      % (license_proxy.pre_roll_total(resp.text),
                         "placed on the video's %d section(s)" % len(starts) if starts
                         else "video sections not read, placed by the subtitle playlist",
                         "the feature's start (%.2f s)" % origin if origin else "the stream's start"))
        base = master_url.rsplit("/", 1)[0] + "/"
        # One rendition per distinct track: language tag (es-ES and es-419,
        # zh-Hans and zh-Hant are different subtitles), SDH (the accessibility
        # characteristics: speakers and sounds, for the deaf and hard of
        # hearing) and forced (FORCED=YES: only the foreign-language lines).
        # The first pathway listed is enough.
        renditions = {}
        for ln in lines:
            if not ln.startswith("#EXT-X-MEDIA:") or "TYPE=SUBTITLES" not in ln:
                continue
            lang = (re.search(r'LANGUAGE="([^"]+)"', ln) or (None, ""))[1]
            uri = (re.search(r'URI="([^"]+)"', ln) or (None, ""))[1]
            if not lang or not uri:
                continue
            # Only letters and digits survive into the "<...>.vtt" filename:
            # LANGUAGE comes from the (TLS-fetched, but still external)
            # manifest, so a value like "../../x" must not be able to steer the
            # write out of the subtitles dir.
            tags = lang.split("-")
            code = re.sub(r'[^a-z]', '', tags[0].lower())
            if not code:
                continue
            variant = "-".join(t for t in (re.sub(r'[^A-Za-z0-9]', '', x)[:8]
                                           for x in tags[1:]) if t)
            # Apple tags Mandarin cmn and Cantonese yue (ISO 639-3), which
            # Kodi's language table does not know (it has zh/chi/zho), so the
            # track would show with no language. Both become Chinese; Cantonese
            # keeps its name as the track's variant.
            if code == "cmn":
                code = "zh"
            elif code == "yue":
                code, variant = "zh", "-".join(t for t in ("Cantonese", variant) if t)
            chars = (re.search(r'CHARACTERISTICS="([^"]*)"', ln) or (None, ""))[1]
            sdh = ("public.accessibility.transcribes-spoken-dialog" in chars
                   or "public.accessibility.describes-music-and-sound" in chars)
            forced = bool(re.search(r'(^|[:,])FORCED=YES(,|$)', ln))
            renditions.setdefault((code, variant, sdh, forced), urljoin(base, uri))
        if not renditions:
            return []
        # wanted None means every language Apple offers; a list of language
        # codes means just those, each with all its versions.
        keys = (list(renditions) if wanted is None
                else [k for c in wanted for k in renditions if k[0] == c])
        if not keys:
            return []
        # A region or script is only named where a language has more than
        # one: a lone es-ES stays plain Spanish.
        variants = {}
        for code, variant, _sdh, _forced in renditions:
            variants.setdefault(code, set()).add(variant)
        # Apple's WebVTT cue times are not the picture's: each segment's
        # X-TIMESTAMP-MAP says where its cues sit on the video timeline (usually
        # MPEGTS:900000, 10 s), and Kodi ignores it on an external file. Each
        # segment is shifted by its own map (_merge_vtt); a number in the
        # "Subtitle delay" setting replaces that with a flat delay.
        delay = self._subtitle_delay(lines)
        # Each play gets its own folder: the service may still be filling the
        # last play's files, and must never write into this one's.
        root = os.path.join(kodiutils.profile_dir(), self.SUBTITLE_DIR)
        import shutil
        import time as _time
        try:
            for old in os.listdir(root):
                old_path = os.path.join(root, old)
                if os.path.isdir(old_path):
                    shutil.rmtree(old_path, ignore_errors=True)
                else:
                    os.remove(old_path)
        except Exception:
            pass
        sub_dir = os.path.join(root, "%d" % int(_time.time() * 1000))
        try:
            os.makedirs(sub_dir, exist_ok=True)
        except Exception:
            pass

        def file_name(key):
            # Kodi reads the file name right to left
            # (CUtil::GetExternalStreamDetailsFromFilename): "forced" is the
            # forced flag (picked by Kodi's "Forced only" subtitle setting),
            # the first language code it meets is the language, and anything
            # left of it becomes the track's name. So the region and SDH go
            # before the code -- "pt.BR" would read BR as Breton -- e.g.
            # 419.es.vtt (Spanish, "419"), SDH.en.vtt, en.forced.vtt.
            code, variant, sdh, forced = key
            parts = []
            if variant and len(variants.get(code, ())) > 1:
                parts.append(variant)
            if sdh:
                parts.append("SDH")
            parts.append(code)
            if forced:
                parts.append("forced")
            return ".".join(parts) + ".vtt"

        # Kodi's language (then English) first, in the menu and in the fetch.
        preferred = kodiutils.subtitle_languages()
        keys.sort(key=lambda k: (preferred.index(k[0]) if k[0] in preferred
                                 else len(preferred)))
        tracks, names = [], set()
        for key in keys:
            name = file_name(key)
            if name not in names:
                names.add(name)
                tracks.append((key, os.path.join(sub_dir, name)))

        # Only Kodi's language and English (with their forced, SDH and
        # regional versions) are fetched before playback starts: a title can
        # have 90+ tracks, a request per segment each, which held the start up
        # for over a minute. Every other track is handed to Kodi as a file
        # holding just the WEBVTT header, and the service fills it in while
        # the video plays. Kodi only reads a text subtitle when it is selected
        # (CVideoPlayerSubtitle::OpenStream), so a filled file shows in full,
        # and the service reselects a track that was picked before it was
        # filled. The "all subtitles" setting off keeps to these languages.
        now = [t for t in tracks if t[0][0] in preferred]
        import concurrent.futures
        import threading
        stop = threading.Event()
        started = _time.monotonic()
        seg_pool = concurrent.futures.ThreadPoolExecutor(max_workers=32)
        track_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)

        def build(key):
            return self._subtitle_vtt(renditions[key], headers, delay,
                                      pool=seg_pool, stop=stop, starts=starts)
        fetched = {}
        try:
            futures = {track_pool.submit(build, key): path for key, path in now}
            done, _late = concurrent.futures.wait(
                list(futures), timeout=self.SUBTITLE_BUDGET_SECS)
            for fut in done:
                if not fut.exception() and fut.result():
                    fetched[futures[fut]] = fut.result()
        finally:
            stop.set()
            for pool in (track_pool, seg_pool):
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:   # Python < 3.9
                    pool.shutdown(wait=False)
        out, fill = [], []
        for key, path in tracks:
            vtt = fetched.get(path)
            try:
                if vtt:
                    write_track(path, vtt, origin)
                else:
                    write_vtt(path, EMPTY_VTT)
            except Exception as exc:
                kodiutils.log_error("Could not write subtitle %s: %s"
                                    % (os.path.basename(path), exc))
                continue
            out.append(path)
            if not vtt:
                fill.append([renditions[key], path])
        # Where the feature starts, for the service's pre-roll jump to land in
        # its section (default.apply_preroll_skip).
        self.feature_start = origin or None
        # What the service needs to fill the rest in, and to retime them all
        # when a seek moves playback to another section: written even when
        # there is nothing to fill, so a fill left from the last play is
        # never resumed for this one.
        kodiutils.write_json(SUBTITLE_FILL, {
            "dir": sub_dir, "headers": headers, "delay": delay, "tracks": fill,
            "starts": starts, "origin": origin})
        if out:
            kodiutils.log("Subtitles: %d ready in %.1fs (%s), %d to fill in "
                          "during playback; %s" % (
                              len(out) - len(fill), _time.monotonic() - started,
                              ", ".join(os.path.basename(p)[:-4] for p in out
                                        if p in fetched) or "none",
                              len(fill),
                              "delayed %.1fs (setting)" % delay if delay is not None
                              else "timed from X-TIMESTAMP-MAP"))
        return out

    @staticmethod
    def _subtitle_delay(master_lines):
        """A flat delay in seconds from the "Subtitle delay" setting, or None
        to time every segment from its own X-TIMESTAMP-MAP."""
        override = (kodiutils.get_setting("subtitle_delay") or "").strip()
        if override:
            try:
                return float(override)
            except ValueError:
                pass
        return None

    def _subtitle_vtt(self, playlist_url, headers, delay=None, pool=None, stop=None,
                      starts=None, origin=0.0):
        """Build one .vtt from a subtitle playlist's real (non-padding) WebVTT
        segments.

        Apple does not serve one subtitle track per title. It serves one file
        per asset -- each promo it puts in front, the bumper, the "previously
        on" recap, then the feature -- and every file's cues start again from
        zero, relative to its own asset. #EXT-X-DISCONTINUITY marks where one
        asset ends and the next begins, and the #EXTINF durations give the
        running position, so a cue belongs at its own time plus the position
        of the asset it came from.

        Shifting each segment by its own running position would be wrong: the
        feature arrives as many segments that all count from the feature's own
        zero, so that adds the offset twice over and runs the cues off the end
        of the stream. The position has to be taken at the discontinuity.

        Apple pads stretches it has no cues for with empty-*.webvtt segments.
        Those are skipped, but still count towards the running position.
        delay, when given, replaces each segment's X-TIMESTAMP-MAP offset with
        a flat shift (see _merge_vtt). pool, when given, fetches the segments
        in parallel; stop, a threading.Event, abandons the track once set.
        starts, the video playlist's section starts (_section_starts), places
        each asset where the picture has it: the subtitle playlist's own
        durations run long (Tehran S1E2's episode began 0.9 s later in its
        subtitle playlist than in its video playlist). Without them, or when
        the two do not have the same number of sections, the subtitle
        playlist's own positions are used.
        """
        from urllib.parse import urljoin
        if stop is not None and stop.is_set():      # a track still queued
            return None
        try:
            resp = self.session.get(playlist_url, headers=headers, timeout=10)
            if resp.status_code != 200:
                return None
        except Exception:
            return None
        base = playlist_url.rsplit("/", 1)[0] + "/"
        jobs = []           # (url, byterange, asset position, asset index)
        byterange = None
        cum = 0.0           # running position in the playlist
        pending = 0.0       # duration of the segment about to be named
        asset_start = 0.0   # position of the asset the segment belongs to
        section = 0         # index of that asset, as _section_starts counts
        section_used = False
        for ln in resp.text.splitlines():
            s = ln.strip()
            if s.startswith("#EXT-X-DISCONTINUITY") and not s.startswith("#EXT-X-DISCONTINUITY-"):
                if section_used:
                    section += 1
                    section_used = False
                asset_start = cum
                continue
            if s.startswith("#EXTINF:"):
                try:
                    pending = float(s.split(":", 1)[1].split(",")[0])
                except (ValueError, IndexError):
                    pending = 0.0
                continue
            if s.startswith("#EXT-X-BYTERANGE:"):
                byterange = s.split(":", 1)[1]
                continue
            if not s or s.startswith("#"):
                continue
            url = s if s.startswith("http") else urljoin(base, s)
            name = url.split("?", 1)[0].rsplit("/", 1)[-1]
            section_used = True
            if "empty-" not in name:
                jobs.append((url, byterange, asset_start, section))
            cum += pending
            pending = 0.0
            byterange = None

        def fetch(job):
            if stop is not None and stop.is_set():
                return None
            return self._fetch_vtt_segment(job[0], headers, job[1])
        segs = (list(pool.map(fetch, jobs)) if pool is not None and jobs
                else [fetch(j) for j in jobs])
        if stop is not None and stop.is_set():
            return None
        sections = section + 1 if section_used else section
        video = starts if starts and len(starts) == sections else None
        parts = [(seg, (video[job[3]] if video else job[2]) - origin)
                 for seg, job in zip(segs, jobs) if seg]
        return self._merge_vtt(parts, delay) if parts else None

    @staticmethod
    def _section_starts(text):
        """Where each asset (between #EXT-X-DISCONTINUITY tags) starts in a
        media playlist, in seconds."""
        starts, cum, pending, used = [0.0], 0.0, 0.0, False
        for ln in (text or "").splitlines():
            s = ln.strip()
            if s.startswith("#EXT-X-DISCONTINUITY") and not s.startswith("#EXT-X-DISCONTINUITY-"):
                if used:
                    starts.append(cum)
                    used = False
                else:
                    starts[-1] = cum
            elif s.startswith("#EXTINF:"):
                try:
                    pending = float(s.split(":", 1)[1].split(",")[0])
                except (ValueError, IndexError):
                    pending = 0.0
            elif s and not s.startswith("#"):
                cum += pending
                pending = 0.0
                used = True
        if not used and len(starts) > 1:
            starts.pop()
        return starts

    def _video_section_starts(self, master_url, lines, headers):
        """The section starts of the master's lowest video variant, or None."""
        import re
        from urllib.parse import urljoin
        variants = []
        for i, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                bw = re.search(r"BANDWIDTH=(\d+)", ln)
                variants.append((int(bw.group(1)) if bw else 0, lines[i + 1].strip()))
        if not variants:
            return None
        try:
            resp = self.session.get(urljoin(master_url, min(variants)[1]),
                                    headers=headers, timeout=30)
            if resp.status_code != 200:
                return None
        except Exception:
            return None
        return self._section_starts(resp.text)

    def _fetch_vtt_segment(self, url, headers, byterange):
        h = dict(headers)
        if byterange:
            # "N@O" -> the N bytes at offset O, i.e. bytes=O-(O+N-1).
            try:
                length, _, offset = byterange.partition("@")
                offset = int(offset or 0)
                h["Range"] = "bytes=%d-%d" % (offset, offset + int(length) - 1)
            except ValueError:
                pass
        try:
            resp = self.session.get(url, headers=h, timeout=10)
            if resp.status_code in (200, 206):
                return resp.text
        except Exception:
            pass
        return None

    @staticmethod
    def _merge_vtt(parts, delay=None):
        """Merge (segment text, asset position) pairs into one file with a
        single header.

        Each cue is shifted by the position of the asset it came from, which
        places it in stream time, plus the segment's own offset onto the
        picture: its X-TIMESTAMP-MAP=MPEGTS:<90 kHz>,LOCAL:<cue time> says the
        cue time LOCAL plays at video timestamp MPEGTS (RFC 8216, 3.5), so a
        cue at t is shifted by MPEGTS/90000 - LOCAL: 10 s for Apple's usual
        MPEGTS:900000,LOCAL:0. That is not where the cue plays in the asset --
        Apple's video timestamps also start at 10 s in every asset (each
        section's first frame of Tehran S1E2 is at 10.000 s) -- but Kodi times
        an external subtitle by a clock that, with InputStream Adaptive and a
        play that starts at 0, runs those 10 s ahead of the position it shows
        (measured with a test file whose cues name their own time: 05:58 on
        screen at 5:48). A play that starts in a later asset is off by that
        asset's start instead, which is why the pre-roll is skipped by a jump
        after playback has begun (default.apply_preroll_skip). A segment
        without a map gets 10 s; delay, when given (the setting), replaces the
        offset for every segment. STYLE blocks and cue text pass through
        untouched. X-TIMESTAMP-MAP is dropped, as Kodi ignores it on an
        external file.
        """
        import re
        map_re = re.compile(r'X-TIMESTAMP-MAP=(.*)', re.I)
        cue_re = re.compile(
            r'(\d{2}:)?\d{2}:\d{2}\.\d{3}\s*-->\s*(\d{2}:)?\d{2}:\d{2}\.\d{3}')
        ts_re = re.compile(r'((?:\d{2}:)?\d{2}:\d{2}\.\d{3})')

        def to_sec(ts):
            bits = ts.split(":")
            if len(bits) == 3:
                h, m, s = bits
            else:
                h, (m, s) = "0", bits
            return int(h) * 3600 + int(m) * 60 + float(s)

        def fmt(sec):
            sec = max(0.0, sec)
            h = int(sec // 3600)
            m = int((sec % 3600) // 60)
            s = sec % 60
            return "%02d:%02d:%06.3f" % (h, m, s)

        def map_offset(part):
            """Seconds from a segment's cue times to Kodi's subtitle clock,
            from its X-TIMESTAMP-MAP; 10.0 without one."""
            m = map_re.search(part)
            if not m:
                return 10.0
            fields = dict(f.split(":", 1) for f in m.group(1).strip().split(",") if ":" in f)
            try:
                mpegts = int(fields.get("MPEGTS", "900000").strip()) / 90000.0
                local = to_sec(fields.get("LOCAL", "00:00:00.000").strip())
            except ValueError:
                return 10.0
            return mpegts - local

        out = ["WEBVTT", ""]
        offsets = set()
        for part, start in parts:
            offset = delay if delay is not None else map_offset(part)
            offsets.add(round(offset, 3))
            shift = start + offset
            # Block by block, so a cue that ends before 0 once shifted (one
            # before the feature, when timed from it) is dropped whole rather
            # than piled up at 0:00.
            for block in re.split(r"\n\s*\n", part.replace("\r\n", "\n")):
                lines = [ln for ln in block.split("\n")
                         if not ln.strip().startswith(("WEBVTT", "X-TIMESTAMP-MAP"))]
                if not any(ln.strip() for ln in lines):
                    continue
                keep = True
                for i, line in enumerate(lines):
                    if cue_re.search(line):
                        times = [to_sec(t) + shift for t in ts_re.findall(line)[:2]]
                        if len(times) == 2 and times[1] <= 0:
                            keep = False
                        elif shift:
                            lines[i] = ts_re.sub(
                                lambda mt: fmt(to_sec(mt.group(1)) + shift), line)
                if keep:
                    out.extend(lines)
                    out.append("")
        if delay is None:
            # Something other than [10] here is a title whose map differs from
            # Apple's usual one.
            kodiutils.log("Subtitle timing from X-TIMESTAMP-MAP: offset(s) %s s"
                          % ", ".join("%g" % o for o in sorted(offsets)))
        return "\n".join(out) + "\n"

    def _build_playback(self, assets, require_user_token=True, seek_plays=None,
                        seek_seconds=None, subtitles=True, from_feature=True):
        """Turn resolved stream assets into the dict default.py plays.

        Shared by features and trailers: both arrive as the same asset shape
        (an hlsUrl plus the fps key-server details). seek_plays, when given,
        are key moments to jump to: their wall-clock times are turned into
        seconds from the stream start and written for the service to seek.
        seek_seconds is a ready-made offset (Resume) written the same way.
        """
        override = bool(assets.get("override"))
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        if not bearer and not override:
            kodiutils.log_error("No developer token; cannot request playback")
            return None

        mut = assets.get("user_token") or self._media_user_token()
        if not mut and require_user_token:
            kodiutils.log_error(
                "No media-user-token. Sign in (it is read from tv.apple.com when "
                "signed in), or paste one into the addon's advanced settings.")
            return None

        # Headers the manifest/segment requests need (token-authenticated).
        # A pasted manifest gets none of them: whatever authorises it travels
        # in the url, and sending tv.apple.com's credentials to some other
        # host would at best be ignored and at worst refused.
        if override:
            stream_headers = {
                "User-Agent": self.session.headers.get("User-Agent", ""),
            }
        else:
            stream_headers = {
                "authorization": "Bearer " + bearer,
                "Origin": WEB_HOME,
                "User-Agent": self.session.headers.get("User-Agent", ""),
            }
            if mut:
                stream_headers["media-user-token"] = mut
        fps = assets.get("fps_params") or {}
        live = bool(fps.get("service-id") or fps.get("reference-id"))
        self._write_seek_context(assets.get("manifest"), stream_headers,
                                 seek_plays, seek_seconds)
        # A live event's captions are CEA-608 inside the video, with no file to
        # fetch; an on-demand title's are WebVTT that ISA lists but will not
        # render, so fetch those as external files Kodi can show itself.
        fetch_subs, subtitles = subtitles, []
        if (fetch_subs and not live and not override
                and kodiutils.get_setting_bool("external_subs", True)):
            # All of Apple's languages by default; a lighter option fetches only
            # Kodi's language and English.
            wanted = (None if kodiutils.get_setting_bool("all_subs", True)
                      else kodiutils.subtitle_languages())
            try:
                subtitles = self._fetch_subtitles(
                    assets["manifest"], stream_headers, wanted,
                    from_feature=from_feature and not (seek_plays or seek_seconds))
            except Exception as exc:
                kodiutils.log_error("Subtitle fetch failed: %s" % type(exc).__name__)
        wv_keys = self._collect_widevine_keys(
            assets["manifest"], stream_headers, live=live)
        # None means the manifest could not be fetched to check for keys, not
        # that there are none. Assume DRM and let the proxy discover the keys as
        # it serves the variants, rather than playing in the clear and failing
        # on a stream that is in fact encrypted.
        keys_unknown = wv_keys is None
        if keys_unknown:
            wv_keys = {}
        kodiutils.log("Collected %d Widevine key(s)%s"
                      % (len(wv_keys),
                         " (manifest fetch failed; assuming DRM)"
                         if keys_unknown else ""))
        encrypted = bool(wv_keys) or keys_unknown

        # First key collected is the video variant's; used to pre-initialise DRM
        # so a decrypter exists before the first encrypted chapter.
        pre_init = None
        for kid_hex, uri in wv_keys.items():
            pssh_b64 = self._pssh_from_data_uri(uri)
            if pssh_b64:
                import base64 as _b64
                pre_init = "%s|%s" % (
                    pssh_b64,
                    _b64.b64encode(bytes.fromhex(kid_hex)).decode("ascii"))
            break

        kodiutils.write_json("playback_context.json", {
            "bearer": bearer or "",
            "media_user_token": mut or "",
            "adam_id": assets.get("adam_id", ""),
            # A rented (not purchased) title carries a rental-id that Apple's
            # own client puts in the lean licence-key object beside adamId.
            "rental_id": assets.get("rental_id", ""),
            "svc_id": assets.get("svc_id", ""),
            "is_external": assets.get("is_external", True),
            # Apple names the exact licence-request key parameters in
            # fpsKeyServerQueryParameters, and their names differ by content:
            # a VOD title carries svcId/adamId, a live event service-id/
            # reference-id. Passing them through verbatim lets the proxy send
            # what Apple asked for rather than a fixed, VOD-shaped set.
            "fps_params": assets.get("fps_params") or {},
            # Lets the licence proxy tell a purchase from a catalogue title,
            # since the two are authorised by different sessions.
            "itunes": assets.get("itunes", False),
            "override": override,
            "wv_keys": wv_keys,
            "license_server": assets.get("license_server", ""),
            "user_agent": self.session.headers.get("User-Agent", ""),
        })
        return {
            # Served through the local proxy so the KEYID Apple omits can be
            # added; without it ISA decrypts with an all-zero key id.
            "manifest": license_proxy.manifest_url(assets["manifest"],
                                                   clear=not encrypted),
            "manifest_type": "hls",
            # Says this stream came from the override setting, so callers can
            # skip the catalogue lookups that only make sense for a real id.
            "override": override,
            "license_url": license_proxy.license_url(),
            "certificate_b64": self.get_widevine_certificate(
                assets.get("widevine_cert_url")),
            "stream_headers": stream_headers,
            # WebVTT subtitle tracks fetched to local files (on-demand only),
            # so Kodi renders them itself where ISA lists but blanks them.
            "subtitles": subtitles,
            # The feature's first section, when the subtitles are timed from
            # it: the pre-roll jump aims just past it.
            "feature_start": getattr(self, "feature_start", None) if subtitles else None,
            "pre_init_data": pre_init,
            # Trailers and some extras are served in the clear. Asking
            # InputStream Adaptive for a Widevine session on an unencrypted
            # stream leaves it waiting for a licence that can never arrive.
            "encrypted": encrypted,
            # Markers read from the master during key collection: the pre-roll
            # ident length lets the plugin start past it with a seek on open.
            "start_markers": dict(getattr(self, "_start_markers", None) or {}),
            # An iTunes purchase reports its resume point to the MediaAPI
            # playback-positions endpoint, keyed by its store (adam) id.
            "adam_id": assets.get("adam_id") if assets.get("itunes") else None,
            "report": {
                "playable_passthrough": assets.get("playable_passthrough"),
                "external_id": assets.get("external_id"),
                "brand_id": assets.get("brand_id"),
                # A live game: the watch-history report must not mark it
                # finished just because playback sat at the live edge.
                "live": live,
            },
        }

    def _prepare_playback(self, content_id, item_type, external_id=None):
        """Resolve playback assets via the UTS JSON endpoint.

        GET /api/uts/v3/{movies|episodes}/{id} with a Bearer developer token and
        the account media-user-token returns the playables, including hlsUrl (the
        manifest with its ?t= token), fpsKeyServerUrl and the asset ids. This
        avoids scraping the HTML page.
        """
        # Only the debug entry plays the pasted manifest. It used to apply to
        # everything, which meant a set override silently substituted itself
        # for whatever title was actually chosen -- picking one film and
        # playing another, with nothing on screen to say so.
        override = kodiutils.get_setting("manifest_url_override")
        if override and str(content_id) == DEBUG_CONTENT_ID:
            override = override.replace("&amp;", "&").strip()
            return {"manifest": override, "adam_id": self._q(override, "a"),
                    "svc_id": self._q(override, "svcId"), "is_external": True,
                    # Says this manifest did not come from the catalogue, so
                    # the Apple TV+ credentials below do not apply to it.
                    # is_external cannot carry that: it means something else
                    # on the licence path.
                    "override": True}

        data, mut = self._detail_json(content_id, item_type)
        if data is None:
            # A delisted owned iTunes title 404s on its /episodes|/movies detail
            # page -- the catalogue entry is gone, though the account still owns
            # it (a whole delisted season lists fine but each episode's page is
            # "Content Not Available"). The normal path bails here, before the
            # redownload fallback that actually plays a purchase. When the store
            # id is in hand (a numeric external id), ask the store/Android caller
            # for the redownload offer directly by canonical id -- the path the
            # Android TV app uses to play an owned title whose page is delisted,
            # and the same _itunes_offer a listed purchase already plays through.
            if external_id and str(external_id).isdigit():
                kind = "Episode" if str(item_type) == "Episode" else "Movie"
                kodiutils.log("Detail 404 for owned iTunes %s %s; asking the "
                              "store caller for the redownload offer directly"
                              % (kind, content_id))
                owned = self._itunes_offer({"canonicalId": content_id,
                                            "contentType": kind})
                if not owned:
                    # The UTS detail 404s on every caller for a delisted title;
                    # the MediaAPI purchases list still carries its redownload
                    # hlsUrl, which is the route the Android Library itself uses.
                    owned = self._itunes_offer_from_purchases(external_id,
                                                              item_type)
                if owned:
                    return self._prepared_from_assets(owned, mut)
            return None

        # A title can have several playables (feature you are entitled to, an
        # unentitled purchase option, trailers). Pick the entitled one with a
        # stream -- grabbing the first hlsUrl in the JSON returns the trailer.
        assets = self._select_playable_assets(data, external_id)
        if not assets or not assets.get("hlsUrl"):
            # A sporting event with no stream is usually one that has not
            # started; say so rather than reporting a generic failure.
            not_started = self.event_not_started_message(data)
            if not_started:
                kodiutils.log(not_started)
                self.last_error = not_started
                return None
            kodiutils.log_error(
                "No playable stream for %s. Likely not in your subscription/"
                "region, or no media-user-token." % content_id)
            # Tell the two causes apart by whether an account token was sent:
            # signed in with no entitled stream means subscription or a
            # regional blackout; no token means sign in first. Either beats the
            # generic "playback could not be resolved" that named both at once.
            self.last_error = kodiutils.localize(
                32099 if self._media_user_token() else 32025)
            return None

        # A live event can carry a stream before you are allowed to watch it.
        not_started = self.event_not_started_message(data)
        if not_started:
            kodiutils.log(not_started)
            self.last_error = not_started
            return None

        return self._prepared_from_assets(assets, mut)

    def _detail_json(self, content_id, item_type):
        """Fetch a title's UTS detail document; returns (data, media-user-token).

        The same document carries the feature's playables and the Trailers and
        Bonus Content shelves, so trailers need no extra request.
        """
        bearer = self._bootstrap().get("developer_token")
        mut = self._media_user_token()
        headers = {}
        if bearer:
            headers["authorization"] = "Bearer " + bearer
        if mut:
            headers["media-user-token"] = mut
            headers["Origin"] = WEB_HOME

        if str(item_type) == "SportingEvent" or str(content_id).startswith("umc.cse."):
            endpoint = "sporting-events"
        elif str(item_type) == "Episode":
            endpoint = "episodes"
        elif str(item_type) == "Show":
            endpoint = "shows"
        else:
            endpoint = "movies"
        text = self._get_text("/%s/%s" % (endpoint, content_id),
                              {"ctx_brand": APPLE_TV_PLUS_CHANNEL}, headers)
        if not text:
            return None, mut
        try:
            return json.loads(text), mut
        except ValueError:
            kodiutils.log_error("Detail response for %s was not JSON" % content_id)
            return None, mut

    def _prepared_from_assets(self, assets, mut):
        """Normalise an Apple playable's assets into what _build_playback wants."""
        hls = assets["hlsUrl"].encode("utf-8").decode("unicode_escape").replace("&amp;", "&")
        qp = assets.get("fpsKeyServerQueryParameters") or {}
        # svcId is named svcId on a VOD title and service-id on a live event;
        # kept here only for the (VOD-shaped) context fields. The proxy sends
        # the whole of fps_params, so the live names reach the key server too.
        svc_id = qp.get("svcId") or qp.get("service-id") or self._q(hls, "svcId") \
            or self._q(hls, "serviceId")
        # The app licenses Widevine against wideVineKeyServerUrl, not the
        # FairPlay fpsKeyServerUrl (MZPlayLocal). Prefer the Widevine server
        # when Apple names one, since sending a Widevine challenge to the
        # FairPlay endpoint is what a purchase gets -1020 from.
        license_server = assets.get("wideVineKeyServerUrl") \
            or assets.get("fpsKeyServerUrl")
        return {
            "manifest": hls,
            "user_token": mut,
            "license_server": license_server,
            # The Widevine certificate the app uses for a purchase, when named;
            # the proxy falls back to the default cert otherwise.
            "widevine_cert_url": assets.get("wideVineCertificateUrl"),
            "adam_id": str(assets.get("assetAdamId") or qp.get("adamId") or self._q(hls, "a")),
            "svc_id": svc_id,
            # Apple's own list of licence-request key parameters, sent verbatim.
            "fps_params": qp,
            "is_external": qp.get("isExternal", True),
            # An iTunes purchase, so the licence proxy can offer the store
            # credentials Apple's own client licenses these with.
            "itunes": bool(assets.get("isItunes")),
            # Carried through for watch-history reporting.
            "playable_passthrough": assets.get("_playablePassThrough"),
            "external_id": assets.get("_externalId"),
            "brand_id": assets.get("_brandId"),
        }

    # -- trailers and bonus content --------------------------------------

    def get_cast(self, content_id, item_type="Movie"):
        """The people credited on a title, in Apple's order.

        They sit in a uts.col.CastAndCrew.<content id> shelf on the title's
        own page, each carrying the character played where there is one and
        the job done otherwise. They are not playable, so they are returned as
        plain names rather than catalogue entries.
        """
        data, _mut = self._detail_json(content_id, item_type)
        if data is None:
            return []
        people = []
        for raw in self._extra_shelf_items(data, "uts.col.CastAndCrew"):
            if not isinstance(raw, dict) or not raw.get("title"):
                continue
            people.append({
                # The person id opens their own page (their other work); the
                # cast shelf carries it on every credit.
                "id": raw.get("id"),
                "type": raw.get("type") or "Person",
                "name": raw["title"],
                "role": raw.get("characterName") or raw.get("roleTitle") or "",
                "art": self._person_art(raw.get("images") or {}),
            })
        return people

    def get_person_shelves(self, person_id, max_pages=10):
        """A person's filmography canvas: their Movies, Shows and other work."""
        return self._canvas_shelves(
            "/canvases/persons/%s" % person_id, {}, person_id, max_pages)

    def get_person_info(self, person_id):
        """A person's own details -- name, bio, birth -- for the info screen.

        The person canvas carries a `person` object alongside the filmography
        shelves; Apple states the bio, birth date (epoch ms) and birthplace
        there, with a headshot.
        """
        data = self._get_json("/canvases/persons/%s" % person_id, {})
        person = ((data or {}).get("data") or {}).get("person") or {}
        if not isinstance(person, dict) or not person:
            return {}
        lines = []
        born = person.get("birthDate")
        place = person.get("birthplace")
        born_str = None
        if isinstance(born, (int, float)):
            try:
                born_str = time.strftime("%d %B %Y", time.gmtime(int(born) / 1000))
            except (ValueError, OverflowError):
                born_str = None
        if born_str and place:
            lines.append("Born %s in %s" % (born_str, place))
        elif born_str:
            lines.append("Born %s" % born_str)
        elif place:
            lines.append("Born in %s" % place)
        if person.get("bio"):
            lines.append(person["bio"])
        return {
            "name": person.get("title"),
            "plot": "\n\n".join(lines),
            "art": self._person_art(person.get("images") or {}),
        }

    def get_title_info(self, content_id, item_type="Movie"):
        """Everything Kodi's info screen wants about a title, in one request.

        A listing gets this from the shelf item it already has, but playback
        resolves from an id alone, so the item Kodi is given while playing had
        nothing on it and showed "Not available" for the plot. The title's own
        page carries the description, which shelf items do not, along with the
        cast, so both come back together here.
        """
        data, _mut = self._detail_json(content_id, item_type)
        if data is None:
            return {}
        content = (data.get("data") or {}).get("content") or {}
        info = {
            "plot": content.get("description") or content.get("heroDescription"),
            "genres": [g.get("name") for g in self._as_list(content.get("genres"))
                       if isinstance(g, dict) and g.get("name")],
            "mpaa": ((content.get("rating") or {}).get("displayName")
                     if isinstance(content.get("rating"), dict) else None),
            "tagline": content.get("heroDescription"),
            "studio": "Apple TV+" if content.get("isAppleOriginal") else None,
            "premiered": self._release_date(content.get("releaseDate")),
            "title": content.get("title"),
            "show_title": content.get("showTitle"),
            "art": self._item_art(content.get("images") or {}, item_type),
            "cast": [],
        }
        for raw in self._extra_shelf_items(data, "uts.col.CastAndCrew"):
            if isinstance(raw, dict) and raw.get("title"):
                info["cast"].append({
                    "name": raw["title"],
                    "role": raw.get("characterName") or raw.get("roleTitle") or "",
                    "art": self._person_art(raw.get("images") or {}),
                })
        try:
            info["year"] = int(str(info["premiered"] or "")[:4])
        except (TypeError, ValueError):
            info["year"] = None
        return info

    def get_extras(self, content_id, item_type="Movie", kind="trailers"):
        """List a title's trailers or bonus features, in Apple's shelf order.

        Apple puts them in canvas shelves whose ids are
        uts.col.Trailers.<content id> and uts.col.BonusContent.<content id>,
        each item already carrying the playable assets, so this is the only
        request an extra needs.
        """
        self.last_error = None
        data, _mut = self._detail_json(content_id, item_type)
        if data is None:
            return []
        prefix = TRAILER_SHELF_PREFIX if kind == "trailers" else BONUS_SHELF_PREFIX
        extras = []
        for item in self._extra_shelf_items(data, prefix):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if not self._playable_assets(item):
                continue
            title = item.get("title") or ""
            duration = item.get("duration")
            label = title
            if duration:
                try:
                    label = "%s (%d:%02d)" % (title, int(duration) // 60, int(duration) % 60)
                except (TypeError, ValueError):
                    pass
            extras.append({
                "id": item["id"],
                "title": title,
                "label": label,
                "duration": duration,
                "art": self._item_art(item.get("images") or {}),
            })
        return extras

    def get_extra_playback(self, content_id, item_type, extra_id):
        """Resolve one trailer or bonus feature to a playable dict."""
        self.last_error = None
        data, mut = self._detail_json(content_id, item_type)
        if data is None:
            return None
        for prefix in (TRAILER_SHELF_PREFIX, BONUS_SHELF_PREFIX):
            for item in self._extra_shelf_items(data, prefix):
                if not isinstance(item, dict) or item.get("id") != extra_id:
                    continue
                assets = self._playable_assets(item)
                if not assets:
                    continue
                # Extras are promotional and play without a subscription, so a
                # missing media-user-token must not block them.
                return self._build_playback(self._prepared_from_assets(assets, mut),
                                            require_user_token=False)
        kodiutils.log_error("Extra %s has no playable stream" % extra_id)
        return None

    def _extra_shelf_items(self, data, prefix):
        """Items of the canvas shelf whose id starts with prefix."""
        root = data.get("data") if isinstance(data, dict) and "data" in data else data
        canvas = root.get("canvas") if isinstance(root, dict) else None
        shelves = canvas.get("shelves") if isinstance(canvas, dict) else None
        for shelf in self._as_list(shelves):
            if isinstance(shelf, dict) and str(shelf.get("id") or "").startswith(prefix):
                return self._as_list(shelf.get("items"))
        return []

    def _playable_assets(self, item):
        """The first of an item's playables that actually carries a stream."""
        playables = item.get("playables")
        candidates = list(playables.values()) if isinstance(playables, dict) else (playables or [])
        for playable in candidates:
            if not isinstance(playable, dict):
                continue
            assets = playable.get("assets")
            if isinstance(assets, dict) and assets.get("hlsUrl"):
                return self._enrich_assets(playable)
        return None

    @staticmethod
    def event_times(data):
        """Kick-off and tune-in times (epoch seconds) of a sporting event.

        Read from the event's own node only. A detail document carries other
        games too -- a related-games canvas of upcoming fixtures -- and a
        document-wide search hits one of those first: every game, finished or
        not, then reported the same upcoming kick-off and looked "not started".
        The event's own time is on its content node (detail) or on the item
        itself (a shelf tile); the whole-document search stays as a last resort
        for a shape that has neither.
        """
        root = data.get("data") if isinstance(data, dict) and "data" in data \
            else data
        event = None
        for node in (root.get("content") if isinstance(root, dict) else None,
                     root):
            if isinstance(node, dict) and isinstance(node.get("eventTime"), dict):
                event = node["eventTime"]
                break
        if event is None:
            event = AppleTVApi._find_event_time(data)
        if not isinstance(event, dict):
            return None, None
        kick_off = event.get("gameKickOffStartTime")
        tune_in = (event.get("tuneInTime") or {}).get("startTime")
        to_secs = lambda ms: int(ms) // 1000 if isinstance(ms, (int, float)) else None
        return to_secs(kick_off), to_secs(tune_in)

    @staticmethod
    def _find_event_time(data):
        if isinstance(data, dict):
            if "gameKickOffStartTime" in data:
                return data
            for value in data.values():
                found = AppleTVApi._find_event_time(value)
                if found is not None:
                    return found
        elif isinstance(data, list):
            for value in data:
                found = AppleTVApi._find_event_time(value)
                if found is not None:
                    return found
        return None

    @classmethod
    def event_not_started_message(cls, data):
        """Message for an event that cannot be watched yet, else None."""
        import time
        kick_off, tune_in = cls.event_times(data)
        starts = tune_in or kick_off
        if not starts or time.time() >= starts:
            return None
        return kodiutils.localize(32050) % cls.format_event_time(kick_off or starts)

    @staticmethod
    def format_event_time(epoch_secs):
        """Local date and time of an event, e.g. 'Thu 31 Jul at 19:30'."""
        import time
        if not epoch_secs:
            return ""
        return time.strftime("%a %d %b at %H:%M", time.localtime(epoch_secs))

    def _select_playable_assets(self, data, external_id=None):
        """Return the assets of the entitled, streamable playable.

        external_id picks one specific feed when a title publishes several
        (a full replay and a recap, or one per commentary language).
        """
        playables = self._deep_find(data, "playables")
        if isinstance(playables, dict):
            candidates = list(playables.values())
        elif isinstance(playables, list):
            candidates = playables
        else:
            candidates = []

        def has_stream(p):
            return isinstance(p, dict) and isinstance(p.get("assets"), dict) \
                and p["assets"].get("hlsUrl")

        if external_id:
            available = [p.get("externalId") for p in candidates if has_stream(p)]
            kodiutils.log("Feed wanted: %s; available: %s" % (external_id, available))
            for p in candidates:
                if has_stream(p) and p.get("externalId") == external_id:
                    return self._enrich_assets(p)
            kodiutils.log_error("Feed %s not found; falling back (this is why a "
                                "chosen feed can play as another)" % external_id)

        entitled = [p for p in candidates if has_stream(p) and p.get("isEntitledToPlay")]
        # Prefer the Apple TV+ channel when more than one is entitled.
        for p in entitled:
            if p.get("channelId") == APPLE_TV_PLUS_CHANNEL:
                return self._enrich_assets(p)
        if entitled:
            return self._enrich_assets(entitled[0])
        # Fallback: any playable that carries a stream.
        for p in candidates:
            if has_stream(p):
                return self._enrich_assets(p)
        # An owned iTunes title looks entitled but has no assets at all. Ask the
        # store app's endpoint for a redownload offer rather than reporting the
        # generic failure, since nothing about the account or network is wrong.
        for p in candidates:
            if isinstance(p, dict) and not p.get("assets") and (
                    p.get("isItunes") or p.get("channelId") == ITUNES_CHANNEL):
                kodiutils.log("iTunes playable %s carries no assets; asking the "
                              "store app's endpoint for a redownload offer"
                              % p.get("id"))
                owned = self._itunes_offer(p)
                if owned:
                    return owned
                self.last_error = (
                    "This is an iTunes purchase, and Apple offered no "
                    "redownload for it on this account.")
                break
        return None

    @staticmethod
    def _enrich_assets(playable):
        """Assets plus the fields watch-history reporting needs.

        playablePassThrough and externalId sit on the playable rather than in
        its assets, and both are required to mint a now-playing token.
        """
        assets = dict(playable.get("assets") or {})
        assets["_playablePassThrough"] = playable.get("playablePassThrough")
        assets["_externalId"] = playable.get("externalId")
        assets["_brandId"] = playable.get("channelId")
        return assets


    def _vz_json(self, path, extra=None, quiet=False):
        """Ask the UTS API as the Android TV app (caller=vz).

        The account-wide Continue Watching shelf is served to this caller and
        not to the web or Windows-store ones. Apple merges iTunes into that
        shelf on the strength of the caller, not a store session, so it is asked
        with the ordinary Apple TV+ tokens (bearer + media-user-token) -- the
        same pair that licenses purchases -- and the shelf populates with no
        store paste (verified: shelf=yes with a bearer-only request).
        """
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            kodiutils.log("Android caller: no Apple TV+ tokens; cannot ask")
            return None
        params = {
            "caller": UTS_ANDROID_CALLER,
            "vz": "true",
            "pfm": UTS_ANDROID_PFM,
            "mfr": "AndroidTV",
            "v": UTS_ANDROID_VERSION,
            "sf": self._storefront(),
            "locale": self._locale(),
        }
        if extra:
            params.update(extra)
        headers = {
            "User-Agent": UTS_ANDROID_UA,
            "Content-Type": "application/json",
            "Authorization": "Bearer " + bearer,
            "media-user-token": mut,
        }
        try:
            resp = self.session.get(UTS_STORE_BASE + path, params=params,
                                    headers=headers, timeout=20)
        except Exception as exc:
            kodiutils.log_error("Android UTS request %s failed: %s" % (path, type(exc).__name__))
            return None
        # Apple states whether it accepted the session in a response header;
        # a false here with an empty shelf means the cookie, not the request.
        kodiutils.log("Android caller: auth-token-valid=%s, utsk-expired=%s"
                      % (resp.headers.get("X-Apple-Auth-Token-Valid", "?"),
                         resp.headers.get("X-Apple-utsk-expired", "?")))
        if resp.status_code != 200:
            if not quiet:
                kodiutils.log_error("Android UTS %s -> %s %s"
                                    % (path, resp.status_code, resp.text[:200]))
            return None
        try:
            return resp.json()
        except ValueError:
            kodiutils.log_error("Android UTS response for %s was not JSON" % path)
            return None

    def get_continue_watching(self, max_pages=10, positions_only=False):
        """The account-wide Continue Watching row, across every service.

        positions_only skips the poster enrichment (extra requests), for the
        callers that only want each item's id and resume point.

        The per-channel Up Next the home page shows is scoped to Apple TV+, so
        it never lists an iTunes purchase. This asks Apple's account-wide shelf
        instead, the one the TV apps show, which mixes Apple TV+ episodes with
        iTunes films the account is part-way through.

        The Android (vz) caller is the one Apple merges iTunes into -- and the
        merge is gated on the caller, not on a store session: the vz caller with
        the ordinary Apple TV+ tokens (bearer + media-user-token) returns the
        full cross-service row with no mz_at_ssl paste (confirmed: shelf=yes,
        raw=12 on a bearer-only request). The web and store callers get only an
        empty iTunes shell, so they follow as fallbacks. The first caller that
        returns rows is listed; an iTunes film resumes through the same purchase
        path as the library.
        """
        attempts = [
            (self._vz_json, "vz", CONTINUE_WATCHING_SLUG, {}),
            (self._get_json, "web", CONTINUE_WATCHING_SHELF,
             {"ctx_brand": APPLE_TV_PLUS_CHANNEL}),
            (self._store_json, "store", CONTINUE_WATCHING_SHELF,
             {"ctx_brand": APPLE_TV_PLUS_CHANNEL}),
        ]
        items = []
        for getter, label, path, ctx in attempts:
            found = self._page_continue_watching(getter, label, path, ctx,
                                                  max_pages)
            if found:
                kodiutils.log("Continue Watching: %d item(s) via %s %s"
                              % (len(found), label, path))
                items = found
                break
        # The vz shelf already includes iTunes films in progress, so the
        # library-derived fallback only runs when no caller returned a shelf at
        # all (e.g. an account/region where the vz merge stays empty). It reads
        # the resume point inline off the owned-films list, needing only the
        # Apple TV+ sign-in, so Continue Watching still shows purchases in that
        # case without any store session pasted.
        if not items:
            items = self._itunes_continue_watching(max_pages)
        if not items:
            kodiutils.log("Continue Watching: 0 item(s)")
        if not positions_only:
            self._enrich_cw_posters(items)
        return items

    def continue_watching_positions(self):
        """{content_id: {"position", "total"}} for everything in the account's
        Continue Watching row, so any listing can stamp a Kodi resume point onto
        a matching item -- the accurate positionInMilliseconds, not the master
        playlist's imprecise watched.time, and reached via search or a show page
        rather than only from the Continue Watching shelf.

        Cached briefly: a listing of many items must not refetch per item, and
        the shelf moves slowly. Gated on the apple_auto_resume setting.
        """
        if not kodiutils.get_setting_bool("apple_auto_resume", True):
            return {}
        now = time.time()
        cached = getattr(self, "_cw_pos_cache", None)
        if cached and now - cached[0] < 60:
            return cached[1]
        positions = {}
        try:
            for item in self.get_continue_watching(positions_only=True):
                cid = item.get("id")
                resume = item.get("resume") or {}
                if cid and resume.get("position") and resume.get("total"):
                    positions[cid] = {"position": resume["position"],
                                      "total": resume["total"]}
        except Exception as exc:
            kodiutils.log("Continue Watching positions unavailable: %s" % type(exc).__name__)
        self._cw_pos_cache = (now, positions)
        return positions

    def _stamp_resume(self, items):
        """Give each item that has no resume of its own the Continue Watching
        position for its id, so Kodi can resume it natively (no service seek).
        A no-op when nothing matches or auto-resume is off.
        """
        try:
            positions = self.continue_watching_positions()
            if not positions:
                return items
            for item in items or []:
                if isinstance(item, dict) and not item.get("resume"):
                    hit = positions.get(item.get("id"))
                    if hit:
                        item["resume"] = dict(hit)
        except Exception as exc:
            kodiutils.log("Resume stamp skipped: %s" % type(exc).__name__)
        return items

    def _enrich_cw_posters(self, items):
        """Give each film in the account-wide Continue Watching row a real
        poster. That shelf (the Android vz one) carries only 16:9 art for a
        film, unlike everywhere else in the addon where the MediaAPI hands a
        portrait poster -- which is why this one row looked wrong. Each item
        already names its canonical umc id, so fetch the film's own title page
        and take content.images.posterArt (a 2000x3000 portrait), the same
        poster the rest of the app shows. Only the poster slot is set, so the
        16:9 art stays as thumb/fanart; episodes keep their still. Best-effort
        and capped so opening the row stays responsive."""
        budget = 15
        for it in items:
            if budget <= 0:
                break
            if str(it.get("type")) != "Movie":
                continue
            cid = str(it.get("id") or "")
            if not cid.startswith("umc."):
                continue
            budget -= 1
            try:
                data = self._get_json(
                    "/movies/%s" % cid, {"ctx_brand": APPLE_TV_PLUS_CHANNEL})
            except Exception as exc:
                kodiutils.log_error("CW poster fetch %s failed: %s" % (cid, type(exc).__name__))
                continue
            images = (((data or {}).get("data") or {}).get("content")
                      or {}).get("images") or {}
            entry = images.get("posterArt") or images.get("coverArt")
            if not (isinstance(entry, dict) and entry.get("url")):
                continue
            w, h = entry.get("width"), entry.get("height")
            try:
                if not (w and h and float(h) > float(w)):
                    continue  # portrait posters only
            except (TypeError, ValueError):
                continue
            art = dict(it.get("art") or {})
            art["poster"] = self._sized_url(entry, height=POSTER_HEIGHT)
            it["art"] = art
        return items

    def _itunes_continue_watching(self, max_pages=10):
        """Owned iTunes films in progress, from the MediaAPI playback-position.

        A title is in progress when its inline resume point is past the very
        start and short of essentially finished. This is the same owned-films
        call the app's LibraryPage makes (there is no separate iTunes
        continue-watching endpoint -- the app builds it from /v1/me/purchases
        too), sorted mostRecent as its "recent" view does, so it needs only the
        Apple TV+ sign-in -- no store session -- and each entry plays and
        resumes through the ordinary purchase path. Results are ordered by
        recordedAtTimestamp (most-recently-watched first), the field the app
        keys recency off. TV episodes are not included: /v1/me/purchases/
        tv-episodes is a per-show loader, so their resume points do not come
        back on a single flat call the way films' do.
        """
        try:
            owned = self.media_purchases("movie", max_pages=max_pages,
                                         sort="mostRecent")
        except Exception as exc:
            kodiutils.log_error("iTunes Continue Watching lookup failed: %s" % type(exc).__name__)
            return []
        in_progress = []
        for entry in owned:
            resume = entry.get("resume") or {}
            pos = resume.get("position") or 0
            total = resume.get("total") or 0
            kodiutils.log("iTunes CW candidate: %r pos=%.0fs total=%.0fs "
                          "recorded_at=%s" % (entry.get("title"), pos, total,
                                              entry.get("recorded_at")))
            if pos > 30 and total and pos < total * 0.95:
                in_progress.append(entry)
        # Order by when the position was last saved, newest first. mostRecent
        # already sorts the fetch, but sorting here as well keeps the order right
        # even if the server sort covers owned-date rather than watched-date.
        in_progress.sort(key=lambda e: e.get("recorded_at") or "", reverse=True)
        kodiutils.log("iTunes Continue Watching: %d in-progress of %d owned "
                      "film(s)" % (len(in_progress), len(owned)))
        return in_progress

    def get_featured(self):
        """Apple's featured hero shelf -- the "Apple Original Shows and Movies"
        row the TV app shows across the top.

        A capture returns it under the top-shelf slug for the Android caller,
        with editorial Apple Originals and X-Apple-Auth-Token-Valid: false --
        so it is public and needs no session. The Android caller is tried first
        (the one the capture used) and the web caller next, which does not need
        the store session, so the row shows for a signed-in-to-TV+ account with
        no iTunes session at all.
        """
        for getter, label in ((self._vz_json, "vz"), (self._get_json, "web")):
            data = getter("/shelves/%s" % FEATURED_SLUG,
                          {"ctx_brand": APPLE_TV_PLUS_CHANNEL})
            shelf = ((data or {}).get("data") or {}).get("shelf")
            if isinstance(shelf, dict):
                items = self._extract_items(shelf.get("items"))
                if items:
                    kodiutils.log("Featured: %d item(s) via %s" % (len(items), label))
                    return items
        kodiutils.log("Featured: 0 item(s)")
        return []

    def _page_continue_watching(self, getter, label, path, ctx, max_pages):
        """Page one (caller, path, ctx) shape, logging its raw outcome.

        Distinguishes no shelf at all (that shape is not served) from a shelf
        with no items (served, but empty as asked), so each attempt is
        diagnosable rather than a silent zero.
        """
        items = []
        seen = set()
        token = None
        saw_shelf = False
        raw_total = 0
        for _ in range(max_pages):
            params = dict(ctx)
            if token:
                params["nextToken"] = token
            data = getter("/shelves/%s" % path, params)
            shelf = ((data or {}).get("data") or {}).get("shelf")
            if not isinstance(shelf, dict):
                break
            saw_shelf = True
            raw = self._as_list(shelf.get("items"))
            raw_total += len(raw)
            for item in self._extract_items(raw):
                if item.get("id") not in seen:
                    seen.add(item.get("id"))
                    items.append(item)
            token = shelf.get("nextToken") or None
            if not token or not raw:
                break
        kodiutils.log("Continue Watching try (%s %s): shelf=%s, raw=%d, listed=%d"
                      % (label, path, "yes" if saw_shelf else "no",
                         raw_total, len(items)))
        return items

    def _itunes_offer(self, playable):
        """The owned stream for an iTunes title, if Apple will name one.

        A purchase's stream is not in assets -- that field is empty for every
        iTunes playable, on every caller. It is in itunesMediaApiData, split
        two ways: offers are what the title costs to buy or rent, and
        personalizedOffers is the copy this account already owns, priced at
        zero and marked redownload. Only the store app's caller is sent the
        second list, which is exactly why the website cannot play a purchase
        and an Apple TV app on another device can.

        Whether the personalised list needs the store session as well as the
        store caller is not answerable from a capture -- Apple's client
        changed both at once -- so this asks with what the addon holds and
        adds a pasted store session when there is one.
        """
        content_id = playable.get("canonicalId") or playable.get("contentId")
        if not content_id:
            return None
        kind = "episodes" if playable.get("contentType") == "Episode" else "movies"
        # Fetch the redownload offer as the client that actually plays a purchase
        # over Widevine -- the Android TV app (caller=vz, pfm=vz) -- so the hlsUrl
        # is that path's stream. Fetching it as the Windows desktop client
        # (caller=wlk, pfm=windows) but then licensing with the Android identity
        # is a platform mismatch: the Windows client licenses via FairPlay with a
        # device keybag, so a Windows-minted hlsUrl can pin the licence onto that
        # keybag path. Prefer the Android caller when a session is pasted; fall
        # back to the Windows store caller (it is the only one that answers with
        # no session, and still names the offer for the ownership test).
        path = "/%s/%s" % (kind, content_id)
        data = self._vz_json(path, quiet=True)
        source = "android(vz)"
        if not data:
            data = self._store_detail(kind, content_id)
            source = "windows(wlk)"
        if not data:
            return None
        kodiutils.log("iTunes offer fetched via %s caller" % source)
        playables = self._deep_find(data, "playables")
        if isinstance(playables, dict):
            candidates = list(playables.values())
        elif isinstance(playables, list):
            candidates = playables
        else:
            candidates = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            media = candidate.get("itunesMediaApiData") or {}
            offers = media.get("personalizedOffers") or []
            if not offers:
                continue
            # Apple lists the qualities it will serve; take the best.
            best = None
            for offer in offers:
                if not offer.get("hlsUrl"):
                    continue
                if best is None or offer.get("variant") == "HD":
                    best = offer
            if not best:
                continue
            kodiutils.log("iTunes redownload offer found: %s %s"
                          % (best.get("kind"), best.get("variant")))
            # The svcId the licence request must carry is the purchase's own
            # service, and the playable states it outright: serviceId is
            # tvs.vds.9023 on an iTunes-catalogue purchase (seen in a capture of
            # this title in the Continue Watching shelf, "iTunes US Catalog").
            # A purchase has no assets of its own, so its own
            # fpsKeyServerQueryParameters do not exist; the ones _fps_params
            # finds by walking the document belong to other playables -- a
            # trailer, the background loop -- which are Apple TV+ studio assets
            # on a different service (tvs.vds.4105 in the same capture). Taking
            # svcId from there would licence the purchase against the wrong
            # service, so the playable's serviceId is preferred and the walked
            # params are only a last resort.
            svc_id = best.get("svcId") or candidate.get("serviceId")
            adam_id = str(media.get("id")
                          or self._q(best["hlsUrl"], "a") or "")
            if svc_id:
                qp = {"svcId": svc_id, "adamId": adam_id, "isExternal": True}
                kodiutils.log("iTunes key-server parameters (from serviceId): %s"
                              % qp)
            else:
                qp = self._fps_params(data)
                if qp:
                    kodiutils.log("iTunes key-server parameters (from document "
                                  "walk): %s" % qp)
            # The app's getLicenseConfig sends a Widevine challenge to a
            # DIFFERENT server than FairPlay: for Widevine it uses
            # assets.wideVineKeyServerUrl and wideVineCertificateUrl, not the
            # fpsKeyServerUrl (MZPlayLocal) the FairPlay path uses. Licensing a
            # purchase against MZPlayLocal is what returns -1020. So capture the
            # Widevine key server and cert wherever Apple puts them (the offer,
            # the candidate, or anywhere in the document) and prefer them.
            def find(*keys):
                for src in (best, candidate):
                    for k in keys:
                        if isinstance(src, dict) and src.get(k):
                            return src[k]
                for k in keys:
                    v = self._deep_find(data, k)
                    if v:
                        return v
                return None
            wv_key_server = find("wideVineKeyServerUrl")
            wv_cert = find("wideVineCertificateUrl")
            fps_key_server = find("fpsKeyServerUrl")
            kodiutils.log("iTunes offer DRM: offer keys=%s; wideVineKeyServerUrl=%s "
                          "fpsKeyServerUrl=%s wideVineCertificateUrl=%s"
                          % (sorted(best.keys()),
                             wv_key_server or "none", fps_key_server or "none",
                             wv_cert or "none"))
            return {"hlsUrl": best["hlsUrl"],
                    "adamId": adam_id,
                    "fpsKeyServerQueryParameters": qp or {},
                    "wideVineKeyServerUrl": wv_key_server,
                    "wideVineCertificateUrl": wv_cert,
                    "fpsKeyServerUrl": fps_key_server,
                    "isItunes": True}
        kodiutils.log("No personalizedOffers came back; the store caller alone "
                      "may not be enough without a store session")
        return None

    def _itunes_offer_from_purchases(self, adam_id, item_type):
        """The redownload stream straight from the MediaAPI purchases list.

        The Android Library plays an owned title from the personalizedOffers
        hlsUrl carried on its own /v1/me/purchases row -- never the UTS
        /movies|/episodes detail page -- which is why it plays a delisted
        purchase whose catalogue page 404s on every caller. This walks the same
        owned list (films flat; an episode's show found via the reverse-lookup's
        showId, since episodes have no flat route) and returns the matching
        row's captured offer. Ownership already lists the title, so this only
        ever fetches for a purchase the account holds.
        """
        adam_id = str(adam_id)
        # The title may be your own or a family member's -- a shared purchase is
        # owned by them, so your own list is empty for it (filter[owner]). The
        # play url does not carry which member, so try your own library first,
        # then each sharing member until the row turns up.
        owners = [None] + [m["id"] for m in self.media_family_members()]
        if str(item_type) == "Episode":
            info = (self._reverse_lookup([adam_id]) or {}).get(adam_id) or {}
            show_id = info.get("show_id")
            if not show_id:
                kodiutils.log("Delisted play: no show_id for %s" % adam_id)
                return None
            for owner in owners:
                hit = self._match_purchase_offer(
                    self.media_purchases("episodes", show_id=show_id,
                                         family_member=owner, enrich=False),
                    adam_id)
                if hit:
                    return hit
        else:
            for owner in owners:
                hit = self._match_purchase_offer(
                    self.media_purchases("movie", family_member=owner,
                                         enrich=False), adam_id)
                if hit:
                    return hit
        kodiutils.log("Delisted play: no MediaAPI personalizedOffers hlsUrl for "
                      "%s" % adam_id)
        return None

    def _match_purchase_offer(self, entries, adam_id):
        """The captured redownload offer of the entry whose store id matches."""
        for e in entries:
            if str(e.get("adam_id")) == adam_id and e.get("itunes_hls"):
                kodiutils.log("Delisted play: redownload hlsUrl via MediaAPI "
                              "purchases row")
                qp = {"svcId": ITUNES_CATALOG_SVC_ID, "adamId": adam_id,
                      "isExternal": True}
                if e.get("rental_id"):
                    qp["rental-id"] = e["rental_id"]
                return {"hlsUrl": e["itunes_hls"], "adamId": adam_id,
                        "fpsKeyServerQueryParameters": qp,
                        "wideVineKeyServerUrl": None,
                        "wideVineCertificateUrl": None,
                        "fpsKeyServerUrl": None, "isItunes": True}
        return None

    def media_purchases(self, kind="movie", family_member=None, show_id=None,
                        max_pages=20, sort=None, enrich=True, genre=None):
        """Owned titles from MediaAPI /v1/me/purchases -- the Apple TV app's
        Library page call, read off its LibraryPage.js.

        This is the route the website has no tab for and the addon previously
        reached only through the Windows store locker (which wants a store-page
        session). It authenticates with the web bearer + media-user-token this
        addon already holds, so the library lists from the ordinary Apple TV+
        sign-in -- no store or Android session. Each item carries its own
        personalizedOffers, so an entry can be played through the same
        redownload path as before.
        """
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            kodiutils.log("MediaAPI purchases: no bearer/media-user-token; "
                          "sign in to Apple TV+ first")
            return []
        # The app's LibraryPage uses the base /v1/me/purchases path for movies
        # and shows (differing only by the types value, from app.js:
        # Movie="movies", TVShows="tv-shows") and /v1/me/purchases/tv-episodes,
        # filtered by filter[tvShowId], to list *only the owned episodes* of one
        # show. That last is how an owned show opens to what you own rather than
        # the whole catalogue.
        path = ("/v1/me/purchases/tv-episodes" if kind == "episodes"
                else "/v1/me/purchases")
        headers = self._purchase_headers(bearer, mut)
        # Params exactly as the app's LibraryPage builds them (types values from
        # app.js: movies / tv-shows). Owned, paged in 100s; sharedPurchases
        # pulls a family member's copies when one is asked.
        if kind == "episodes":
            # Only the owned episodes of this one show. playback-position rides
            # inline so each episode keeps its resume point.
            base = {"filter[tvShowId]": show_id,
                    "include[tv-episodes]": "playback-position"}
        elif kind == "rental":
            # The app's "rental" library view: active rentals, films only,
            # newest first (LibraryPage.js filter:"rentals").
            base = {"filter": "rentals", "sort": sort or "mostRecent",
                    "types": "movies", "include[movies]": "playback-position"}
        elif kind == "movie":
            # include[movies]=playback-position brings the resume point back
            # inline as a relationship, so no separate positions call is needed.
            # sort defaults to name (the library's A-Z view); a caller can ask
            # for "mostRecent" -- the app's recency sort (LibraryPage.js "recent"
            # view) -- to order by how lately each title was played.
            base = {"filter": "owned", "sort": sort or "name", "types": "movies",
                    "include[movies]": "playback-position"}
            # The app filters the library by genre with filter[genres]=<id>.
            if genre:
                base["filter[genres]"] = genre
        else:
            base = {"filter": "owned", "sort": sort or "artistName",
                    "types": "tv-shows", "include[tv-shows]": "episodes",
                    "limit[episodes]": 1}
            if genre:
                base["filter[genres]"] = genre
        if family_member:
            base["with"] = "sharedPurchases"
            base["filter[owner]"] = family_member
        items = []
        seen = set()
        offset = 0
        for _ in range(max_pages):
            params = dict(base, limit=100, offset=offset)
            data = self._media_get(MEDIA_API_HOST, path, params, headers)
            rows = self._as_list((data or {}).get("data"))
            # include[...]=playback-position returns the position resources in a
            # top-level `included` array (JSON:API), with the row's relationship
            # holding only a {type,id} linkage. Index them so _purchase_entry can
            # resolve the resume point whichever way Apple returns it.
            included = {}
            for res in self._as_list((data or {}).get("included")):
                if isinstance(res, dict) and res.get("id"):
                    included[(res.get("type"), res.get("id"))] = res
            for row in rows:
                entry = self._purchase_entry(row, kind, included)
                if entry and entry["id"] not in seen:
                    seen.add(entry["id"])
                    items.append(entry)
            nxt = (data or {}).get("next")
            if not rows or not nxt:
                break
            offset += len(rows)
        if family_member:
            for e in items:
                e["member_id"] = family_member
        # A one-page existence probe (folder visibility) does not need the
        # adamId -> canonical reverse-lookup the full listing does.
        if items and enrich:
            self._enrich_purchases(items)
            # A show's purchase row carries neither a synopsis nor (often) a
            # poster; its own title page does, and survives even when its
            # episodes are delisted, so fill those in from it.
            if kind == "tv":
                self._enrich_show_details(items)
        kodiutils.log("MediaAPI purchases (%s): %d owned title(s)"
                      % (kind, len(items)))
        return items

    def _enrich_show_details(self, items):
        """Give an owned show its poster, plot, genres and cast from its own
        title page -- the /shows/{id} document, which the purchases row lacks.
        The reverse-lookup has already put the canonical id on each entry.
        Best-effort and capped, so opening the TV library stays responsive.
        """
        budget = 20
        for e in items:
            if budget <= 0:
                break
            if str(e.get("type")) != "Show":
                continue
            cid = str(e.get("id") or "")
            if not cid.startswith("umc."):
                continue
            budget -= 1
            try:
                info = self.get_title_info(cid, "Show")
            except Exception as exc:
                kodiutils.log_error("Show info %s failed: %s" % (cid, type(exc).__name__))
                continue
            if not info:
                continue
            for key in ("plot", "genres", "mpaa", "premiered", "tagline",
                        "studio", "year", "cast"):
                if info.get(key) and not e.get(key):
                    e[key] = info[key]
            art = info.get("art")
            if isinstance(art, dict) and art:
                merged = dict(e.get("art") or {})
                merged.update({k: v for k, v in art.items() if v})
                e["art"] = merged

    def _enrich_purchases(self, items):
        """Route each owned title by its canonical id, as the app does.

        The app resolves each purchase's adam id to a canonical umc id (the
        reverse-lookup) and opens it as an ordinary /movie/{id} -- which is what
        gives it trailers, extras, cast and the normal play path. Keep the adam
        id as the external id so the redownload offer still resolves. Resume is
        already on each entry (the playback-position relationship came inline).
        The lookup caps at 50 ids per request, so it is chunked.
        """
        adam_ids = [e["adam_id"] for e in items]
        lookup = {}
        for i in range(0, len(adam_ids), 50):
            lookup.update(self._reverse_lookup(adam_ids[i:i + 50]))
        for e in items:
            hit = lookup.get(e["adam_id"])
            if hit and hit.get("canonical_id"):
                e["external_id"] = e["adam_id"]
                e["id"] = str(hit["canonical_id"])

    def media_family_members(self):
        """Family members who share purchases, from the app's MediaAPI call
        (GET /v1/me/purchases/shared/members). Same web bearer + media-user-
        token as the library, so it needs no store session -- unlike the old
        family roster, which read the store bag and 403'd. Each member's own
        titles are then listed with media_purchases(family_member=<id>)."""
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            return []
        headers = {
            "Authorization": "Bearer " + bearer,
            "media-user-token": mut,
            "Origin": WEB_HOME,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self.session.headers.get("User-Agent", ""),
            "X-Apple-Store-Front": "%s-1,42" % self._storefront(),
        }
        data = self._media_get(MEDIA_API_HOST, "/v1/me/purchases/shared/members",
                               {}, headers)
        # Debug: the response shape here was read off the app's schema, not a
        # capture, so when it resolves nothing, dump what actually came back so
        # the real shape is fixed rather than guessed.
        if data is None:
            kodiutils.log("MediaAPI family: no response (request failed)")
            return []
        if isinstance(data, dict):
            kodiutils.log("MediaAPI family: response top-level keys=%s"
                          % list(data.keys()))
        else:
            kodiutils.log("MediaAPI family: response is a %s"
                          % type(data).__name__)
        # Try several places members might live: data[], data.members[],
        # data.data[], or a bare list.
        container = data
        if isinstance(data, dict):
            container = (data.get("data") or data.get("members")
                         or data.get("results") or data.get("familyMembers")
                         or data.get("sharedMembers"))
            if isinstance(container, dict):
                container = (container.get("members") or container.get("data")
                             or list(container.values()))
        rows = self._as_list(container)
        kodiutils.log("MediaAPI family: %d raw row(s)" % len(rows))
        if rows:
            # Log the shape (which keys the row carries), never the values:
            # these rows hold the Apple ID email and dsid of each family member,
            # which must not land in a log users routinely paste for support.
            first = rows[0] if isinstance(rows[0], dict) else {}
            attrs = first.get("attributes") if isinstance(
                first.get("attributes"), dict) else first
            kodiutils.log("MediaAPI family: first row keys=%s"
                          % sorted(attrs.keys()))
        else:
            kodiutils.log("MediaAPI family: no rows; top-level keys=%s"
                          % (sorted(data.keys())
                             if isinstance(data, dict) else type(data).__name__))
        # The account's own entry appears in this list (you share with the
        # family too); drop it, since your own purchases are the Films/TV Shows
        # sections already. The API marks no self member, so identify yourself
        # by the Apple ID email captured at sign-in, which matches your entry's
        # accountName. (The MediaAPI has no account endpoint -- /v1/me/account
        # 404s in the amp-videos realm -- so there is no dsid to match on here.)
        own_email = (kodiutils.get_setting("account_email") or "").strip().lower()
        out = []
        for idx, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                continue
            # Members can be flat ({id, firstName, ...}) or MediaAPI-wrapped
            # ({id, attributes:{...}}). Read whichever this account returns.
            attrs = row.get("attributes") or row
            member_id = str(row.get("id") or attrs.get("id")
                            or attrs.get("dsid") or attrs.get("altDsid") or "")
            account_name = str(attrs.get("accountName") or "")
            name = (" ".join(x for x in (attrs.get("firstName"),
                                         attrs.get("lastName")) if x).strip()
                    or account_name or attrs.get("name")
                    or attrs.get("appleId") or member_id)
            sharing = attrs.get("sharingPurchases")
            is_self = bool(own_email) and own_email == account_name.lower()
            # No member name/email/dsid in the log -- those identify real people
            # in the user's family. Log only the position and sharing state.
            kodiutils.log("MediaAPI family: member #%d sharing=%r%s"
                          % (idx, sharing,
                             " (self)" if is_self else ""))
            # Keep unless it explicitly says not sharing, and skip the account
            # itself.
            if sharing is False or is_self:
                continue
            if member_id:
                out.append({"id": member_id, "name": name or member_id})
        kodiutils.log("MediaAPI family: %d member(s) sharing purchases" % len(out))
        return out

    def _media_headers(self):
        """The bearer + media-user-token headers the MediaAPI calls share."""
        boot = self._bootstrap()
        return {
            "Authorization": "Bearer " + (boot.get("developer_token") or ""),
            "media-user-token": self._media_user_token() or "",
            "Origin": WEB_HOME,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self.session.headers.get("User-Agent", ""),
            "X-Apple-Store-Front": "%s-1,42" % self._storefront(),
        }

    def media_genres(self, family_member=None):
        """The genres present in the owned library, from the app's
        /v1/me/purchases/genres call. Each opens a genre-filtered film list via
        media_purchases(genre=<id>). Needs only the Apple TV+ sign-in."""
        boot = self._bootstrap()
        if not boot.get("developer_token") or not self._media_user_token():
            return []
        # Params as the app's MediaAPIGenreLoader builds them: both media kinds,
        # owned, name-sorted. Omitting types is what made the locker 500.
        params = {"types": "movies,tv-episodes", "filter": "owned",
                  "sort": "name"}
        if family_member:
            params["with"] = "sharedPurchases"
            params["filter[owner]"] = family_member
        data = self._media_get(MEDIA_API_HOST, "/v1/me/purchases/genres",
                               params, self._media_headers())
        rows = self._as_list((data or {}).get("data"))
        if not rows and isinstance(data, dict):
            kodiutils.log("MediaAPI genres: top-level keys=%s" % list(data.keys()))
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes") or row
            gid = str(row.get("id") or attrs.get("id") or "")
            name = attrs.get("name") or attrs.get("title") or gid
            if gid:
                out.append({"id": gid, "name": name})
        kodiutils.log("MediaAPI genres: %d genre(s)" % len(out))
        return out

    def _purchase_headers(self, bearer, mut):
        """The headers the MediaAPI purchases route is called with."""
        return {
            "Authorization": "Bearer " + bearer,
            "media-user-token": mut,
            "Origin": WEB_HOME,
            "Referer": WEB_HOME + "/",
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self.session.headers.get("User-Agent", ""),
            "X-Apple-Store-Front": "%s-1,42" % self._storefront(),
        }

    def purchases_probe(self):
        """One page of owned films, for Test connection: the number of rows,
        or None when Apple refused (media_purchases reads both as empty)."""
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut:
            return None
        data = self._media_get(
            MEDIA_API_HOST, "/v1/me/purchases",
            {"filter": "owned", "sort": "name", "types": "movies",
             "limit": 100, "offset": 0},
            self._purchase_headers(bearer, mut))
        if data is None:
            return None
        return len(self._as_list(data.get("data")))

    def _media_get(self, host, path, params, headers):
        """GET a MediaAPI (amp-api) endpoint, returning parsed JSON or None."""
        try:
            resp = self.session.get("https://%s%s" % (host, path),
                                    params=params, headers=headers, timeout=30)
        except Exception as exc:
            kodiutils.log_error("MediaAPI %s failed: %s" % (path, type(exc).__name__))
            return None
        if resp.status_code != 200:
            kodiutils.log_error("MediaAPI %s -> %s %s"
                                % (path, resp.status_code, resp.text[:200]))
            return None
        try:
            return resp.json()
        except ValueError:
            kodiutils.log_error("MediaAPI %s response was not JSON" % path)
            return None

    def report_playback_position(self, adam_id, item_type, position,
                                 finished=False):
        """Save an iTunes purchase's resume point, the way the Android app does.

        The app PUTs to /v1/me/playback/positions/{movies|tv-episodes}/{id},
        keyed by the title's external (adam) id, over bearer + media-user-token
        -- the session already held. Body is the lean playback-positions object
        the app sends (positionInMilliseconds + recordedAtTimestamp). Best
        effort: a failed report must never break playback.
        """
        boot = self._bootstrap()
        bearer = boot.get("developer_token")
        mut = self._media_user_token()
        if not bearer or not mut or not adam_id:
            return False
        kind = "movies" if str(item_type) == "Movie" else "tv-episodes"
        import datetime
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
        body = {"type": "playback-positions",
                "attributes": {
                    "positionInMilliseconds": int(max(0.0, position) * 1000),
                    "recordedAtTimestamp": stamp,
                }}
        headers = {
            "Authorization": "Bearer " + bearer,
            "media-user-token": mut,
            "Origin": WEB_HOME,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "User-Agent": self.session.headers.get("User-Agent", ""),
            "X-Apple-Store-Front": "%s-1,42" % self._storefront(),
        }
        url = "https://%s/v1/me/playback/positions/%s/%s" % (
            MEDIA_API_HOST, kind, adam_id)
        try:
            resp = self.session.put(url, data=json.dumps(body),
                                    headers=headers, timeout=15)
            if resp.status_code not in (200, 201, 202, 204):
                kodiutils.log_error("iTunes position PUT %s -> %s %s"
                                    % (adam_id, resp.status_code,
                                       resp.text[:150]))
                return False
            kodiutils.log("iTunes position saved: %s -> %dms%s"
                          % (adam_id, int(max(0.0, position) * 1000),
                             " (finished)" if finished else ""))
            return True
        except Exception as exc:
            kodiutils.log_error("iTunes position report failed: %s" % type(exc).__name__)
            return False

    def _purchase_entry(self, row, kind, included=None):
        """One MediaAPI purchase row -> the addon's list entry.

        kind is "movie", "tv" (a show) or "episodes" (an episode of a show).
        included is the response's JSON:API `included` index {(type,id): res},
        used to resolve the playback-position when it is returned there rather
        than inline on the relationship."""
        if not isinstance(row, dict):
            return None
        attrs = row.get("attributes") or {}
        title = attrs.get("name")
        adam_id = str(row.get("id") or attrs.get("id") or "")
        if not title or not adam_id:
            return None
        item_type = {"movie": "Movie", "rental": "Movie",
                     "tv": "Show"}.get(kind, "Episode")
        # MediaAPI descriptions are objects ({standard, short}), not strings.
        desc = attrs.get("description")
        if isinstance(desc, dict):
            desc = desc.get("standard") or desc.get("short")
        long_desc = attrs.get("longDescription")
        if isinstance(long_desc, dict):
            long_desc = long_desc.get("standard") or long_desc.get("short")
        plot = desc or long_desc
        if not isinstance(plot, str):
            plot = None
        art = {}
        artwork = attrs.get("artwork") or {}
        url = artwork.get("url")
        if url:
            poster = url.replace("{w}", str(POSTER_HEIGHT * 2 // 3)) \
                        .replace("{h}", str(POSTER_HEIGHT)).replace("{f}", "jpg")
            wide = url.replace("{w}", str(THUMB_WIDTH)) \
                      .replace("{h}", str(THUMB_WIDTH * 9 // 16)).replace("{f}", "jpg")
            art = {"poster": poster, "thumb": wide, "fanart": wide}
        duration = attrs.get("durationInMilliseconds", 0) // 1000 or None
        entry = {
            "id": adam_id,
            "adam_id": adam_id,
            "title": title,
            "sort_title": title,
            "type": item_type,
            "plot": plot,
            "art": art,
            "duration": duration,
            "itunes": True,
        }
        # Genre and release year ride the purchase row even when a synopsis does
        # not (TV purchases carry no description at all), so read them straight
        # off it -- a show with no plot still shows its genre and year.
        genre_names = attrs.get("genreNames")
        if isinstance(genre_names, list):
            names = [g for g in genre_names if isinstance(g, str) and g]
            if names:
                entry["genres"] = names
        released = self._release_date(attrs.get("releaseDate"))
        if released:
            entry["premiered"] = released
            try:
                entry["year"] = int(str(released)[:4])
            except (TypeError, ValueError):
                pass
        if item_type == "Episode":
            # Season/episode numbers so Kodi sorts and labels them, and the show
            # they belong to for the info screen.
            if attrs.get("episodeSeasonNumber") is not None:
                entry["season"] = attrs.get("episodeSeasonNumber")
            if attrs.get("episodeNumber") is not None:
                entry["episode"] = attrs.get("episodeNumber")
            if attrs.get("artistName"):
                entry["show_title"] = attrs.get("artistName")
        # The redownload stream Apple hands the Library page inline: each owned
        # row carries attributes.personalizedOffers, whose hlsUrl the app plays
        # directly (its "play" vs "navigate" choice turns on this url existing).
        # It answers for a delisted purchase the UTS /movies|/episodes page
        # 404s, so capture it for the delisted-playback fallback.
        for off in (attrs.get("personalizedOffers") or []):
            if isinstance(off, dict) and off.get("hlsUrl"):
                entry["itunes_hls"] = off["hlsUrl"]
                if off.get("rentalId"):
                    entry["rental_id"] = off["rentalId"]
                break
        # Resume comes inline as the playback-position relationship
        # (include[movies]=playback-position): positionInMilliseconds on its
        # first data entry. Kodi wants seconds and a total to draw the bar.
        rel = (row.get("relationships") or {}).get("playback-position") or {}
        pdata = self._as_list(rel.get("data"))
        if pdata:
            linkage = pdata[0] if isinstance(pdata[0], dict) else {}
            # The position attributes are inline on the relationship for some
            # responses and in the top-level `included` array for others; take
            # whichever carries them.
            pattrs = linkage.get("attributes") or {}
            if not pattrs.get("positionInMilliseconds") and included:
                res = included.get((linkage.get("type"), linkage.get("id")))
                if isinstance(res, dict):
                    pattrs = res.get("attributes") or pattrs
            pms = pattrs.get("positionInMilliseconds")
            if pms and duration:
                entry["resume"] = {"position": pms / 1000.0,
                                   "total": float(duration)}
            # recordedAtTimestamp is when the position was last saved -- the
            # field LibraryPage.js keys recency off, so Continue Watching can
            # order by most-recently-watched.
            if pattrs.get("recordedAtTimestamp") is not None:
                entry["recorded_at"] = pattrs.get("recordedAtTimestamp")
        return entry

    def _reverse_lookup(self, external_ids):
        """Map iTunes store (external) ids to their canonical umc ids.

        Apple's own client resolves a locker's store ids through the route it
        names getReverseLookupCanonicalIdsByExternalId. Its configurations
        document gives that route's path outright --
        /uts/v3/contents/lookup?ids=<comma-separated> -- and its LibraryPage
        code shows the call: a GET whose response maps each external id to an
        object carrying the canonical id (content[<externalId>].id). Unlike
        /movies/<id>, which answers only for films, this resolves episodes too,
        which is why a whole owned season would come back unnamed before.
        """
        ids = [str(i) for i in external_ids if i]
        if not ids:
            return {}
        data = self._get_json("/contents/lookup", {"ids": ",".join(ids)})
        content = None
        if isinstance(data, dict):
            content = data.get("content")
            if content is None and isinstance(data.get("data"), dict):
                content = data["data"].get("content")
        out = {}
        if isinstance(content, dict):
            for ext_id, row in content.items():
                if isinstance(row, dict) and row.get("id"):
                    # The row also names the season the episode belongs to,
                    # which the season grouping wants and would otherwise have
                    # to derive; keep it.
                    out[str(ext_id)] = {"canonical_id": row["id"],
                                        "type": row.get("type"),
                                        "season_id": row.get("seasonId"),
                                        "reference_id": row.get("referenceId"),
                                        "show_id": row.get("showId"),
                                        # Apple's own URLs survive a delisting
                                        # even when every content endpoint 404s,
                                        # and their slugs carry the names: the
                                        # episode's own url slug is its title
                                        # ("the-silver-queen"), the show url is
                                        # the series ("treasure-quest"), and the
                                        # season url gives the season number. So
                                        # a title dropped everywhere else is
                                        # still named from the address of its
                                        # page.
                                        "episode_url": row.get("url"),
                                        "show_url": row.get("showUrl"),
                                        "season_url": row.get("seasonUrl"),
                                        "title": (row.get("title")
                                                  or row.get("name")
                                                  or row.get("showTitle")
                                                  or row.get("showName"))}
        kodiutils.log("Reverse-lookup: %d/%d store id(s) -> canonical"
                      % (len(out), len(ids)))
        # The response shape here was read off the client's code, not a
        # capture, so if it resolves nothing do not fail silently into the
        # films-only fallback: log what actually came back, so a shape that
        # differs from the assumption is corrected rather than masked.
        if not out:
            if data is None:
                kodiutils.log("Reverse-lookup: no response (request failed)")
            else:
                top = list(data.keys()) if isinstance(data, dict) else type(data).__name__
                sample = ""
                if isinstance(content, dict) and content:
                    k = next(iter(content))
                    sample = " first entry %s=%s" % (
                        k, json.dumps(content[k])[:160])
                kodiutils.log("Reverse-lookup: 0 resolved; response top-level=%s%s"
                              % (top, sample))
        elif isinstance(content, dict):
            # Show one resolved entry outright: the canonical it names, its
            # type, and the raw row -- so the detail step after it can be
            # pointed at the right endpoint rather than assumed.
            k = next(iter(content))
            # Full row, untruncated: the season URL and any title-bearing field
            # sit past the 200-char cut, and they are exactly what names a
            # delisted episode, so the whole row is shown rather than its head.
            kodiutils.log("Reverse-lookup sample: %s -> %s"
                          % (k, json.dumps(content[k])))
        return out

    def resolve_store_id(self, adam_id, media_type=None):
        """A catalogue entry for a store id, via the id the catalogue uses.

        The locker names purchases by store id, and neither lookup service
        would turn those into titles here -- Apple's own wants a signed token,
        and the public one answered with nothing. The catalogue knows the
        mapping though, and it is asked two ways. First the reverse-lookup the
        client itself uses -- /uts/v3/contents/lookup -- which resolves a store
        id to its canonical umc id for a film or an episode alike; the detail
        is then fetched by that canonical id. Failing that, the older path:
        the detail endpoint answers to a film's store id directly.

        media_type, when the caller knows it (the locker does), picks the
        detail endpoint for the canonical id -- episodes for television, movies
        otherwise -- since /episodes/ takes a canonical id but 400s on a bare
        store one.
        """
        # Reverse-lookup first: it is the only path that names an episode.
        hit = self._reverse_lookup([adam_id]).get(str(adam_id))
        if hit and hit.get("canonical_id"):
            canonical = str(hit["canonical_id"])
            is_tv = str(media_type) == "4" or hit.get("type") == "Episode"
            item_type = "Episode" if is_tv else "Movie"
            # The canonical's detail is served by the web caller, not the store
            # one -- the store caller returned nothing for an episode canonical
            # (data=none in the log). This is the addon's ordinary detail path.
            data, _mut = self._detail_json(canonical, item_type)
            content = ((data or {}).get("data") or {}).get("content") or {}
            if content.get("title"):
                released = self._release_date(content.get("releaseDate"))
                rating = content.get("rating")
                return {
                    # Opened by the canonical id, like any other title.
                    "id": canonical,
                    "adam_id": str(adam_id),
                    "title": content.get("title"),
                    "sort_title": content.get("title"),
                    "type": item_type,
                    "plot": (content.get("description")
                             or content.get("heroDescription")),
                    "genres": [g.get("name")
                               for g in self._as_list(content.get("genres"))
                               if isinstance(g, dict) and g.get("name")],
                    "mpaa": (rating.get("displayName")
                             if isinstance(rating, dict) else None),
                    "premiered": released,
                    "year": int(released[:4]) if released[:4].isdigit() else None,
                    "show_title": content.get("showTitle"),
                    "show_id": content.get("showId"),
                    # The reverse-lookup already named the season; prefer it so
                    # episodes group without another request.
                    "season_id": hit.get("season_id") or content.get("seasonId"),
                    "season": content.get("seasonNumber"),
                    "episode": content.get("episodeNumber"),
                    "art": self._item_art(content.get("images") or {}, item_type),
                }
            # The web caller 404s on a delisted purchase, but the callers that
            # are sent account-owned content might not: the Apple TV app on an
            # Android TV plays this very title through the Android (vz) caller
            # with an mz_at_ssl session, and the desktop store (wlk) caller is
            # the one Apple sends personalizedOffers -- the owned copy's own
            # hlsUrl. The web path was never these. So the owned-content callers
            # are asked here before falling back to naming from the url slug,
            # and what each returns is logged outright: a title, an owned
            # Widevine stream, another 404, or an auth error -- so whether a
            # delisted purchase is reachable is answered from the response
            # rather than assumed.
            path = "/%s/%s" % ("episodes" if is_tv else "movies", canonical)
            # Not quiet: let each caller log its real status, so an auth failure
            # from an expired mz_at_ssl session (which returns the same None
            # here as a genuine 404) is told apart from the endpoint actually
            # not carrying the title. The vz caller logs auth-token-valid right
            # before this; a false there means the session is stale, not that
            # the owned path is closed.
            for label, data2 in (("vz", self._vz_json(path)),
                                  ("store", self._store_json(path))):
                if not data2:
                    kodiutils.log("Owned-caller probe (%s) %s: nothing returned "
                                  "(see the status above; if the vz session read "
                                  "auth-token-valid=false, it is expired -- "
                                  "refresh it before trusting this)"
                                  % (label, canonical))
                    continue
                c2 = self._deep_find(data2, "content")
                if not isinstance(c2, dict):
                    c2 = ((data2.get("data") or {}).get("content")
                          if isinstance(data2, dict) else None) or {}
                playables = self._deep_find(data2, "playables")
                has_stream = False
                if isinstance(playables, (list, dict)):
                    seq = (playables.values() if isinstance(playables, dict)
                           else playables)
                    for p in seq:
                        if not isinstance(p, dict):
                            continue
                        offers = (p.get("itunesMediaApiData") or {}).get(
                            "personalizedOffers") or []
                        if any(o.get("hlsUrl") for o in offers
                               if isinstance(o, dict)):
                            has_stream = True
                            break
                kodiutils.log("Owned-caller probe (%s) %s: title=%s, "
                              "personalizedOffers hlsUrl=%s"
                              % (label, canonical, c2.get("title") or "-",
                                 "YES" if has_stream else "no"))
                if c2.get("title"):
                    released = self._release_date(c2.get("releaseDate"))
                    rating = c2.get("rating")
                    return {
                        "id": canonical,
                        "adam_id": str(adam_id),
                        "title": c2.get("title"),
                        "sort_title": c2.get("title"),
                        "type": item_type,
                        "plot": (c2.get("description")
                                 or c2.get("heroDescription")),
                        "genres": [g.get("name")
                                   for g in self._as_list(c2.get("genres"))
                                   if isinstance(g, dict) and g.get("name")],
                        "mpaa": (rating.get("displayName")
                                 if isinstance(rating, dict) else None),
                        "premiered": released,
                        "year": (int(released[:4])
                                 if released[:4].isdigit() else None),
                        "show_title": c2.get("showTitle"),
                        "show_id": c2.get("showId"),
                        "season_id": hit.get("season_id") or c2.get("seasonId"),
                        "season": c2.get("seasonNumber"),
                        "episode": c2.get("episodeNumber"),
                        "art": self._item_art(c2.get("images") or {}, item_type),
                    }
            # Named a canonical but its detail had no title: a purchase Apple
            # has dropped from every content endpoint (detail 404s, season
            # metadata 404s, and the public store carries neither the item nor
            # its collection). The reverse-lookup's own URLs still name it --
            # the item's `url` slug is its title, `showUrl` the series and
            # `seasonUrl` the season number for an episode -- so it is named
            # from those rather than dropped. A film has a `url` and no show,
            # so the same slugs name it too; only the shape it is built into
            # differs, decided by whether the lookup called it an episode.
            own_title, _ = self._name_from_season_url(hit.get("episode_url"))
            show_name, _ = self._name_from_season_url(hit.get("show_url"))
            _, season_no = self._name_from_season_url(hit.get("season_url"))
            is_episode = (hit.get("type") == "Episode"
                          or bool(hit.get("show_url") or hit.get("season_id")))
            kodiutils.log("resolve_store_id %s: canonical=%s, no content detail; "
                          "naming from url -> %s / %s (season %s, %s)"
                          % (adam_id, canonical, show_name or "-",
                             own_title or "-", season_no or "-",
                             "episode" if is_episode else "movie"))
            if own_title or show_name:
                if not is_episode:
                    # A delisted film: named by its own url slug, opened by the
                    # canonical, no show or season to it.
                    return {
                        "id": canonical,
                        "adam_id": str(adam_id),
                        "title": own_title or show_name,
                        "sort_title": own_title or show_name,
                        "type": "Movie",
                        "delisted": True,
                    }
                title = own_title or show_name
                season_title = show_name or own_title
                if show_name and season_no:
                    season_title = "%s, Season %d" % (show_name, season_no)
                return {
                    "id": canonical,
                    "adam_id": str(adam_id),
                    "title": title,
                    "sort_title": title,
                    "type": "Episode",
                    "show_title": show_name,
                    "show_id": hit.get("show_id"),
                    "season_title": season_title,
                    "season_id": hit.get("season_id"),
                    "season": season_no,
                    "episode": None,
                    # No content endpoint serves this, so it cannot be played;
                    # the locker order is the only episode order, used to sort.
                    "delisted": True,
                }
        # Fallback: the detail endpoint answers to a film's store id directly --
        # playing a library entry proved it, resolving item_id 1610717981 to
        # its playable without any umc id involved. Only /movies/ takes a store
        # id; a 404 there is the real answer that the catalogue dropped it.
        for kind in ("movies",):
            data = self._store_detail(kind, str(adam_id), quiet=True)
            content = ((data or {}).get("data") or {}).get("content") or {}
            if not content.get("title"):
                continue
            released = self._release_date(content.get("releaseDate"))
            rating = content.get("rating")
            return {
                # The store id is what opens it, since that is what resolved
                # here and what the locker knows it by.
                "id": str(adam_id),
                "adam_id": str(adam_id),
                "title": content.get("title"),
                "sort_title": content.get("title"),
                "type": "Episode" if kind == "episodes" else "Movie",
                "plot": (content.get("description")
                         or content.get("heroDescription")),
                "genres": [g.get("name")
                           for g in self._as_list(content.get("genres"))
                           if isinstance(g, dict) and g.get("name")],
                "mpaa": (rating.get("displayName")
                         if isinstance(rating, dict) else None),
                "premiered": released,
                "year": int(released[:4]) if released[:4].isdigit() else None,
                "show_title": content.get("showTitle"),
                "season": content.get("seasonNumber"),
                "episode": content.get("episodeNumber"),
                "art": self._item_art(content.get("images") or {},
                                      "Episode" if kind == "episodes" else "Movie"),
            }
        # 404 rather than a refusal: the account owns it and Apple no longer
        # lists it. Nothing reachable can name a title the catalogue has
        # dropped.
        return None

    @staticmethod
    def _name_from_season_url(season_url, explicit_title=None):
        """A show name and season number from a season's Apple TV URL.

        The reverse-lookup returns a URL like
        https://tv.apple.com/us/season/<slug>/<umc id>, and Apple builds the
        slug from the show's name and the season -- "severance-season-1",
        "the-morning-show-season-3". So a title dropped from every content
        endpoint can still be named from the address of its page. An explicit
        title field, if the response carried one, wins over the slug.

        Returns (name, season_number). name is None when neither a title nor a
        usable slug is there -- a slug that is only "season-1" carries no name,
        and a made-up one is worse than none, so it is left blank.
        """
        if explicit_title:
            # A title field beats parsing a slug; still try the slug only for
            # the season number, which a bare title would not carry.
            season_no = None
            if season_url:
                m = re.search(r"season-(\d+)", season_url)
                if m:
                    season_no = int(m.group(1))
            return explicit_title, season_no
        if not season_url:
            return None, None
        # The slug is the path segment before the umc id.
        parts = [p for p in str(season_url).split("/") if p]
        slug = ""
        for i, part in enumerate(parts):
            if part.startswith("umc.") and i > 0:
                slug = parts[i - 1]
                break
        if not slug:
            slug = parts[-2] if len(parts) >= 2 else ""
        if not slug:
            return None, None
        tokens = slug.split("-")
        season_no = None
        # Strip a trailing "season N" (or "-N") off the slug so it does not
        # land in the name; keep the number for the season field.
        if len(tokens) >= 2 and tokens[-2] == "season" and tokens[-1].isdigit():
            season_no = int(tokens[-1])
            tokens = tokens[:-2]
        elif len(tokens) >= 1 and tokens[-1].isdigit() and len(tokens) > 1:
            season_no = int(tokens[-1])
            tokens = tokens[:-1]
        if not tokens:
            # The slug was only "season-1": no name in it, so do not invent one.
            return None, season_no
        name = " ".join(tokens).strip()
        # De-slugged words are lower case; title-case them, but leave a word
        # that is already mixed or all caps (an acronym) alone.
        name = " ".join(w if (w != w.lower()) else w.capitalize()
                        for w in name.split())
        return (name or None), season_no

    @staticmethod
    def _fps_params(data):
        """The key-server parameters a detail document names for its title.

        They hang off other playables' assets -- a trailer, the background
        video -- rather than off the purchase, which has no assets at all.
        Within one document they agree: the same svcId and the title's own
        adam id every time.
        """
        found = []

        def walk(node):
            if isinstance(node, dict):
                params = node.get("fpsKeyServerQueryParameters")
                if isinstance(params, dict) and params.get("svcId"):
                    found.append(params)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
        return found[0] if found else None

    def _store_detail(self, kind, content_id, quiet=False):
        """A title's detail as Apple's desktop TV app asks for it."""
        return self._store_json("/%s/%s" % (kind, content_id), quiet=quiet)

    def _store_json(self, path, extra=None, quiet=False):
        """Ask the UTS API as Apple's desktop TV app rather than the website.

        The caller decides what Apple is willing to say, and on two things it
        decides a great deal: the website is sent no personalizedOffers for a
        title, and its search returns Apple TV+ originals only. The same
        search asked as the store app returns the whole store.
        """
        params = {
            "caller": UTS_STORE_CALLER,
            "pfm": UTS_STORE_PFM,
            "v": UTS_STORE_VERSION,
            "locale": self._locale(),
            "sf": self._storefront(),
            "utscf": UTS_CLIENT_FLAGS,
            "utsk": self._bootstrap().get("utsk") or "",
        }
        if extra:
            params.update(extra)
        # The Windows-store caller authenticates with the developer token in the
        # UTS headers -- the redownload offer comes back on that alone, no store
        # session (verified: "offer fetched via windows(wlk)").
        headers = dict(self._uts_headers())
        try:
            resp = self.session.get(UTS_STORE_BASE + path, params=params,
                                    headers=headers, timeout=20)
        except Exception as exc:
            kodiutils.log_error("Store request %s failed: %s" % (path, type(exc).__name__))
            return None
        if resp.status_code != 200:
            # A caller sweeping many ids expects some to be absent and says so
            # itself, so it is not worth a line each.
            if not quiet:
                kodiutils.log_error("Store request %s -> %s %s"
                                    % (path, resp.status_code, resp.text[:200]))
            return None
        try:
            return resp.json()
        except ValueError:
            kodiutils.log_error("Store response for %s was not JSON" % path)
            return None

    def _get_text(self, path, extra_params, headers):
        try:
            resp = self.session.get(UTS_BASE + path, params=self._params(extra_params),
                                    headers=headers, timeout=30)
            if resp.status_code != 200:
                kodiutils.log_error("UTS %s -> %s %s" % (path, resp.status_code, resp.text[:200]))
                return None
            return resp.text
        except Exception as exc:
            kodiutils.log_error("UTS request error %s: %s" % (path, type(exc).__name__))
            return None

    def _collect_widevine_keys(self, manifest_url, headers=None, live=False):
        """Map each Widevine key id (hex) to its data: URI from the manifest.

        Apple's licence server needs the URI of the exact key a challenge is
        for; a title has separate video and audio keys, and sending the wrong
        one (or none) makes fpsRequest return 500. Index the keys by the key id
        inside each PSSH so the proxy can pick the right one per challenge.
        """
        keys = {}
        # Start markers (pre-roll length) read from this same master, so the
        # plugin can start playback past the ident with a seek on open.
        self._start_markers = {}
        # Variant playlists are authenticated by the token in their URL; the web
        # player requests them with no authorization/media-user-token headers,
        # and sending those makes the request fail.
        plain = {k: v for k, v in (headers or {}).items()
                 if k.lower() in ("user-agent", "origin")}
        try:
            # Apple's live manifest endpoint returns a transient 500 now and
            # then -- notably when a title is opened the instant the last one
            # closed -- so retry a server error a couple of times before giving
            # up rather than misreading one flaky response as a keyless stream.
            master = None
            for attempt in range(3):
                resp = self.session.get(manifest_url, headers=headers, timeout=30)
                if resp.status_code == 200:
                    master = resp.text
                    self._start_markers = \
                        license_proxy.start_markers_from_master(master)
                    break
                retrying = resp.status_code >= 500 and attempt < 2
                kodiutils.log_error("Master manifest -> %s for key collection%s"
                                    % (resp.status_code,
                                       " (retrying)" if retrying else ""))
                if not retrying:
                    break
                time.sleep(0.5 * (attempt + 1))
            if master is None:
                # A fetch failure is not the same as the stream having no keys.
                # Returning an empty map here would make the caller play in the
                # clear, and then fail on a stream that is in fact encrypted.
                # Signal "could not determine" so the caller assumes DRM and
                # lets the licence proxy match keys from what it discovers while
                # serving the variants.
                return None
            base = manifest_url.rsplit("/", 1)[0] + "/"

            def absolute(u):
                return u if u.startswith("http") else base + u

            # Read keys from the variants that will actually be played: Apple
            # keys each tier separately, so a key taken from a tier the proxy
            # drops is never the one InputStream Adaptive asks to decrypt.
            # Use the proxy's own ceiling (not a separate default) so the two
            # never diverge: when this capped at 360 while the proxy served the
            # L1 1080 tier, that tier's key was never collected -> kNoKey on L1.
            max_h = license_proxy.encrypted_height_cap(live)
            sdr_only = kodiutils.get_setting_bool("sdr_only", True)
            avc_only = kodiutils.get_setting_bool("avc_only", True)
            # Keep the same HDCP-LEVEL ceiling the manifest proxy applies, so a
            # key is only collected from a tier that will actually be served.
            allowed_hdcp = None if live else license_proxy.hdcp_allowed()

            lines = master.splitlines()
            video, skipped = [], 0
            for i, line in enumerate(lines):
                if not line.strip().startswith("#EXT-X-STREAM-INF"):
                    continue
                uri = next((x.strip() for x in lines[i + 1:i + 3]
                            if x.strip() and not x.strip().startswith("#")), None)
                if not uri:
                    continue
                if license_proxy.variant_unwanted(line.strip(), max_h,
                                                  sdr_only, avc_only,
                                                  allowed_hdcp):
                    skipped += 1
                    continue
                video.append(absolute(uri))

            audio = []
            for line in lines:
                if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line:
                    m = re.search(r'URI="([^"]+)"', line)
                    if m:
                        audio.append(absolute(m.group(1)))
            # A couple of each is enough: every kept video variant shares a
            # tier, and the audio rendition carries the separate audio key.
            targets = video[:2] + audio[:2]
            if not targets:
                kodiutils.log_error(
                    "No usable variants in master for key collection "
                    "(%d variants skipped by the quality filter)" % skipped)
                return keys

            without_key = 0
            for url in targets:
                try:
                    vresp = self.session.get(url, headers=plain, timeout=30)
                except Exception as exc:
                    kodiutils.log_error("Variant fetch failed: %s" % type(exc).__name__)
                    continue
                if vresp.status_code != 200:
                    kodiutils.log_error("Variant -> %s during key collection"
                                        % vresp.status_code)
                    continue
                found = False
                for line in vresp.text.splitlines():
                    if "urn:uuid:edef8ba9" in line:
                        m = re.search(r'URI="([^"]+)"', line)
                        if m:
                            kid = self._kid_from_data_uri(m.group(1))
                            if kid:
                                keys[kid] = m.group(1)
                                found = True
                if not found:
                    without_key += 1
            if not keys:
                kodiutils.log(
                    "No Widevine keys in %d variant(s): this stream carries no "
                    "Widevine encryption" % without_key)
        except Exception as exc:
            # A network error (Apple unreachable, DNS down) is not the same as
            # the stream having no keys. Returning an empty map here makes the
            # caller play in the clear and fail with "DRM license server not
            # configured"; signal "could not determine" so it assumes DRM.
            kodiutils.log_error("Widevine key collection failed: %s" % type(exc).__name__)
            return None
        return keys

    @staticmethod
    def _pssh_from_data_uri(uri):
        """Return the base64 PSSH carried in a key's data: URI."""
        try:
            from urllib.parse import unquote
            if "base64," not in uri:
                return None
            return kodiutils.b64_padded(unquote(uri.split("base64,", 1)[1]))
        except Exception:
            return None

    @staticmethod
    def _kid_from_data_uri(uri):
        """Extract the 16-byte key id (hex) from a Widevine data: URI PSSH."""
        try:
            import base64
            from urllib.parse import unquote
            if "base64," not in uri:
                return None
            pssh = base64.b64decode(
                kodiutils.b64_padded(unquote(uri.split("base64,", 1)[1])))
            # WidevinePsshData: key_id is field 2 -> tag 0x12, length 0x10 (16).
            i = pssh.find(b"\x12\x10")
            if i >= 0 and len(pssh) >= i + 18:
                return pssh[i + 2:i + 18].hex()
        except Exception:
            pass
        return None

    def get_widevine_certificate(self, cert_url=None):
        try:
            resp = self.session.get(cert_url or WIDEVINE_CERT_URL, timeout=30)
            if resp.status_code == 200:
                # The endpoint returns the raw DER certificate; ISA wants it as
                # correctly-padded base64.
                import base64
                return base64.b64encode(resp.content).decode("ascii")
        except Exception as exc:
            kodiutils.log_error("Widevine cert fetch failed: %s" % type(exc).__name__)
        return None

    @staticmethod
    def _q(url, key):
        m = re.search(r"[?&]%s=([^&]+)" % re.escape(key), url)
        return m.group(1) if m else ""

    # -- response parsing helpers ---------------------------------------

    @staticmethod
    def _filter_upnext_raw(shelf, raw_items):
        """Drop watchlisted titles from Apple's "Continue Watching" shelf.

        Apple's tab shelf uts.col.ChannelUpNext (displayType upNextLockup),
        which it titles "Continue Watching on Apple TV", lists two kinds of
        item: ones you have started (context "Continue") and ones you have only
        added to your Up Next / Watchlist (context "AddedToUpNext"). With the
        setting on (the default), keep only the started ones, so the shelf
        means what it says; the watchlisted titles still appear on the
        Watchlist. Other shelves are left untouched.
        """
        if not isinstance(raw_items, list):
            return raw_items
        is_upnext = (shelf.get("displayType") == "upNextLockup"
                     or str(shelf.get("id") or "").startswith("uts.col.ChannelUpNext"))
        if not is_upnext:
            return raw_items
        if not kodiutils.get_setting_bool("hide_watchlist_in_continue", True):
            return raw_items
        return [it for it in raw_items
                if not (isinstance(it, dict) and it.get("context") == "AddedToUpNext")]

    def _extract_shelves(self, data):
        if not data:
            return []
        shelves = []
        for shelf in self._as_list(self._deep_find(data, "shelves")):
            if not isinstance(shelf, dict):
                continue
            title = self._shelf_title(shelf)
            shelf_id = shelf.get("id") or shelf.get("channelId") or ""
            items = self._extract_items(self._filter_upnext_raw(shelf, shelf.get("items")))
            if items and shelf_id:
                shelves.append({
                    "id": str(shelf_id),
                    "title": title,
                    "items": items,
                    # Enough to fetch the rest of this shelf's items later.
                    "next": shelf.get("nextToken") or None,
                    "ctx": self._shelf_context(shelf, data),
                })
        return shelves

    def _shelf_context(self, shelf, data):
        """The ctx_* parameters Apple wants when paging a shelf.

        They are spelled out in the shelf's own url; where one is missing the
        canvas repeats it (its id is ctx_cvs, canvasInfo.entityId is
        ctx_brand) and the shelf's metrics carry ctx_shelf.
        """
        ctx = {}
        url = shelf.get("url")
        if isinstance(url, str) and "?" in url:
            for key, values in parse_qs(url.split("?", 1)[1]).items():
                if key.startswith("ctx_") and values:
                    ctx[key] = values[0]

        metrics = shelf.get("metrics")
        if isinstance(metrics, dict) and not ctx.get("ctx_shelf"):
            shelf_key = metrics.get("data.uts.shelfId")
            if shelf_key:
                ctx["ctx_shelf"] = shelf_key

        root = data.get("data") if isinstance(data, dict) and "data" in data else data
        canvas = root.get("canvas") if isinstance(root, dict) else None
        if isinstance(canvas, dict):
            if not ctx.get("ctx_cvs") and canvas.get("id"):
                ctx["ctx_cvs"] = canvas["id"]
            info = canvas.get("canvasInfo")
            if not ctx.get("ctx_brand") and isinstance(info, dict) and info.get("entityId"):
                ctx["ctx_brand"] = info["entityId"]
        return ctx

    def _harvest_streams(self, items):
        """Move any inline stream assets off the entries and into the cache.

        Sports clips (NotableMoment, Interview, KeyPlay, ...) have no detail
        endpoint of their own; the shelf is the only place their stream is
        offered, so it has to be kept when the listing is built.
        """
        streams = {}
        for item in items:
            assets = item.pop("stream_assets", None)
            if assets and item.get("id"):
                streams[str(item["id"])] = assets
        if not streams:
            return items
        cache = kodiutils.read_json(STREAM_CACHE, default={}) or {}
        cache.update(streams)
        if len(cache) > STREAM_CACHE_LIMIT:
            # Plain dicts keep insertion order, so this drops the oldest.
            for key in list(cache)[:len(cache) - STREAM_CACHE_LIMIT]:
                cache.pop(key, None)
        kodiutils.write_json(STREAM_CACHE, cache)
        return items

    def _cached_stream(self, content_id):
        cache = kodiutils.read_json(STREAM_CACHE, default={}) or {}
        return cache.get(str(content_id))

    def _shelf_title(self, shelf):
        header = shelf.get("header")
        if isinstance(header, dict):
            t = self._deep_find(header, "title")
            if isinstance(t, str) and t:
                return t
        return shelf.get("title") or shelf.get("displayType") or "More"

    @staticmethod
    def _release_date(value):
        """Apple's release dates are epoch milliseconds; Kodi wants a date.

        They are midnight UTC: read in local time, west of it, every title
        premiered a day early."""
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(float(value) / 1000.0))
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    @staticmethod
    def _resume_playable(raw):
        """The playable whose playEvent holds the account's watch position.

        Apple hangs the same playEvent off three different shapes: a single
        "playable" on most shelf items, a "playables" list on others, and on
        a title's own page a "playables" map keyed by playable id. Return the
        first playable that carries one rather than assuming a shape.
        """
        for node in (raw.get("playable"), raw.get("playables")):
            if isinstance(node, dict) and isinstance(node.get("playEvent"), dict):
                return node
            candidates = (list(node.values()) if isinstance(node, dict)
                          else node if isinstance(node, list) else [])
            for candidate in candidates:
                if isinstance(candidate, dict) and isinstance(
                        candidate.get("playEvent"), dict):
                    return candidate
        return None

    @classmethod
    def _resume_point(cls, raw):
        """How far into a title the account already is, from playEvent.

        Apple states the position twice, once for the whole media and once
        for the main feature inside it, and a capture of the site reporting
        playback pairs them exactly:

            playCursorInSeconds 288        -> playHeadInMilliseconds 288000
            mediaLengthInSeconds 5613      -> mediaLengthInMilliseconds 5613792
            contentPlayCursorInSeconds 247 -> mainContentInfo 247000
            contentMediaLengthInSeconds    -> mainContentInfo 5412792

        The outer pair measures the stream that is actually played, so it is
        the one Kodi's resume point wants; the inner pair skips whatever
        Apple counts as leading material.
        """
        node = cls._resume_playable(raw)
        event = node.get("playEvent") if isinstance(node, dict) else None
        if not isinstance(event, dict):
            return None
        position = event.get("playCursorInSeconds")
        total = event.get("mediaLengthInSeconds")
        if not isinstance(position, (int, float)) or position <= 0:
            return None
        if not isinstance(total, (int, float)) or total <= 0:
            return None
        # A finished title still carries its cursor; resuming at the end of
        # one would be worse than starting it again.
        if event.get("isDone"):
            return None
        return {"position": float(position), "total": float(total)}

    def _extract_items(self, items):
        results = []
        for raw in self._as_list(items):
            item = self._map_item(raw)
            if item:
                results.append(item)
        return self._harvest_streams(results)

    def _map_item(self, raw, force_type=None):
        if not isinstance(raw, dict):
            return None
        item_id = raw.get("id") or raw.get("canonicalId") or raw.get("adamId")
        title = raw.get("title") or raw.get("name")
        item_type = force_type or raw.get("type") or "Movie"
        # Skip tiles that are navigation rather than something to play.
        if not item_id or not title or item_type in CONTAINER_TYPES:
            return None
        rel = raw.get("releaseDate")
        year = (rel[:4] if isinstance(rel, str) and len(rel) >= 4
                else (self._release_date(rel) or "")[:4] or None)
        long_desc = raw.get("longDescription")
        # A title's own page sends "description", but a shelf item does not:
        # it carries the marketing lines instead, so those stand in rather
        # than leaving Kodi's info screen reading "No information available".
        plot = (raw.get("description")
                or (long_desc.get("standard") if isinstance(long_desc, dict) else "")
                or raw.get("longNote") or raw.get("heroDescription")
                or raw.get("shortNote") or raw.get("promoText") or "")
        season = raw.get("seasonNumber")
        episode = raw.get("episodeNumber")
        label = title
        if item_type == "Episode" and season and episode:
            label = "S%dE%d · %s" % (season, episode, title)

        start_time = None
        if item_type == "SportingEvent":
            kick_off, _ = self.event_times(raw)
            start_time = kick_off
            league = raw.get("leagueName") or raw.get("sportName")
            when = self.format_event_time(kick_off)
            if when:
                label = "%s · %s" % (when, title)
            extra = " · ".join(x for x in (league, when) if x)
            plot = "\n".join(x for x in (extra, plot) if x)
        # Movies and episodes carry their runtime on the shelf item; a sporting
        # event does not -- it sits on the item's playable instead (verified:
        # playables[0].duration on a Continue Watching event) -- so fall back
        # to it, and a match shows its length like everything else. The same
        # playable names the exact feed the item is (its externalId), which
        # Continue Watching needs so resuming plays that feed rather than
        # re-asking which one.
        duration = raw.get("duration")
        external_id = None
        # Only a resume item (Continue Watching, context "Continue") names the
        # one feed to play; a normal event tile keeps its picker so a race's
        # other feeds stay reachable.
        is_resume = raw.get("context") == "Continue"
        # A game currently airing marks its playables airingType "Live" (the
        # same signal list_playables uses at play time). Read from the shelf
        # item's own playables so the listing can tell a live game from a
        # finished one without another request: a live game's resume is a menu
        # choice, a finished game's is an ordinary VOD resume point.
        live = False
        for p in self._as_list(raw.get("playables")):
            if not isinstance(p, dict):
                continue
            if not duration and p.get("duration"):
                duration = p["duration"]
            if is_resume and not external_id and p.get("externalId"):
                external_id = p["externalId"]
            if p.get("airingType") == "Live":
                live = True
        resume = self._resume_point(raw)
        # A resume position belongs to one specific feed -- the one Apple was
        # tracking -- and its length is that feed's length. If the item is left
        # on its picker, Kodi shows the resume dialog before a feed is chosen
        # and then applies that position to whatever feed is picked, which for
        # a shorter feed (a 30-minute race against an hour-long replay) seeks
        # clean past the end. Bind the item to the feed the position belongs
        # to, so resuming plays that feed and the position stays within it.
        if resume and not external_id:
            node = self._resume_playable(raw)
            if node and node.get("externalId"):
                external_id = node["externalId"]
            elif item_type == "SportingEvent":
                # The feed the position belongs to cannot be identified, and a
                # sporting event's feeds differ in length, so a resume dialog
                # here could seek past the end of whichever feed the picker
                # lands on. Drop the resume rather than risk it; a single-feed
                # title (a film or episode) has no such ambiguity and keeps it.
                resume = None
        return {
            "id": item_id,
            "title": label,
            "sort_title": title,
            "type": item_type,
            "plot": plot,
            "year": year,
            "season": season,
            "episode": episode,
            # Continue Watching lists episodes without their show around them,
            # so the show's name and id travel on the item: the name to label
            # it by, the id to tell an episode apart from its show when its
            # own page is fetched.
            "show_title": raw.get("showTitle"),
            "show_id": raw.get("showId"),
            "duration": duration,
            # Whether the event is airing right now: a live game is played
            # through the live-mode menu (which owns where it starts), a
            # finished one resumes like any on-demand title.
            "live": live,
            # The feed this event item already represents (Continue Watching),
            # so playing it resumes that feed without a picker.
            "external_id": external_id,
            "start_time": start_time,
            # Clubs carry whether the account follows them; the canvas is
            # invalidated on a FAVORITE event, so it comes back up to date.
            "favourite": bool(raw.get("isFavorite")),
            "league_id": raw.get("leagueId"),
            # Apple sends these on shelf items as well as on a title's own
            # page, so Kodi's info screen fills in wherever a title is listed
            # rather than only where a detail document was fetched.
            "genres": [g.get("name") for g in self._as_list(raw.get("genres"))
                       if isinstance(g, dict) and g.get("name")],
            "mpaa": ((raw.get("rating") or {}).get("displayName")
                     if isinstance(raw.get("rating"), dict) else None),
            "tagline": raw.get("tagLine") or raw.get("heroDescription"),
            "studio": "Apple TV+" if raw.get("isAppleOriginal") else None,
            "premiered": self._release_date(raw.get("releaseDate")),
            "watched": bool(raw.get("isWatched")),
            # Which sport a fixture belongs to: a Grand Prix weekend exists
            # only for Motorsports, where MLS matches carry clubs instead.
            "sport": raw.get("sportName"),
            "resume": resume,
            "art": self._item_art(raw.get("images") or {}, item_type),
            # Harvested by _extract_shelves, never kept on the listed entry.
            "stream_assets": self._playable_assets(raw),
        }

    @staticmethod
    def _person_art(images):
        """A headshot for a cast member.

        Not _item_art: that sorts artwork into tall posters and wide stills by
        aspect ratio and discards anything square, which is how logos and team
        badges are kept out. A headshot is exactly square (1080x1080), so it
        was being discarded too, and the cast listed as bare names.
        """
        for entry in (images or {}).values():
            if not isinstance(entry, dict) or not entry.get("url"):
                continue
            url = AppleTVApi._sized_url(entry, width=600, height=600)
            return {"thumb": url, "icon": url, "poster": url}
        return {}

    def _item_art(self, images, item_type=None):
        """Pick a portrait and a wide artwork and size each to its own shape.

        Returns a dict ready for ListItem.setArt(). The poster slot is only
        filled when Apple actually supplies a tall artwork; forcing a 16:9
        still into a poster box is what produced cut-off images.

        An episode listed on its own -- Continue Watching does this -- is sent
        with its own still alongside its show's poster, and the poster was
        winning the tall slot, so every episode of a show looked identical.
        The show's poster is set aside for those, leaving the episode's still,
        which is what Apple's own client shows.
        """
        # A club (Team) has no poster or still, only its crest, which the
        # portrait/wide sort below drops as square. Give it the crest instead.
        if str(item_type) == "Team":
            return self._team_art(images)
        if str(item_type) == "Episode" and isinstance(images, dict):
            images = {k: v for k, v in images.items()
                      if "showposter" not in k.lower()}
        portrait = self._pick_image(images, PORTRAIT_IMAGE_KEYS, portrait=True)
        wide = self._pick_image(images, WIDE_IMAGE_KEYS, portrait=False)
        if str(item_type) == "Episode":
            # Of the wide artwork on an episode only posterArt differs between
            # episodes; shelfItemImage and shelfImageBackground are the show's
            # and are byte-identical across its episodes, so preferring the
            # usual order gave every episode the same branded title card.
            own = self._pick_image(images, ("posterArt",), portrait=False)
            wide = own or wide
        art = {}
        if portrait:
            art["poster"] = self._sized_url(portrait, height=POSTER_HEIGHT)
        if wide:
            art["thumb"] = self._sized_url(wide, width=THUMB_WIDTH)
            art["fanart"] = self._sized_url(wide, width=FANART_WIDTH)
        elif portrait:
            # Tall artwork only (some sports and channel rows): use it for the
            # thumbnail too rather than leaving the row blank.
            art["thumb"] = art["poster"]
        if art.get("thumb"):
            art["icon"] = art["thumb"]
        return art or None

    def _team_art(self, images):
        """A club crest for a Team tile, which _item_art otherwise discards.

        A club carries its badge as square logo artwork -- teamLogo is a
        3840x3840 crest, alongside light/dark variants and a near-square
        masterArtLogo -- which is exactly the shape the portrait/wide sort
        treats as "not artwork" and the key denylist filters out by name. Take
        the crest here so a club shows its badge rather than a blank tile,
        requested as png so its transparency survives.
        """
        if not isinstance(images, dict):
            return None
        entry = None
        for key in ("teamLogo", "teamLogoLight", "teamLogoDark", "masterArtLogo"):
            candidate = images.get(key)
            if isinstance(candidate, dict) and candidate.get("url"):
                entry = candidate
                break
        if entry is None:
            # Another league may name its crest differently; take any roughly
            # square image, the shape a badge always is.
            for candidate in images.values():
                if not isinstance(candidate, dict) or not candidate.get("url"):
                    continue
                try:
                    w, h = float(candidate.get("width")), float(candidate.get("height"))
                except (TypeError, ValueError):
                    continue
                if w > 0 and h > 0 and 0.85 <= w / h <= 1.25:
                    entry = candidate
                    break
        if entry is None:
            return None
        url = self._sized_url(entry, height=POSTER_HEIGHT, fmt="png")
        return {"thumb": url, "icon": url, "poster": url}

    @staticmethod
    def _image_shape(key, entry):
        """True/False for portrait/landscape, None when it cannot be told."""
        lowered = key.lower()
        if any(bad in lowered for bad in IMAGE_KEY_DENYLIST):
            return None
        width, height = entry.get("width"), entry.get("height")
        try:
            width, height = float(width), float(height)
        except (TypeError, ValueError):
            # No usable dimensions: fall back to Apple's naming convention.
            return True if "tall" in lowered or "poster" in lowered else None
        if width <= 0 or height <= 0:
            return None
        ratio = width / height
        if ratio <= 0.9:
            return True
        if ratio >= 1.2:
            return False
        return None  # roughly square (logos, team badges) -- not artwork

    def _pick_image(self, images, preferred, portrait):
        """Best image of the wanted shape: preferred keys first, then any."""
        if not isinstance(images, dict):
            return None
        candidates = [k for k in preferred if k in images]
        candidates += [k for k in images if k not in preferred]
        for key in candidates:
            entry = images.get(key)
            if not isinstance(entry, dict) or not entry.get("url"):
                continue
            if self._image_shape(key, entry) is portrait:
                return entry
        return None

    @staticmethod
    def _sized_url(entry, width=None, height=None, fmt="jpg"):
        """Fill an mzstatic {w}x{h} template, keeping the source's aspect.

        fmt is the image format the {f} slot asks for; a crest is requested as
        png so its transparency survives, artwork as jpg.
        """
        try:
            src_w, src_h = float(entry.get("width")), float(entry.get("height"))
            ratio = src_w / src_h if src_w > 0 and src_h > 0 else None
        except (TypeError, ValueError, ZeroDivisionError):
            ratio = None
        if width is None:
            width = int(round(height * ratio)) if ratio else height
        if height is None:
            height = int(round(width / ratio)) if ratio else width
        return (entry["url"].replace("{w}", str(int(width)))
                .replace("{h}", str(int(height)))
                .replace("{f}", fmt).replace("{c}", "").replace("{cropcode}", ""))

    @staticmethod
    def _as_list(value):
        if value is None:
            return []
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return list(value.values())
        return []

    def _deep_find(self, data, key):
        if isinstance(data, dict):
            if key in data:
                return data[key]
            for value in data.values():
                found = self._deep_find(value, key)
                if found is not None:
                    return found
        elif isinstance(data, list):
            for value in data:
                found = self._deep_find(value, key)
                if found is not None:
                    return found
        return None
