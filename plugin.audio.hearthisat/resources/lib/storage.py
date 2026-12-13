# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 hearthis.at
"""Small files in the add-on's profile folder: a response cache and the search history."""
import hashlib
import json
import os
import tempfile
import time


def _write_json(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    # A temporary file of its own per write: two add-on calls writing the same entry at once must not share one
    handle, temp = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + '.', suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(data, stream)
        os.replace(temp, path)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise


def _read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except (IOError, OSError, ValueError):
        return None


class FileCache(object):
    """API responses keyed by URL, one JSON file each, valid for a few minutes."""

    def __init__(self, directory, clock=time.time):
        self.directory = directory
        self._clock = clock

    def _path(self, key):
        name = hashlib.sha1(key.encode('utf-8')).hexdigest()
        return os.path.join(self.directory, name + '.json')

    def get(self, key, ttl):
        path = self._path(key)
        try:
            age = self._clock() - os.path.getmtime(path)
        except OSError:
            return None
        if age < 0 or age > ttl:
            return None
        return _read_json(path)

    def set(self, key, value):
        try:
            _write_json(self._path(key), value)
        except (IOError, OSError):
            pass

    def prune(self, max_age):
        """Delete entries older than max_age seconds (and leftovers of interrupted writes)."""
        now = self._clock()
        for name in self._names():
            path = os.path.join(self.directory, name)
            try:
                if now - os.path.getmtime(path) > max_age:
                    os.remove(path)
            except OSError:
                pass

    def clear(self):
        for name in self._names():
            try:
                os.remove(os.path.join(self.directory, name))
            except OSError:
                pass

    def _names(self):
        try:
            names = os.listdir(self.directory)
        except OSError:
            return []
        return [name for name in names if name.endswith('.json') or name.endswith('.tmp')]


class SearchHistory(object):
    """The last searches, newest first: [{"type": "tracks", "query": "techno"}, ...]."""

    KINDS = ('tracks', 'user', 'playlists')

    def __init__(self, path):
        self.path = path

    def load(self):
        data = _read_json(self.path)
        if not isinstance(data, list):
            return []
        return [entry for entry in data
                if isinstance(entry, dict) and entry.get('type') in self.KINDS and entry.get('query')]

    def add(self, kind, query, limit):
        query = (query or '').strip()
        if not query or kind not in self.KINDS:
            return
        entries = [entry for entry in self.load()
                   if not (entry['type'] == kind and entry['query'].lower() == query.lower())]
        entries.insert(0, {'type': kind, 'query': query})
        self._save(entries[:max(0, limit)])

    def remove(self, kind, query):
        entries = self.load()
        kept = [entry for entry in entries if not (entry['type'] == kind and entry['query'] == query)]
        if len(kept) != len(entries):
            self._save(kept)

    def trim(self, limit):
        entries = self.load()
        if len(entries) > limit:
            self._save(entries[:max(0, limit)])

    def clear(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def _save(self, entries):
        try:
            _write_json(self.path, entries)
        except (IOError, OSError):
            pass
