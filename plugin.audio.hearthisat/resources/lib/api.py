# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 hearthis.at
"""Anonymous read client for the hearthis.at API (api-v2.hearthis.at).

Only the Python standard library is used, so the add-on needs no dependency
besides xbmc.python. Nothing in here imports Kodi modules, which keeps the
client testable outside Kodi.
"""
import json
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

BASE_URL = 'https://api-v2.hearthis.at'
TIMEOUT = 20

# The API falls back to 20 entries when count is above 50.
MAX_COUNT = 50
# Sets page only via per_page (at most 100); page and count alone change nothing.
SET_PAGE_SIZE = 100

# Languages the API translates its texts into (query parameter l).
LANGUAGES = ('en', 'de', 'fr', 'es', 'pt', 'it', 'nl', 'sw', 'pl', 'cs')

TTL_LIST = 300
TTL_GENRES = 3600
TTL_PROFILE = 600

# Error responses whose JSON body still carries meaning (the cast endpoint
# answers 403/404/422 with {castable: false, status: ...}).
_STATUS_WITH_BODY = (400, 403, 404, 410, 422)


class ApiError(Exception):
    """A request that did not produce a usable answer.

    kind is one of: network, rate_limited, not_found, server, invalid.
    """

    def __init__(self, kind, status=None, detail=''):
        Exception.__init__(self, '{0} {1} {2}'.format(kind, status or '', detail).strip())
        self.kind = kind
        self.status = status


def segment(value):
    """Quote one path segment (author or track permalink, set id, genre id)."""
    value = str(value or '').strip()
    if not value:
        raise ApiError('invalid', detail='empty path segment')
    return quote(value, safe='')


def clamp_count(count):
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 20
    return max(1, min(MAX_COUNT, count))


def clamp_page(page):
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    return max(1, page)


def api_language(code):
    """Map a Kodi language code (de, de-DE, German) to one the API knows."""
    code = (code or '').strip().lower()[:2]
    return code if code in LANGUAGES else 'en'


class HearthisApi(object):

    def __init__(self, user_agent, cache=None, language='en', hide_ai=False, opener=urlopen, log=None):
        self.user_agent = user_agent
        self.cache = cache
        self.language = api_language(language)
        self.hide_ai = hide_ai
        self._opener = opener
        self._log = log or (lambda message: None)

    # -- plumbing ---------------------------------------------------------

    def build_url(self, path, params=None):
        query = dict((key, value) for key, value in (params or {}).items() if value not in (None, ''))
        query['l'] = self.language
        return '{0}{1}?{2}'.format(BASE_URL, path, urlencode(sorted(query.items())))

    def _fetch(self, url):
        request = Request(url, headers={'User-Agent': self.user_agent, 'Accept': 'application/json'})
        self._log('GET {0}'.format(url))
        try:
            response = self._opener(request, timeout=TIMEOUT)
            try:
                body = response.read()
            finally:
                response.close()
        except HTTPError as error:
            try:
                return _error_body(error)
            finally:
                error.close()
        except (URLError, socket.timeout, OSError) as error:
            raise ApiError('network', detail=str(error))
        try:
            return json.loads(body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            raise ApiError('invalid', detail='no JSON')

    def get(self, path, params=None, ttl=0):
        url = self.build_url(path, params)
        if ttl and self.cache is not None:
            hit = self.cache.get(url, ttl)
            if hit is not None:
                return hit
        data = self._fetch(url)
        if ttl and self.cache is not None and not _is_error(data):
            self.cache.set(url, data)
        return data

    def get_list(self, path, params=None, ttl=TTL_LIST):
        """A list endpoint. "No results" arrives as an object, never raise for it."""
        data = self.get(path, params, ttl)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and data.get('code') == 'not_found':
            raise ApiError('not_found', 404)
        return []

    def _ai(self):
        return 'without' if self.hide_ai else None

    # -- endpoints --------------------------------------------------------

    def feed(self, kind, page=1, count=20):
        """kind: popular, new or live."""
        params = {'type': kind, 'page': clamp_page(page), 'count': clamp_count(count)}
        if kind != 'live':
            params['ai'] = self._ai()
        return self.get_list('/feed/', params)

    def genres(self):
        return self.get_list('/categories/', {'source': 'app'}, ttl=TTL_GENRES)

    def genre_tracks(self, genre_id, page=1, count=20):
        params = {'source': 'app', 'page': clamp_page(page), 'count': clamp_count(count), 'ai': self._ai()}
        return self.get_list('/categories/{0}/'.format(segment(genre_id)), params)

    def search(self, kind, query, page=1, count=20):
        """kind: tracks, user or playlists."""
        params = {'t': query, 'type': kind, 'page': clamp_page(page), 'count': clamp_count(count)}
        if kind == 'tracks':
            params['ai'] = self._ai()
        return self.get_list('/search/', params)

    def user(self, permalink):
        data = self.get('/{0}/'.format(segment(permalink)), ttl=TTL_PROFILE)
        if not isinstance(data, dict) or _is_error(data) or not data.get('permalink'):
            raise ApiError('not_found', 404)
        return data

    def user_tracks(self, permalink, page=1, count=20):
        params = {'type': 'tracks', 'page': clamp_page(page), 'count': clamp_count(count)}
        return self.get_list('/{0}/'.format(segment(permalink)), params)

    def user_sets(self, permalink, page=1, count=20):
        params = {'type': 'playlists', 'page': clamp_page(page), 'count': clamp_count(count)}
        return self.get_list('/{0}/'.format(segment(permalink)), params)

    def set_tracks(self, set_permalink, page=1):
        params = {'per_page': SET_PAGE_SIZE, 'page': clamp_page(page)}
        return self.get_list('/set/{0}/'.format(segment(set_permalink)), params)

    def related(self, author, track):
        path = '/{0}/{1}/related/'.format(segment(author), segment(track))
        return self.get_list(path, ttl=TTL_PROFILE)

    def track(self, author, track):
        data = self.get('/{0}/{1}/'.format(segment(author), segment(track)))
        if not isinstance(data, dict) or _is_error(data):
            raise ApiError('not_found', 404)
        return data

    def cast(self, author, track):
        """Signed MP3 URL for this play. Never cached: every URL counts once."""
        data = self.get('/{0}/{1}/cast/'.format(segment(author), segment(track)))
        return data if isinstance(data, dict) else {}


def _error_body(error):
    """The JSON body of an HTTP error that still carries an answer, else raise."""
    if error.code == 429:
        raise ApiError('rate_limited', error.code)
    if error.code in _STATUS_WITH_BODY:
        try:
            return json.loads(error.read().decode('utf-8'))
        except (ValueError, UnicodeDecodeError, OSError):
            pass
        if error.code in (404, 410):
            raise ApiError('not_found', error.code)
        raise ApiError('invalid', error.code)
    raise ApiError('server', error.code)


def _is_error(data):
    return isinstance(data, dict) and data.get('status') == 'error'
