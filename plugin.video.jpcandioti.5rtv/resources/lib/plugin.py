# -*- coding: utf-8 -*-
# Module: plugin.video.jpcandioti.5rtv
# Author: Juan Pablo Candioti - @JPCandioti
# Site: https://github.com/jpcandioti/plugin.video.jpcandioti.5rtv
# Created on: 2020-03-21

import json
from urllib.parse import parse_qsl, urlencode
from urllib.request import Request, urlopen

import inputstreamhelper
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

ADDON = xbmcaddon.Addon()

# Player embebido en https://rtsmedios.com.ar/rts-medios-en-vivo/
RESTREAM_TOKEN      = '6897bfdca0d64fac8b50ddb117ce7bf6'
RESTREAM_API_URL    = 'https://player-backend.restream.io/public/videos/' + RESTREAM_TOKEN + '?instant=true'
USER_AGENT          = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'

YOUTUBE_ADDON       = 'plugin.video.youtube'
YOUTUBE_CHANNEL     = 'UCCvR_NFSKLkPM-7zbGV2Ckg'
# Parámetro de InnerTube que abre la pestaña "Listas de reproducción" de un canal
# (usado por plugin.video.youtube >= 8.0.0).
YOUTUBE_PLAYLISTS_TAB = 'EglwbGF5bGlzdHMYAyABcADyBgkKB0IAogECCAE='

# Textos (resources/language/*/strings.po)
STR_LIVE            = 30000
STR_PAST_PROGRAMMES = 30001
STR_LIVE_TITLE      = 30002
STR_NO_LIVE         = 30003


def localize(string_id):
    return ADDON.getLocalizedString(string_id)


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[%s] %s' % (ADDON.getAddonInfo('id'), message), level)


def kodi_version():
    try:
        return int(xbmc.getInfoLabel('System.BuildVersion').split('.')[0])
    except ValueError:
        return 0


def set_title(list_item, title):
    """Título del item: InfoTagVideo en Kodi 20+, setInfo (deprecado) en Kodi 19."""
    if kodi_version() >= 20:
        list_item.getVideoInfoTag().setTitle(title)
    else:
        list_item.setInfo(type='video', infoLabels={'title': title})


def youtube_major_version():
    try:
        version = xbmcaddon.Addon(YOUTUBE_ADDON).getAddonInfo('version')
        return int(version.split('.')[0])
    except (RuntimeError, ValueError):
        return 0


def youtube_playlists_url():
    """URL de las playlists del canal según la versión del addon de YouTube.

    Desde la versión 8.0.0 el addon de YouTube cambió sus rutas y ya no
    reconoce channel/<id>/playlists/, por lo que se usa su ruta "browse"
    apuntando a la pestaña de listas de reproducción del canal.
    """
    if youtube_major_version() >= 8:
        return 'plugin://' + YOUTUBE_ADDON + '/browse?' + urlencode({
            'id': YOUTUBE_CHANNEL,
            'params': YOUTUBE_PLAYLISTS_TAB,
            'title': localize(STR_PAST_PROGRAMMES),
        })
    return 'plugin://' + YOUTUBE_ADDON + '/channel/' + YOUTUBE_CHANNEL + '/playlists/'


def get_live_url():
    """Obtiene la URL HLS firmada del streaming en vivo.

    La URL incluye un token que vence a las pocas horas, por eso se pide
    una nueva cada vez que se inicia la reproducción.
    """
    request = Request(RESTREAM_API_URL, headers={
        'User-Agent': USER_AGENT,
        'Origin': 'https://player.restream.io',
        'Referer': 'https://player.restream.io/',
    })
    response = urlopen(request, timeout=15)
    data = json.loads(response.read().decode('utf-8'))
    return data.get('videoUrlHls') or data.get('backupVideoUrlHls')


class Plugin:
    def __init__(self, argv):
        self.url = argv[0]
        self.handle = int(argv[1])
        self.params = dict(parse_qsl(argv[2][1:]))

    def build_url(self, **query):
        return self.url + '?' + urlencode(query)

    def run(self):
        if self.params.get('action') == 'live':
            self.play_live()
        else:
            self.mainlist()

    def mainlist(self):
        listing = []

        list_item = xbmcgui.ListItem(label=localize(STR_LIVE))
        list_item.setArt({'icon': 'DefaultTVShows.png'})
        list_item.setProperty('IsPlayable', 'true')
        set_title(list_item, localize(STR_LIVE_TITLE))
        listing.append((self.build_url(action='live'), list_item, False))

        list_item = xbmcgui.ListItem(label=localize(STR_PAST_PROGRAMMES))
        list_item.setArt({'icon': 'DefaultVideoPlaylists.png'})
        listing.append((youtube_playlists_url(), list_item, True))

        xbmcplugin.addDirectoryItems(self.handle, listing, len(listing))
        xbmcplugin.endOfDirectory(self.handle)

    def play_live(self):
        try:
            stream_url = get_live_url()
        except Exception as e:
            log('Error obteniendo el streaming en vivo: %s' % e, xbmc.LOGERROR)
            stream_url = None

        if not stream_url:
            xbmcgui.Dialog().notification(ADDON.getAddonInfo('name'), localize(STR_NO_LIVE),
                                          xbmcgui.NOTIFICATION_ERROR)
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return

        # El stream es HLS con segmentos fMP4 y audio en pista separada: el
        # demuxer ffmpeg de Kodi no logra abrirlo, se usa inputstream.adaptive.
        # inputstreamhelper se encarga de ofrecer instalarlo/habilitarlo si falta.
        if not inputstreamhelper.Helper('hls').check_inputstream():
            log('inputstream.adaptive no disponible', xbmc.LOGERROR)
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            return

        list_item = xbmcgui.ListItem(path=stream_url)
        list_item.setMimeType('application/vnd.apple.mpegurl')
        list_item.setContentLookup(False)
        list_item.setProperty('inputstream', 'inputstream.adaptive')
        if kodi_version() < 21:
            list_item.setProperty('inputstream.adaptive.manifest_type', 'hls')
        list_item.setProperty('inputstream.adaptive.stream_headers', 'User-Agent=' + USER_AGENT)
        xbmcplugin.setResolvedUrl(self.handle, True, list_item)


def run(argv):
    Plugin(argv).run()
