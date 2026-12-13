# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 hearthis.at
"""Routing and Kodi list items."""
import os
from urllib.parse import parse_qsl, urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from resources.lib import mapping
from resources.lib.api import ApiError, HearthisApi
from resources.lib.storage import FileCache, SearchHistory

ADDON_ID = 'plugin.audio.hearthisat'
CACHE_MAX_AGE = 86400

# String ids in resources/language/*/strings.po
S_POPULAR = 30001
S_NEW = 30002
S_LIVE = 30003
S_GENRES = 30004
S_SEARCH = 30005
S_SEARCH_TRACKS = 30010
S_SEARCH_USERS = 30011
S_SEARCH_SETS = 30012
S_SEARCH_HEADING = 30013
S_HISTORY_TRACKS = 30016
S_HISTORY_USERS = 30017
S_HISTORY_SETS = 30018
S_NEXT_PAGE = 30020
S_SOUNDS = 30021
S_SETS = 30022
S_SIMILAR = 30023
S_SHOW_ARTIST = 30024
S_HISTORY_REMOVE = 30025
S_ERROR_NETWORK = 30030
S_ERROR_RATE_LIMITED = 30031
S_ERROR_UNPLAYABLE = 30032
S_NO_RESULTS = 30033
S_HISTORY_CLEARED = 30034
S_CACHE_CLEARED = 30035
S_LIVE_PREFIX = 30036
S_ERROR_NOT_FOUND = 30037

HISTORY_LABELS = {'tracks': S_HISTORY_TRACKS, 'user': S_HISTORY_USERS, 'playlists': S_HISTORY_SETS}
SEARCH_LABELS = {'tracks': S_SEARCH_TRACKS, 'user': S_SEARCH_USERS, 'playlists': S_SEARCH_SETS}


def run(argv):
    Plugin(argv).dispatch()


class Plugin(object):

    def __init__(self, argv):
        self.base_url = argv[0] if len(argv) > 0 and argv[0] else 'plugin://{0}/'.format(ADDON_ID)
        self.handle = int(argv[1]) if len(argv) > 1 and argv[1] else -1
        query = argv[2] if len(argv) > 2 else ''
        self.params = dict(parse_qsl(query[1:] if query.startswith('?') else query))
        self.addon = xbmcaddon.Addon()
        profile = xbmcvfs.translatePath(self.addon.getAddonInfo('profile'))
        self.cache = FileCache(os.path.join(profile, 'cache'))
        self.history = SearchHistory(os.path.join(profile, 'search_history.json'))
        self.hide_ai = self.setting_bool('hide_ai')
        self.count = self.setting_int('items_per_page', 20)
        user_agent = '{0}/{1} (Kodi; +https://hearthis.at/)'.format(ADDON_ID, self.addon.getAddonInfo('version'))
        self.api = HearthisApi(user_agent, cache=self.cache, language=xbmc.getLanguage(xbmc.ISO_639_1),
                               hide_ai=self.hide_ai, log=self.log)

    # -- helpers ----------------------------------------------------------

    def log(self, message, level=xbmc.LOGDEBUG):
        xbmc.log('[{0}] {1}'.format(ADDON_ID, message), level)

    def text(self, string_id):
        return self.addon.getLocalizedString(string_id)

    def setting_bool(self, setting_id):
        return self.addon.getSetting(setting_id).lower() == 'true'

    def setting_int(self, setting_id, default):
        try:
            return int(self.addon.getSetting(setting_id))
        except (TypeError, ValueError):
            return default

    def url(self, **params):
        query = dict((key, value) for key, value in params.items() if value not in (None, ''))
        return '{0}?{1}'.format(self.base_url, urlencode(sorted(query.items())))

    def page(self):
        try:
            return max(1, int(self.params.get('page', 1)))
        except ValueError:
            return 1

    def notify(self, string_id, icon=xbmcgui.NOTIFICATION_INFO):
        xbmcgui.Dialog().notification(self.addon.getAddonInfo('name'), self.text(string_id), icon)

    def fanart(self):
        return self.addon.getAddonInfo('fanart')

    # -- dispatch ---------------------------------------------------------

    def dispatch(self):
        action = self.params.get('action', 'root')
        routes = {
            'root': self.root,
            'feed': self.feed,
            'genres': self.genres,
            'genre': self.genre,
            'search_menu': self.search_menu,
            'search_input': self.search_input,
            'search': self.search,
            'user': self.user,
            'user_tracks': self.user_tracks,
            'user_sets': self.user_sets,
            'set': self.set_tracks,
            'related': self.related,
            'play': self.play,
            'history_remove': self.history_remove,
            'clear_history': self.clear_history,
            'clear_cache': self.clear_cache,
        }
        handler = routes.get(action)
        if handler is None:
            self.log('unknown action {0}'.format(action), xbmc.LOGWARNING)
            self.end(False)
            return
        try:
            handler()
        except ApiError as error:
            self.log('API error in {0}: {1}'.format(action, error), xbmc.LOGWARNING)
            if error.kind == 'rate_limited':
                self.notify(S_ERROR_RATE_LIMITED, xbmcgui.NOTIFICATION_WARNING)
            elif error.kind == 'not_found':
                self.notify(S_ERROR_NOT_FOUND, xbmcgui.NOTIFICATION_WARNING)
            else:
                self.notify(S_ERROR_NETWORK, xbmcgui.NOTIFICATION_ERROR)
            if action == 'play':
                self.resolve_failed()
            else:
                self.end(False)

    def end(self, succeeded=True, cache=True):
        if self.handle >= 0:
            xbmcplugin.endOfDirectory(self.handle, succeeded=succeeded, cacheToDisc=cache)

    # -- folders ----------------------------------------------------------

    def folder(self, label, url, icon='DefaultFolder.png', art=None, context=None, label2=''):
        item = xbmcgui.ListItem(label, label2, offscreen=True)
        item_art = {'icon': icon, 'thumb': icon, 'fanart': self.fanart()}
        item_art.update(art or {})
        item.setArt(item_art)
        if context:
            item.addContextMenuItems(context)
        xbmcplugin.addDirectoryItem(self.handle, url, item, isFolder=True)

    def next_page(self, **params):
        item = xbmcgui.ListItem(self.text(S_NEXT_PAGE), offscreen=True)
        item.setArt({'icon': 'DefaultFolder.png', 'thumb': 'DefaultFolder.png', 'fanart': self.fanart()})
        item.setProperty('SpecialSort', 'bottom')
        xbmcplugin.addDirectoryItem(self.handle, self.url(**params), item, isFolder=True)

    def begin(self, title, content=''):
        if self.handle < 0:
            return
        xbmcplugin.setPluginCategory(self.handle, title)
        if content:
            xbmcplugin.setContent(self.handle, content)

    def root(self):
        self.cache.prune(CACHE_MAX_AGE)
        self.begin(self.addon.getAddonInfo('name'))
        self.folder(self.text(S_POPULAR), self.url(action='feed', type='popular'), 'DefaultMusicTop100.png')
        self.folder(self.text(S_NEW), self.url(action='feed', type='new'), 'DefaultMusicRecentlyAdded.png')
        self.folder(self.text(S_LIVE), self.url(action='feed', type='live'), 'DefaultAddonMusic.png')
        self.folder(self.text(S_GENRES), self.url(action='genres'), 'DefaultMusicGenres.png')
        self.folder(self.text(S_SEARCH), self.url(action='search_menu'), 'DefaultAddonsSearch.png')
        self.end()

    def feed(self):
        kind = self.params.get('type', 'popular')
        if kind not in ('popular', 'new', 'live'):
            kind = 'popular'
        title = self.text({'popular': S_POPULAR, 'new': S_NEW, 'live': S_LIVE}[kind])
        page = self.page()
        raw = self.api.feed(kind, page, self.count)
        self.list_tracks(title, raw, page, action='feed', type=kind)

    def genres(self):
        self.begin(self.text(S_GENRES))
        for genre in mapping.items(mapping.genre_item, self.api.genres()):
            self.folder(genre['name'], self.url(action='genre', id=genre['id'], name=genre['name']),
                        'DefaultMusicGenres.png')
        self.end()

    def genre(self):
        genre_id = self.params.get('id', '')
        page = self.page()
        raw = self.api.genre_tracks(genre_id, page, self.count)
        self.list_tracks(self.params.get('name') or genre_id, raw, page,
                         action='genre', id=genre_id, name=self.params.get('name'))

    def search_menu(self):
        self.begin(self.text(S_SEARCH))
        for kind in SearchHistory.KINDS:
            self.folder(self.text(SEARCH_LABELS[kind]), self.url(action='search_input', type=kind),
                        'DefaultAddonsSearch.png')
        limit = self.setting_int('search_history_size', 10)
        self.history.trim(limit)
        for entry in self.history.load()[:limit]:
            remove = (self.text(S_HISTORY_REMOVE), 'RunPlugin({0})'.format(
                self.url(action='history_remove', type=entry['type'], q=entry['query'])))
            label = self.text(HISTORY_LABELS[entry['type']]).replace('%s', entry['query'])
            self.folder(label, self.url(action='search', type=entry['type'], q=entry['query']),
                        'DefaultAddonsSearch.png', context=[remove])
        self.end(cache=False)

    def search_input(self):
        kind = self.params.get('type', 'tracks')
        if kind not in SearchHistory.KINDS:
            kind = 'tracks'
        keyboard = xbmc.Keyboard('', self.text(S_SEARCH_HEADING))
        keyboard.doModal()
        query = keyboard.getText().strip() if keyboard.isConfirmed() else ''
        # The keyboard folder never enters the history; the results replace it,
        # so going back returns to the search menu instead of the keyboard.
        self.end(False, cache=False)
        if not query:
            return
        self.history.add(kind, query, self.setting_int('search_history_size', 10))
        xbmc.executebuiltin('Container.Update({0})'.format(self.url(action='search', type=kind, q=query)))

    def search(self):
        kind = self.params.get('type', 'tracks')
        query = self.params.get('q', '').strip()
        if kind not in SearchHistory.KINDS or not query:
            self.end(False)
            return
        page = self.page()
        raw = self.api.search(kind, query, page, self.count)
        next_params = dict(action='search', type=kind, q=query)
        if kind == 'tracks':
            self.list_tracks(query, raw, page, **next_params)
        elif kind == 'user':
            self.list_users(query, raw, page, **next_params)
        else:
            self.list_sets(query, raw, page, **next_params)

    def user(self):
        permalink = self.params.get('user', '')
        user = mapping.user_item(self.api.user(permalink))
        if user is None:
            raise ApiError('not_found', 404)
        self.begin(user['name'])
        art = {'thumb': user['avatar']} if user['avatar'] else None
        self.folder('{0} ({1})'.format(self.text(S_SOUNDS), user['tracks']),
                    self.url(action='user_tracks', user=permalink, name=user['name']), 'DefaultMusicSongs.png', art)
        self.folder('{0} ({1})'.format(self.text(S_SETS), user['sets']),
                    self.url(action='user_sets', user=permalink, name=user['name']), 'DefaultMusicAlbums.png', art)
        self.end()

    def user_tracks(self):
        permalink = self.params.get('user', '')
        page = self.page()
        raw = self.api.user_tracks(permalink, page, self.count)
        self.list_tracks(self.params.get('name') or permalink, raw, page,
                         action='user_tracks', user=permalink, name=self.params.get('name'))

    def user_sets(self):
        permalink = self.params.get('user', '')
        page = self.page()
        raw = self.api.user_sets(permalink, page, self.count)
        self.list_sets(self.params.get('name') or permalink, raw, page,
                       action='user_sets', user=permalink, name=self.params.get('name'))

    def set_tracks(self):
        permalink = self.params.get('set', '')
        total = self.params.get('total', '')
        page = self.page()
        raw = self.api.set_tracks(permalink, page)
        title = self.params.get('name') or permalink
        self.list_tracks(title, raw, page, more=mapping.set_has_next_page(raw, page, total),
                         action='set', set=permalink, total=total, name=self.params.get('name'))

    def related(self):
        raw = self.api.related(self.params.get('author', ''), self.params.get('track', ''))
        self.list_tracks(self.text(S_SIMILAR), raw, 1, more=False)

    # -- lists ------------------------------------------------------------

    def list_tracks(self, title, raw, page, more=None, **next_params):
        self.begin(title, 'songs')
        tracks = mapping.track_items(raw, self.hide_ai)
        for track in tracks:
            self.add_track(track)
        self.finish(raw, page, len(tracks), more, next_params, sort=True)

    def list_users(self, title, raw, page, **next_params):
        self.begin(title, 'artists')
        users = mapping.items(mapping.user_item, raw)
        for user in users:
            art = {'thumb': user['avatar'], 'icon': user['avatar']} if user['avatar'] else {}
            if user['background']:
                art['fanart'] = user['background']
            self.folder(user['name'], self.url(action='user', user=user['permalink']), 'DefaultArtist.png', art,
                        label2=str(user['followers']))
        self.finish(raw, page, len(users), None, next_params)

    def list_sets(self, title, raw, page, **next_params):
        self.begin(title, 'albums')
        sets = mapping.items(mapping.set_item, raw)
        for playlist in sets:
            art = {'thumb': playlist['artwork'], 'icon': playlist['artwork']} if playlist['artwork'] else None
            context = []
            if playlist['author']:
                context.append((self.text(S_SHOW_ARTIST), 'Container.Update({0})'.format(
                    self.url(action='user', user=playlist['author']))))
            self.folder('{0} ({1})'.format(playlist['title'], playlist['tracks']),
                        self.url(action='set', set=playlist['permalink'], total=playlist['tracks'],
                                 name=playlist['title']),
                        'DefaultMusicAlbums.png', art, context, label2=playlist['artist'])
        self.finish(raw, page, len(sets), None, next_params)

    def finish(self, raw, page, shown, more, next_params, sort=False):
        if more is None:
            more = mapping.has_next_page(raw)
        if more and next_params:
            params = dict(next_params)
            params['page'] = page + 1
            self.next_page(**params)
        if not shown and not more:
            self.notify(S_NO_RESULTS)
        if sort and self.handle >= 0:
            xbmcplugin.addSortMethod(self.handle, xbmcplugin.SORT_METHOD_UNSORTED)
            xbmcplugin.addSortMethod(self.handle, xbmcplugin.SORT_METHOD_TITLE)
            xbmcplugin.addSortMethod(self.handle, xbmcplugin.SORT_METHOD_ARTIST)
            xbmcplugin.addSortMethod(self.handle, xbmcplugin.SORT_METHOD_DURATION)
        self.end()

    def add_track(self, track):
        label = track['title']
        if track['is_live']:
            label = '{0}: {1}'.format(self.text(S_LIVE_PREFIX), label)
        item = xbmcgui.ListItem(label, track['artist'], offscreen=True)
        art = {'fanart': self.fanart()}
        if track['artwork']:
            art.update({'thumb': track['artwork'], 'icon': track['artwork']})
        item.setArt(art)
        set_music_info(item, track)
        item.setProperty('IsPlayable', 'true')
        item.addContextMenuItems([
            (self.text(S_SIMILAR), 'Container.Update({0})'.format(
                self.url(action='related', author=track['author'], track=track['permalink']))),
            (self.text(S_SHOW_ARTIST), 'Container.Update({0})'.format(
                self.url(action='user', user=track['author']))),
        ])
        url = self.url(action='play', author=track['author'], track=track['permalink'], stream=track['stream_url'])
        xbmcplugin.addDirectoryItem(self.handle, url, item, isFolder=False)

    # -- playback ---------------------------------------------------------

    def play(self):
        author = self.params.get('author', '')
        track = self.params.get('track', '')
        fallback = self.params.get('stream', '')
        try:
            cast = self.api.cast(author, track)
        except ApiError as error:
            if error.kind == 'rate_limited' and not fallback:
                raise
            self.log('cast URL unavailable, using stream_url: {0}'.format(error), xbmc.LOGWARNING)
            cast = {}
        if not fallback and not cast.get('castable') and cast.get('status') != 'missing':
            sound = mapping.track_item(self.api.track(author, track))
            fallback = sound['stream_url'] if sound else ''
        url = mapping.resolve_stream(cast, fallback)
        if not url:
            self.notify(S_ERROR_UNPLAYABLE, xbmcgui.NOTIFICATION_WARNING)
            self.resolve_failed()
            return
        item = xbmcgui.ListItem(path=url, offscreen=True)
        # Sounds and live streams are served as audio/mpeg. Naming it here spares
        # Kodi a lookup request, so only the player fetches the signed URL.
        item.setMimeType('audio/mpeg')
        item.setContentLookup(False)
        xbmcplugin.setResolvedUrl(self.handle, True, item)

    def resolve_failed(self):
        if self.handle >= 0:
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem(offscreen=True))

    # -- actions without a folder -----------------------------------------

    def history_remove(self):
        self.history.remove(self.params.get('type', ''), self.params.get('q', ''))
        xbmc.executebuiltin('Container.Refresh')

    def clear_history(self):
        self.history.clear()
        self.notify(S_HISTORY_CLEARED)

    def clear_cache(self):
        self.cache.clear()
        self.notify(S_CACHE_CLEARED)


def set_music_info(item, track):
    """Title, artist, genre, duration and comment, for Kodi 19 as well as 20 and later."""
    # Kodi 19 already has getMusicInfoTag(), but its tag has no setters (they came with Kodi 20): check the tag itself
    tag = item.getMusicInfoTag() if hasattr(item, 'getMusicInfoTag') else None
    if tag is not None and hasattr(tag, 'setMediaType'):
        tag.setMediaType('song')
        tag.setTitle(track['title'])
        tag.setArtist(track['artist'])
        if track['genre']:
            tag.setGenres([track['genre']])
        if track['duration']:
            tag.setDuration(track['duration'])
        if track['year']:
            tag.setYear(track['year'])
        if track['description']:
            tag.setComment(track['description'])
        return
    info = {'mediatype': 'song', 'title': track['title'], 'artist': track['artist']}
    if track['genre']:
        info['genre'] = track['genre']
    if track['duration']:
        info['duration'] = track['duration']
    if track['year']:
        info['year'] = track['year']
    if track['description']:
        info['comment'] = track['description']
    item.setInfo('music', info)
