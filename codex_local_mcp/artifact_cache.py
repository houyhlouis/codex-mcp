"""Process-local LRU of fully verified artifact bytes."""

from collections import OrderedDict
from sys import getsizeof
from threading import Lock


class ArtifactCache:
    def __init__(self, max_bytes=64 * 1024 * 1024, max_entries=128):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key, data):
        # Charge the byte string and its identity, including variable-length locators.
        size = getsizeof(data) + getsizeof(key) + sum(getsizeof(field) for field in key)
        if size > self.max_bytes or not self.max_entries:
            return
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= previous[1]
            while self._entries and (len(self._entries) >= self.max_entries or self._bytes + size > self.max_bytes):
                _, (_, evicted_size) = self._entries.popitem(last=False)
                self._bytes -= evicted_size
            self._entries[key] = (data, size)
            self._bytes += size
