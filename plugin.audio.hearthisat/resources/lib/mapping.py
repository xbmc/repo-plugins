# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 hearthis.at
"""Turn API objects into plain dicts the Kodi layer renders. No Kodi imports."""
import math

from resources.lib.api import SET_PAGE_SIZE


def _text(value):
    if value is None:
        return ''
    return str(value).strip()


def _int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _first(source, *keys):
    for key in keys:
        value = _text(source.get(key))
        if value:
            return value
    return ''


def _absolute_url(url):
    return url if url.startswith('https://') or url.startswith('http://') else ''


def track_item(track, hide_ai=False):
    """A playable sound, or None when it cannot be played without an account."""
    if not isinstance(track, dict):
        return None
    user = track.get('user') if isinstance(track.get('user'), dict) else {}
    author = _text(user.get('permalink'))
    permalink = _text(track.get('permalink'))
    if not author or not permalink:
        return None
    # Fans-only sounds play a short preview to anyone else: leave them out.
    if _int(track.get('fan_exclusive_play')):
        return None
    if hide_ai and _text(track.get('ai_content')) not in ('', 'none'):
        return None
    is_live = bool(track.get('is_live'))
    stream_url = _absolute_url(_text(track.get('stream_url')))
    if is_live and not stream_url:
        return None
    release = _first(track, 'release_date', 'created_at')
    return {
        'id': _text(track.get('id')),
        'author': author,
        'permalink': permalink,
        'title': _text(track.get('title')) or permalink,
        'artist': _text(user.get('username')) or author,
        # A live stream reports a placeholder duration: show none.
        'duration': 0 if is_live else _int(track.get('duration')),
        'genre': _text(track.get('genre')),
        'description': _text(track.get('description')),
        'year': _int(release[:4]) if len(release) >= 4 else 0,
        'date': release[:10],
        'artwork': _absolute_url(_first(track, 'artwork_url_retina', 'artwork_url', 'thumb_hires', 'thumb')),
        'stream_url': stream_url,
        'is_live': is_live,
        'web_url': _text(track.get('permalink_url')),
    }


def track_items(tracks, hide_ai=False):
    """Map a list, keeping order and dropping repeats (the feed can repeat a sound)."""
    items = []
    seen = set()
    for track in tracks or []:
        item = track_item(track, hide_ai)
        if item is None:
            continue
        key = item['id'] or (item['author'] + '/' + item['permalink'])
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    return items


def user_item(user):
    if not isinstance(user, dict):
        return None
    permalink = _text(user.get('permalink'))
    if not permalink:
        return None
    counts = user.get('counts') if isinstance(user.get('counts'), dict) else {}
    return {
        'permalink': permalink,
        'name': _text(user.get('username')) or permalink,
        'description': _text(user.get('description')),
        'avatar': _absolute_url(_first(user, 'avatar_url_retina', 'avatar_url', 'thumb_url')),
        'background': _absolute_url(_first(user, '720p_url')),
        'tracks': _int(counts.get('tracks', user.get('track_count'))),
        'sets': _int(counts.get('playlists', user.get('playlist_count'))),
        'followers': _int(counts.get('followers', user.get('followers_count'))),
    }


def set_item(playlist):
    if not isinstance(playlist, dict):
        return None
    permalink = _text(playlist.get('permalink'))
    if not permalink or _text(playlist.get('privat')) == '1':
        return None
    user = playlist.get('user') if isinstance(playlist.get('user'), dict) else {}
    counts = playlist.get('counts') if isinstance(playlist.get('counts'), dict) else {}
    tracks = counts.get('tracks', playlist.get('track_count'))
    # An empty set would open an empty folder; a set without a count is kept.
    if tracks is not None and _int(tracks) <= 0:
        return None
    return {
        'permalink': permalink,
        'title': _text(playlist.get('title')) or permalink,
        'artist': _text(user.get('username')),
        'author': _text(user.get('permalink')),
        'description': _text(playlist.get('description')),
        'artwork': _absolute_url(_first(playlist, 'artwork_url_retina', 'artwork_url', 'thumb')),
        'tracks': _int(tracks),
    }


def genre_item(genre):
    if not isinstance(genre, dict):
        return None
    genre_id = _text(genre.get('id'))
    if not genre_id:
        return None
    return {'id': genre_id, 'name': _text(genre.get('name')) or genre_id}


def items(mapper, objects):
    return [item for item in (mapper(obj) for obj in objects or []) if item is not None]


def has_next_page(raw):
    """Whether to offer a next page.

    The feed returns more or fewer entries than count (featured sounds are
    mixed in, gone sounds are left out), so the length of a page says nothing
    about the end. Only an empty page does.
    """
    return bool(raw)


def set_page_count(track_count):
    """Pages of a set at SET_PAGE_SIZE per page; 0 when the size is unknown."""
    track_count = _int(track_count)
    if track_count <= 0:
        return 0
    return int(math.ceil(track_count / float(SET_PAGE_SIZE)))


def set_has_next_page(raw, page, track_count):
    pages = set_page_count(track_count)
    if pages:
        return page < pages
    return bool(raw)


def resolve_stream(cast, fallback_url):
    """Pick the URL Kodi plays.

    The cast endpoint gives a signed MP3 URL that counts the play once. Without
    it (fans-only, old hosts, an API error) the sound's own stream_url is used.
    A sound the cast endpoint reports missing (removed, private) is not played.
    """
    cast = cast if isinstance(cast, dict) else {}
    url = _text(cast.get('url'))
    if cast.get('castable') and url.startswith('https://'):
        return url
    if _text(cast.get('status')) == 'missing':
        return ''
    return _absolute_url(_text(fallback_url))
