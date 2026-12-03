"""Small on-disk cache of decoded pages: one zlib-compressed JSON file per key.

A navigation reads and writes only the page it needs (the previous single JSON file held every
page seen in the last minutes, and was read and rewritten in full each time).
"""
import hashlib
import json
import os
import time
import zlib


class PageCache:
    def __init__(self, directory, ttl_seconds):
        self.directory = directory
        self.ttl = ttl_seconds

    def _path(self, key):
        return os.path.join(self.directory, hashlib.sha1(key.encode()).hexdigest() + ".json.z")

    def get(self, key):
        """The cached value, or None when absent, expired or unreadable."""
        path = self._path(key)
        try:
            if time.time() - os.path.getmtime(path) >= self.ttl:
                return None
            with open(path, "rb") as f:
                return json.loads(zlib.decompress(f.read()))
        except (OSError, ValueError, zlib.error):
            return None

    def put(self, key, value):
        try:
            os.makedirs(self.directory, exist_ok=True)
            path = self._path(key)
            temporary = path + ".tmp"
            with open(temporary, "wb") as f:
                f.write(zlib.compress(json.dumps(value).encode(), 1))
            os.replace(temporary, path)  # never leave a half-written file behind
            self.prune()
        except (OSError, TypeError, ValueError):
            pass  # a cache that cannot be written is only a missed optimisation

    def prune(self):
        now = time.time()
        try:
            names = os.listdir(self.directory)
        except OSError:
            return
        for name in names:
            path = os.path.join(self.directory, name)
            try:
                if now - os.path.getmtime(path) >= self.ttl:
                    os.remove(path)
            except OSError:
                pass
