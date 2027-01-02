"""Open a title in the Kodi add-on of the service that has it.

Plex's "where to watch" gives each service's web link, which holds the
service's own id of the title. TABLE turns that into the plugin:// address the
service's add-on uses for it: a movie is played, a show opens on its seasons.
The add-ons' addresses for movies are the ones Watch Party (github.com/
Breezyslasher/WatchParty, links.js) checked; those for shows are from each
add-on's own code. Nothing here opens an Android app or a website.

Left out, as the link does not hold what the add-on needs: HBO Max and
Discovery+ (their add-ons play by an id no page gives), Hulu, Pluto TV; and
Starz, for which Plex only has the links of shops that sell it.
"""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

UUID = r"([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"


def _q(addon, **args):
    return "plugin://%s/?%s" % (addon, urlencode(args))


# (add-on, its name, Plex's platform or None for any, the link, movie, show).
# movie and show take the id and the title; None: that add-on can't.
TABLE = (
    ("plugin.video.netflix", "Netflix", None, r"netflix\.com/(?:[a-z-]+/)?(?:title|watch)/(\d+)",
     lambda i, t: "plugin://plugin.video.netflix/play/movie/%s/" % i,
     lambda i, t: "plugin://plugin.video.netflix/directory/show/%s/" % i),
    ("slyguy.disney.plus", "Disney+", None, r"disneyplus\.com/(?:[a-z-]+/)?(?:browse/entity-|play/)" + UUID,
     lambda i, t: _q("slyguy.disney.plus", _="play", deeplink_id=i),
     lambda i, t: _q("slyguy.disney.plus", _="show", show_id="entity-" + i)),
    # Other channels' titles come with tv.apple.com links too; the add-on
    # plays Apple TV+ only
    ("plugin.video.appletv", "Apple TV", "appletv", r"tv\.apple\.com/[a-z]{2}/(?:movie|show)/[^/]+/(umc\.[A-Za-z0-9.]+)",
     lambda i, t: _q("plugin.video.appletv", action="play", item_id=i, item_type="Movie"),
     lambda i, t: _q("plugin.video.appletv", action="show", show_id=i)),
    ("plugin.video.tubitv", "Tubi", None, r"tubitv\.com/(?:movies|series)/(\d+)",
     lambda i, t: _q("plugin.video.tubitv", mode="GV", url=i),
     lambda i, t: _q("plugin.video.tubitv", mode="GE", url=i)),
    ("plugin.video.shoutfactorytv", "Shout! TV", None, r"watch\.shout-tv\.com/(?:video|series)/(\d+)",
     lambda i, t: _q("plugin.video.shoutfactorytv", action="play", id=i),
     lambda i, t: _q("plugin.video.shoutfactorytv", action="series", id=i)),
    ("plugin.video.aswim", "Adult Swim", None, r"adultswim\.com/videos/([a-z0-9-]+)",
     None,
     lambda i, t: _q("plugin.video.aswim", action="show", url="/videos/" + i, title=t)),
    ("plugin.video.fawesome", "Fawesome", None, r"fawesome\.tv/movies/(\d+)",
     lambda i, t: _q("plugin.video.fawesome", action="play", nid=i), None),
    ("plugin.video.amazon-test", "Prime Video", None, r"(?:amazon|primevideo)\.com/.*[?&]gti=(amzn1\.dv\.gti\.[0-9a-f-]+)",
     lambda i, t: _q("plugin.video.amazon-test", mode="PlayVideo", asin=i, name=t, adult=0), None),
    ("plugin.video.skyott", "Peacock", None, r"peacocktv\.com/watch/asset(/movies/[^?#\s]+)",
     lambda i, t: _q("plugin.video.skyott", action="play", slug=i), None),
    ("slyguy.paramount.plus", "Paramount+", None, r"paramountplus\.com/(?:[a-z]{2}/)?movies/(?:video|[^/?#]+)/([A-Za-z0-9_-]+)",
     lambda i, t: _q("slyguy.paramount.plus", _="play", video_id=i), None),
)


def _plain(link):
    """The service's link inside an affiliate one (...?u=<link>)."""
    inner = parse_qs(urlsplit(link).query).get("u", [""])[0]
    return inner if inner.startswith("https://") else link


def addon_path(platform, link, is_show, title=""):
    """(add-on id, name, plugin:// address, whether it plays) or None."""
    link = _plain(link or "")
    for addon, name, only, pattern, movie, show in TABLE:
        if only and only != platform:
            continue
        found = re.search(r"^https?://(?:[a-z0-9-]+\.)*" + pattern, link)
        build = show if is_show else movie
        if found and build:
            return addon, name, build(found.group(1), title), not is_show
    return None


def openers(offers, is_show, title, installed):
    """What can be opened here: one (name, address, plays, logo) per add-on that
    is installed. offers: (platform, link, kind of offer, logo) of each."""
    out, seen = [], set()
    for platform, link, kind, logo in offers:
        # An add-on plays what its subscription has, not what its shop sells
        if kind not in ("free", "subscription"):
            continue
        found = addon_path(platform, link, is_show, title)
        if found and found[0] not in seen and installed(found[0]):
            seen.add(found[0])
            out.append(found[1:] + (logo,))
    return out
