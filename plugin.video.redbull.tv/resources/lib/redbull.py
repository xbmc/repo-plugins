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

    # How long a session token is used before asking for a new one. The
    # add-on's interpreter is reused between calls (reuselanguageinvoker), so
    # without this one token would live as long as Kodi does.
    SESSION_TTL = 3600

    def __init__(self):
        self._token, self._token_at = None, 0

    @property
    def token(self):
        import time
        if not self._token or time.time() - self._token_at > self.SESSION_TTL:
            token = self.get_json(self.REDBULL_API + 'session?category=smart_tv&os_family=android',
                                  use_token=False).get('token')
            if not token:
                raise IOError('no session token')
            self._token = token
            self._token_at = time.time()
        return self._token

    # The 24/7 channels (redbull.tv's 'Streaming 24/7' row). The API's own
    # list of them comes back empty, so they are read off redbull.tv's home
    # page; this list is the fallback (as of 2026-11-30). World of Red Bull
    # plays as 'linear-borb', which also has the TV guide.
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
        import re
        try:
            from urllib.request import Request, urlopen
            request = Request('https://www.redbull.tv/en', headers={'User-Agent': 'Mozilla/5.0'})
            page = to_unicode(urlopen(request, timeout=20).read()).replace('\\"', '"')
        except Exception as exc:  # pylint: disable=broad-except
            xbmc.log('Live channels from redbull.tv: {exc}'.format(exc=exc), xbmc.LOGWARNING)
            return list(self.LIVE_CHANNELS)
        found = []
        for match in re.finditer(r'"id":"(rrn:content:video-channels:[0-9a-f-]+)"', page):
            title = re.search(r'"title":"([^"]+)"', page[match.end():match.end() + 6000])
            uid = match.group(1)
            if uid not in [f[0] for f in found] and title:
                found.append((uid, title.group(1)))
        if len(found) < 3:
            return list(self.LIVE_CHANNELS)
        found = [('linear-borb', t) if uid == self.WORLD_OF_RED_BULL else (uid, t) for uid, t in found]
        found.sort(key=lambda c: c[0] != 'linear-borb')
        return found

    def search(self, query, limit=50):
        """The search answer: its collections (Top Results, Videos, Films,
        Shows, Events, athletes), each with its items."""
        from urllib.parse import quote
        return self.get_json(self.REDBULL_API + 'search?q=' + quote(query) + '&limit=' + str(limit) + '&offset=0',
                             use_token=True)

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

    def get_play_url(self, uid):
        return self.REDBULL_STREAMS + uid + '/' + self.token + '/playlist.m3u8'

    def get_collection_url(self, uid):
        return self.REDBULL_API + 'collections/' + uid

    def get_product_url(self, uid):
        return self.REDBULL_API + 'products/' + uid

    def get_search_url(self, query):
        return self.REDBULL_API + 'search?q=' + query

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
        # v3/epg answers 404 since about 2026-12-03 (recon 17-18): Red Bull
        # no longer publishes a schedule for its 24/7 channels (the website's
        # EPG page is now just the channel list; each channel's upnext is
        # empty). Read it if it comes back; otherwise every channel gets a
        # two-day block under its own name, so Kodi's guide is not empty.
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
