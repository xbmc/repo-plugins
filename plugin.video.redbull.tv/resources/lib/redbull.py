# -*- coding: utf-8 -*-
# GNU General Public License v3.0 (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
""" Implementation of RedBullTV class """

from __future__ import absolute_import, division, unicode_literals
import xbmc
from kodiutils import to_unicode, url_for


class RedBullTV():

    REDBULL_STREAMS = 'https://dms.redbull.tv/v3/'
    REDBULL_API = 'https://api.redbull.tv/v3/'
    REDBULL_RESOURCES = 'https://resources.redbull.tv/'
    # redbull.tv's and the apps' own catalogue, no token: kind is products
    # (a page: which rows it has) or collections (a row: its cards).
    REDBULL_CATALOGUE = 'https://tv-api.redbull.com/{kind}/v5.3/rbtv/en_US/{country}/{uid}'
    REDBULL_DYNAMIC = 'https://tv-api.redbull.com/products/dynamic/v5.2/rbtv/en_US/{country}/{uid}'
    REDBULL_SEARCH = 'https://tv-api.redbull.com/search/v5.1/rbtv/en_US/{country}/{kind}?q={query}&offset={offset}'
    HOME = 'PN-discover'            # the apps' home page (home_product in redbull.tv's config)

    # How long a session token is used before asking for a new one. The
    # add-on's interpreter is reused between calls (reuselanguageinvoker), so
    # without this one token would live as long as Kodi does.
    SESSION_TTL = 3600

    def __init__(self):
        self._token, self._token_at, self._country = None, 0, 'us'
        self._no_session_at = 0

    @property
    def token(self):
        import time
        if not self._token or time.time() - self._token_at > self.SESSION_TTL:
            session = self.get_json(self.REDBULL_API + 'session?category=smart_tv&os_family=android',
                                    use_token=False)
            if not session.get('token'):
                raise IOError('no session token')
            self._token = session['token']
            self._country = (session.get('country_code') or 'us').lower()
            self._token_at = time.time()
        return self._token

    @property
    def country(self):
        """The country the session names. The catalogue and its search need no
        session, so without one they go on with the last known country."""
        import time
        if time.time() - self._no_session_at > 60:
            try:
                self.token  # pylint: disable=pointless-statement
            except IOError as exc:
                self._no_session_at = time.time()
                xbmc.log('No Red Bull session: {exc}'.format(exc=exc), xbmc.LOGWARNING)
        return self._country

    # The 24/7 channels (redbull.tv's 'Streaming 24/7' row), from the
    # catalogue's 'epg' page, else read off redbull.tv's home page, else this
    # list (as of 2026-11-30). World of Red Bull plays as 'linear-borb'.
    LIVE_CHANNELS = [
        ('linear-borb', 'World of Red Bull'),
        ('rrn:content:video-channels:e0e6dee0-8c39-4de1-9488-72828468efe0', 'Padel'),
        ('rrn:content:video-channels:ee30c528-32b1-4604-8976-e3bcee4ae7f0', 'Bike'),
        ('rrn:content:video-channels:870bcfa8-62b1-4e84-9c85-39f083df368a', 'Adventure'),
        ('rrn:content:video-channels:fd4ed3c9-1800-477b-9909-53255da06632', 'Motorsports'),
        ('rrn:content:video-channels:2f6afaec-7ade-4fb8-961a-a51aa8279a99', 'Surfing'),
        ('rrn:content:video-channels:5021f46c-6f34-4f51-ba1f-967f2885ac97', 'Skateboarding'),
        ('rrn:content:video-channels:f4aa4fe4-5ce6-4b1c-a60b-abc6f21f16d0', 'Winter'),
        ('rrn:content:video-channels:69a66f02-21fd-42a1-be5b-6965541cfe6a', 'Action Reel'),
    ]
    WORLD_OF_RED_BULL = 'rrn:content:video-channels:c81f8686-ab67-4965-ba04-5f6658bb96cc'

    def get_live_channels(self):
        """[(uid, title)] of the 24/7 channels, World of Red Bull first."""
        found = self._catalogue_channels()
        if len(found) < 3:
            found = self._website_channels()
        if len(found) < 3:
            return list(self.LIVE_CHANNELS)
        found = [('linear-borb', t) if uid == self.WORLD_OF_RED_BULL else (uid, t) for uid, t in found]
        found.sort(key=lambda c: c[0] != 'linear-borb')
        return found

    def _catalogue_channels(self):
        try:
            rows = self.catalogue('products', 'epg').get('collections') or []
            cards = [card for row in rows for card in self.catalogue('collections', row['id'], '?limit=50&offset=0').get('cards') or []]
        except IOError as exc:
            xbmc.log('Live channels from the catalogue: {exc}'.format(exc=exc), xbmc.LOGWARNING)
            return []
        return [(card['id'], card['title']) for card in cards if ':video-channels:' in card.get('id', '') and card.get('title')]

    @staticmethod
    def _website_channels():
        import re
        try:
            from urllib.request import Request, urlopen
            request = Request('https://www.redbull.tv/en', headers={'User-Agent': 'Mozilla/5.0'})
            page = to_unicode(urlopen(request, timeout=20).read()).replace('\\"', '"')
        except Exception as exc:  # pylint: disable=broad-except
            xbmc.log('Live channels from redbull.tv: {exc}'.format(exc=exc), xbmc.LOGWARNING)
            return []
        found = []
        for match in re.finditer(r'"id":"(rrn:content:video-channels:[0-9a-f-]+)"', page):
            title = re.search(r'"title":"([^"]+)"', page[match.end():match.end() + 6000])
            uid = match.group(1)
            if uid not in [f[0] for f in found] and title:
                found.append((uid, title.group(1)))
        return found

    # The kinds of result the catalogue's search has, in the order v3 gives them
    SEARCH_KINDS = ('top_results', 'videos', 'films', 'shows', 'events', 'talents')
    SEARCH_PAGE = 15            # results an answer holds, whatever limit is asked

    def search(self, query):
        """The search answer: its collections (Top Results, Videos, Films,
        Shows, Events, athletes), each with its first items; search_all()
        gets the rest of one. From the catalogue, else the v3 API."""
        from concurrent.futures import ThreadPoolExecutor
        from urllib.parse import quote
        try:
            with ThreadPoolExecutor(len(self.SEARCH_KINDS)) as pool:
                found = [col for col in pool.map(lambda kind: self._search_page(query, kind), self.SEARCH_KINDS) if col['items']]
            if found:
                return dict(collections=found)
        except IOError as exc:
            xbmc.log('Search in the catalogue: {exc}'.format(exc=exc), xbmc.LOGWARNING)
        return self.get_json(self.REDBULL_API + 'search?q=' + quote(query) + '&limit=50&offset=0', use_token=True)

    def _search_page(self, query, kind, offset=0):
        from urllib.parse import quote
        answer = self.get_json(self.REDBULL_SEARCH.format(country=self.country, kind=kind, query=quote(query, safe=''), offset=offset))
        return dict(label=answer.get('label') or '', collection_type=kind, meta=answer.get('meta') or {}, offset=offset,
                    items=[self.card_item(card) for card in answer.get('cards') or []])

    def search_all(self, query, collection):
        """All items of one of search()'s collections."""
        items = list(collection.get('items') or [])
        if 'offset' not in collection:           # v3's: it came whole
            return items
        total = collection['meta'].get('total') or 0
        try:
            for offset in range(self.SEARCH_PAGE, min(total, 100), self.SEARCH_PAGE):
                items += self._search_page(query, collection['collection_type'], offset)['items']
        except IOError as exc:
            xbmc.log('Search, further results: {exc}'.format(exc=exc), xbmc.LOGWARNING)
        return items

    def get_seasons(self, show_id):
        """[(collection id, label)] of a show's seasons, from redbull.tv's own
        catalogue (tv-api.redbull.com, no sign-in): the v3 API's show page
        lists none, but its collections '<show>:season:<n>' hold the episodes."""
        try:
            show = self.get_json('https://tv-api.redbull.com/products/v5.3/rbtv/en_US/us/' + show_id)
        except IOError:
            return []
        seasons = []
        for collection in show.get('collections') or []:
            cid = collection.get('id') or ''
            number = cid.rsplit(':season:', 1)[1] if ':season:' in cid else None
            if number:
                seasons.append((cid, collection.get('label') or 'Season ' + number))
        return sorted(seasons, key=lambda s: int(s[0].rsplit(':', 1)[1]) if s[0].rsplit(':', 1)[1].isdigit() else 0)

    def catalogue(self, kind, uid, query=''):
        from urllib.parse import quote
        return self.get_json(self.REDBULL_CATALOGUE.format(kind=kind, country=self.country, uid=quote(uid, safe=':')) + query)

    def get_links(self, uid):
        """The buttons of a title's page (Watch Replay, Play Trailer ...), from
        the catalogue, else the v3 API."""
        from urllib.parse import quote
        try:
            page = self.get_json(self.REDBULL_DYNAMIC.format(country=self.country, uid=quote(uid, safe=':')))
            if 'links' in page:
                return page['links'] or []
        except IOError as exc:
            xbmc.log('Buttons from the catalogue: {exc}'.format(exc=exc), xbmc.LOGWARNING)
        return self.get_content(self.get_product_url(uid)).get('links') or []

    # A card's badge -> the v3 API's status label. 'on_now' is also on the
    # 24/7 channels, which are always on and get no label.
    BADGES = {'live': 'Live', 'live_now': 'Live', 'on_now': 'Live', 'upcoming': 'Upcoming', 'time_tba': 'Time TBA'}

    @classmethod
    def card_item(cls, card):
        """A catalogue card in the shape of the v3 API's items: its pictures
        as resources, its badge as status."""
        import time
        item = dict(card, resources=list(card.get('media_resources') or {}))
        if ':video-channels:' not in (card.get('id') or ''):
            labels = [cls.BADGES[b.get('type')] for b in card.get('badges') or [] if b.get('type') in cls.BADGES]
            # An old video can still say 'Time TBA': it never got a date, and is not coming
            stale = labels == ['Time TBA'] and card.get('type') == 'video' and (card.get('start_time') or '')[:10] < time.strftime('%Y-%m-%d')
            if labels and not stale:
                item['status'] = dict(label=labels[0], start_time=card.get('start_time'))
        return item

    def get_row(self, uid, page=1, limit=20, fallback=True):
        """A row in the shape of the v3 API's collections: {label, items,
        meta}; the v3 API's own answer if the catalogue has none."""
        try:
            row = self.catalogue('collections', uid, '?limit=%d&offset=%d' % (limit, (page - 1) * limit))
        except IOError as exc:
            if not fallback:
                raise
            xbmc.log('Row from the catalogue: {exc}'.format(exc=exc), xbmc.LOGWARNING)
            row = {}
        if fallback and 'cards' not in row:
            return self.get_content(self.get_collection_url(uid), page, limit)
        return dict(label=row.get('label') or '', meta=row.get('meta') or {},
                    items=[self.card_item(card) for card in row.get('cards') or []])

    def get_page(self, uid):
        """The rows of a page as the apps lay it out (the home page, an event,
        an athlete ...): [{id, label, total, first, account}]. account is
        'favorites' or 'continueWatching' for a row that is the signed-in
        person's own, else None. Empty and retired rows are left out.
        Each row's name is in the row itself, so they are asked together."""
        from concurrent.futures import ThreadPoolExecutor
        rows = self.catalogue('products', uid).get('collections') or []

        def look(row):
            address = (row.get('request_data') or {}).get('url') or ''
            account = next((name for name in ('favorites', 'continueWatching') if '/%s/' % name in address), None)
            try:
                found = self.get_row(row['id'], limit=1, fallback=False)
            except IOError:
                return None
            if not account and not found['items']:
                return None
            return dict(id=row['id'], label=found['label'], total=found['meta'].get('total') or len(found['items']),
                        first=(found['items'] or [None])[0], account=account)

        with ThreadPoolExecutor(8) as pool:
            return [row for row in pool.map(look, [r for r in rows if r.get('id')]) if row]

    def get_play_url(self, uid):
        return self.REDBULL_STREAMS + uid + '/' + self.token + '/playlist.m3u8'

    def get_collection_url(self, uid):
        return self.REDBULL_API + 'collections/' + uid

    def get_product_url(self, uid):
        return self.REDBULL_API + 'products/' + uid

    def get_json(self, url, use_token=False, retry=True):
        try:  # Python 3
            from urllib.error import URLError
            from urllib.request import Request, urlopen
        except ImportError:  # Python 2
            from urllib2 import Request, URLError, urlopen

        request = Request(url)
        if use_token:
            request.add_header('Authorization', self.token)
        try:
            response = urlopen(request, timeout=20)
        except URLError as exc:
            if use_token and retry and getattr(exc, 'code', None) in (401, 403):
                self._token = None  # the session token lapsed: a new one, once
                return self.get_json(url, use_token, retry=False)
            if getattr(exc, 'code', None) == 404:
                # Red Bull still lists some retired collections (Discover's
                # 'Athletes'); treat them as empty, so the menu says 'No
                # results' instead of 'Error getting data'.
                xbmc.log('Not found: {url}'.format(url=url.split('?', 1)[0]), xbmc.LOGDEBUG)
                return {}
            raise IOError(str(exc.reason))  # pylint: disable=raise-missing-from

        from json import loads
        # The address only, at debug level: a search's query is the listener's own words.
        xbmc.log('Access: {url}'.format(url=url.split('?', 1)[0]), xbmc.LOGDEBUG)
        # NOTE: With Python 3.5 and older json.loads() does not support bytes or bytearray, so we convert to unicode
        try:
            return loads(to_unicode(response.read()))
        except ValueError:
            raise IOError('not JSON from {url}'.format(url=url))  # pylint: disable=raise-missing-from

    def _iptv_id(self, uid):
        """IPTV Manager channel id: 'redbulltv' stays World of Red Bull's (the
        id it had when it was the only channel), the others by their uuid."""
        return 'redbulltv' if uid == 'linear-borb' else 'redbulltv.' + uid.rsplit(':', 1)[-1][:8]

    def get_iptv_channels(self):
        """All the 24/7 channels for Kodi's TV guide (it used to be only World
        of Red Bull)."""
        channels = []
        for index, (uid, title) in enumerate(self.get_live_channels()):
            art_id = self.WORLD_OF_RED_BULL if uid == 'linear-borb' else uid
            channels.append(dict(
                name=title if uid != 'linear-borb' else 'Red Bull TV',
                stream=url_for('play_uid', uid=uid),
                id=self._iptv_id(uid),
                logo='{base}/{id}/rbtv_display_art_square/im:i:w_512,q_70'.format(base=self.REDBULL_RESOURCES.rstrip('/'), id=art_id),
                preset=88 + index,
            ))
        return channels

    def get_epg(self):
        return self.get_json(self.REDBULL_API + 'epg?complete=true', use_token=True)

    def get_iptv_epg(self):
        from collections import defaultdict
        import re

        epg = defaultdict(list)
        regexp = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}.\d{3}(Z|\+00:00)')

        # Process the individual EPG items
        # v3/epg is World of Red Bull's schedule. It answered 404 from about
        # 2026-12-03 and was back on 2027-01-02. The other channels have none:
        # a channel without one gets a two-day block under its own name, so
        # Kodi's guide is not empty.
        try:
            schedule = (self.get_epg() or {}).get('items') or []
        except IOError:
            schedule = []
        for item in schedule:
            if not regexp.match(item.get('start_time', '')):
                xbmc.log("Invalid start_time '{start_time}' for Red Bull item ID '{id}'".format(**item))
                continue

            if not regexp.match(item.get('end_time', '')):
                xbmc.log("Invalid start_time '{end_time}' for Red Bull item ID '{id}'".format(**item))
                continue

            epg['redbulltv'].append(dict(
                start=item.get('start_time'),
                stop=item.get('end_time'),
                title=item.get('title'),
                description=item.get('long_description'),
                subtitle=item.get('subheading'),
                genre='Sport',
                image=self.get_image_url(item.get('id'), item.get('resources') or [], 'landscape'),
                stream=url_for('play_uid', uid=item.get('id'))
            ))
        from datetime import datetime, timedelta
        start = datetime.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
        for uid, title in self.get_live_channels():
            channel = self._iptv_id(uid)
            if epg.get(channel):
                continue
            epg[channel].append(dict(
                start=start.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                stop=(start + timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                title='World of Red Bull' if uid == 'linear-borb' else title,
                description='Red Bull TV\'s 24/7 {title} channel. Red Bull does not publish its schedule.'.format(
                    title='World of Red Bull' if uid == 'linear-borb' else title),
                genre='Sport',
                stream=url_for('play_uid', uid=uid),
            ))
        return epg

    def get_image_url(self, element_id, resources, element_type, width=1024, quality=70):
        if element_type == 'fanart':
            if 'rbtv_background_landscape' in resources:
                image_type = 'rbtv_background_landscape'
            else:
                return None
        elif element_type == 'landscape':
            if 'rbtv_cover_art_landscape' in resources:
                image_type = 'rbtv_cover_art_landscape'
            elif 'rbtv_display_art_landscape' in resources:
                image_type = 'rbtv_display_art_landscape'
            elif 'rbtv_background_landscape' in resources:
                image_type = 'rbtv_background_landscape'
            else:
                return None
        elif element_type == 'banner':
            if 'rbtv_cover_art_banner' in resources:
                image_type = 'rbtv_cover_art_banner'
            elif 'rbtv_display_art_banner' in resources:
                image_type = 'rbtv_display_art_banner'
            else:
                return None
        elif element_type == 'poster':
            if 'rbtv_cover_art_portrait' in resources:
                image_type = 'rbtv_cover_art_portrait'
            elif 'rbtv_display_art_portrait' in resources:
                image_type = 'rbtv_display_art_portrait'
            else:
                return None
        else:
            return None

        return '{base}/{id}/{type}/im:i:w_{width},q_{quality}'.format(base=self.REDBULL_RESOURCES, id=element_id, type=image_type, width=width, quality=quality)

    def get_content(self, url=None, page=1, limit=20):
        return self.get_json(url + ('?', '&')['?' in url] + 'limit=' + str(limit) + '&offset=' + str((page - 1) * limit), use_token=True)
