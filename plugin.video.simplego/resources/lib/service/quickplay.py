"""Fast play path: ask the background service to start the stream (see playservice).

Imports nothing but the standard library and Kodi's modules, so a channel
switch does not pay for loading the rest of the add-on.
"""

import json
import socket
import time
from urllib.parse import parse_qsl
from urllib.parse import urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

from resources.lib import playmessages
from resources.lib import resolveditem
from resources.lib.data import guidedata
from resources.lib.util import kodienv

PROPERTY = "%s.playservice" % kodienv.ADDON_ID
# Home window property: the live channel last handed to Kodi to play (views.channels.ChannelViews marks its row).
PLAYING = "%s.playing" % kodienv.ADDON_ID
# The plugin's play actions the service plays (see playservice.PlayService): a channel's, an on-demand title's.
ACTIONS = ("play", "vod", "trailer")
# An on-demand title's play address, as the service takes it (see streamsession.open_title).
TITLE_PARAMS = ("program", "title", "then", "station", "start")
CONNECT_TIMEOUT = 5
# How often a play waiting for the service's start looks again, in seconds (see wait_for_service).
STARTING_LOOK = 0.1
ANSWER_TIMEOUT = 600


def playing_mark(params):
    """Return what PLAYING keeps for a play: a live channel's id; nothing for a programme (watched back or restarted)."""
    return "" if params.get("programme") else params.get("id", "")


def _log(msg, level=xbmc.LOGDEBUG):
    """Log as kodiutil.log does, which the fast path does not load."""
    xbmc.log("[%s] %s" % (kodienv.ADDON_ID, msg), level)


def run(argv, started):
    """Play through the service; return False if it is not available (the caller falls back)."""
    begun = time.time()  # after Python's start and the imports: the log line below tells them apart
    params = dict(parse_qsl(argv[2].lstrip("?")))
    request = _request(params, argv)
    if request is None or not kodienv.isa_ready():
        return False
    service = _connect()
    if service is None:
        return False
    try:
        asked = time.time()
        result = _get(service, *request)
    except (OSError, ValueError) as e:  # no answer in time, or not one of the service's
        # The service has the request: playing directly too would open a second stream (and ask again).
        result = {"error": "api", "message": "play service: %s" % e}
    handle = int(argv[1])
    if result.get("error") == "auth":
        return False  # no (valid) login: the full plugin logs in by QR code, then plays
    if result.get("error") in playmessages.SILENT:
        resolveditem.resolve_nothing(handle)
        return True
    if "error" in result:
        _tell(argv[0], params, result)
        resolveditem.resolve_nothing(handle)
        return True
    answered = time.time()
    xbmcplugin.setResolvedUrl(handle, True, resolveditem.list_item(result))
    xbmcgui.Window(kodienv.HOME_WINDOW).setProperty(PLAYING, playing_mark(params))
    now = time.time()
    _log(
        "play: resolved through the service after %.2fs"
        " (start %.2fs, before asking %.2fs, the service %.2fs, the item %.2fs)"
        % (now - started, begun - started, asked - begun, answered - asked, now - answered),
        xbmc.LOGDEBUG,
    )
    return True


def _request(params, argv):
    """Return (the service's path, its query) for a play address; None for one it does not play."""
    action = params.get("action")
    if action not in ACTIONS:
        return None
    if action != "play":
        query = {k: params[k] for k in TITLE_PARAMS if params.get(k)}
        if query.get("then"):
            query["then"] = guidedata.kodi_answer(query["then"], argv)
        return "/vod", dict(query, trailer=1) if action == "trailer" else query
    # "stream" in IPTV Simple's catch-up URL (see iptvfiles._catchup).
    media = params.get("media") or params.get("stream")
    if not media:
        return None
    query = {"id": params.get("id", ""), "media": media}
    if params.get("programme"):
        query["programme"] = guidedata.kodi_resume(params["programme"], argv)
    return "/play", query


def _tell(base, params, result):
    """Say why nothing plays (the service's error answer, see playservice): its own message, Kodi's, or the provider's words."""
    addon = xbmcaddon.Addon()
    _log("play failed: %s" % result.get("message"), xbmc.LOGWARNING)
    if result.get("offer"):
        playmessages.offer_instead(base, addon.getLocalizedString(playmessages.ERRORS[result["error"]]), result["offer"])
    elif result["error"] in playmessages.KODI_WORDED:
        playmessages.tell_unplayable(params.get("title"))  # a channel's play has none: Kodi's general words
    elif result["error"] in playmessages.ERRORS:
        xbmcgui.Dialog().ok(addon.getAddonInfo("name"), addon.getLocalizedString(playmessages.ERRORS[result["error"]]))
    else:
        xbmcgui.Dialog().notification(addon.getAddonInfo("name"), (result.get("message") or "")[:120], xbmcgui.NOTIFICATION_ERROR)


def ask(path, timeout, **query):
    """Return the play service's JSON answer to a GET of `path` (see playservice); None if not had in time."""
    service = _connect()
    if service is None:
        return None
    try:
        return _get(service, path, query, timeout)
    except (OSError, ValueError):
        return None


def wait_for_service():
    """Wait while the service starts (see service.py).

    :return: True once it serves, False if it does not run, None if Kodi stops the call
    """
    home = xbmcgui.Window(kodienv.HOME_WINDOW)
    # Made before the wait: a Monitor learns only of the stops that come after it is made.
    monitor = xbmc.Monitor()
    while True:
        # Read before PROPERTY: the service sets PROPERTY first, then clears the mark (see playservice.PlayService.start).
        starting = home.getProperty(kodienv.SERVICE_STARTING)
        if home.getProperty(PROPERTY):
            return True
        if not starting:
            return False
        if monitor.waitForAbort(STARTING_LOOK):
            return None


def _connect():
    """Return (socket connected to the play service, its token); None if it does not run (or not yet)."""
    address = xbmcgui.Window(kodienv.HOME_WINDOW).getProperty(PROPERTY).split()
    if len(address) != 2:
        return None
    try:
        sock = socket.create_connection(("127.0.0.1", int(address[0])), timeout=CONNECT_TIMEOUT)
    except OSError as e:
        _log("play service unreachable (%s)" % e, xbmc.LOGWARNING)
        return None
    return sock, address[1]


def _get(service, path, query, timeout=ANSWER_TIMEOUT):
    """Send a bare HTTP/1.0 GET to the service and return its JSON answer.

    Not urllib.request: importing it (ssl, http.client, email) is a noticeable part of a switch on a TV stick.
    """
    sock, token = service
    path += "?" + urlencode(dict(query, token=token))
    with sock:
        # The service may wait on the user (the PIN, where to resume) before it answers a play.
        sock.settimeout(timeout)
        sock.sendall(("GET %s HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n" % path).encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0]
    if b" 200 " not in status + b" ":
        raise OSError(status.decode("latin1"))
    return json.loads(body.decode("utf-8"))
