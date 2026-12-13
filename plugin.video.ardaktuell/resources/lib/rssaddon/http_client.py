import requests
import xbmc
from resources.lib.rssaddon.http_status_error import HttpStatusError
import re

def http_request(addon, url, headers=None, method="GET", data=None):

    if headers is None:
        headers = {}

    useragent = f"{addon.getAddonInfo('id')}/{addon.getAddonInfo('version')} (Kodi/{xbmc.getInfoLabel('System.BuildVersionShort')})"
    headers["User-Agent"] = useragent

    if method == "GET":
        req = requests.get
    elif method == "POST":
        req = requests.post
    else:
        raise HttpStatusError(
            addon.getLocalizedString(32152) % method)

    try:
        if method == "POST" and data:
            res = req(url, headers=headers, data=data, timeout=1)
        else:
            res = req(url, headers=headers, timeout=1)

    except requests.exceptions.RequestException as error:
        xbmc.log("Request Exception: %s" % str(error), xbmc.LOGERROR)
        raise HttpStatusError(addon.getLocalizedString(32153))

    if res.status_code == 200:
        encoding = None

        declaration = re.match(
            br"\s*<\?xml[^>]*\bencoding=[\"']([^\"']+)[\"']",
            res.content[:1024],
            re.IGNORECASE)
        if declaration:
            encoding = declaration.group(1).decode("ascii", errors="ignore")

        if not encoding:
            content_type = res.headers.get("Content-Type", "")
            charset_match = re.search(r"charset\s*=\s*[\"']?([^\"'\s;]+)", content_type, re.IGNORECASE)
            if charset_match:
                encoding = charset_match.group(1)

        if not encoding:
            encoding = "utf-8"

        try:
            rv = res.content.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            rv = res.content.decode("utf-8", errors="replace")

        return rv, res.cookies

    else:
        raise HttpStatusError(addon.getLocalizedString(
            32154) % (res.status_code, url))