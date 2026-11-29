"""R10 — DO NOT REDO WORK THAT WAS ALREADY DONE. Nesting is deterministic: the same cut list and options always give the
same layout. A small LRU + TTL cache returns the stored layout without taking a worker slot at all, which is what
absorbs the
common honest pattern (the same person clicking again, an export reopened) and takes the easiest lever away from a flood
that repeats one request.

Keyed by a hash of the CONTENT (never of who asked), per process, bounded in entries and age. Sharing across users
is safe:
the answer depends only on what was submitted, and finding someone else's entry needs their exact design.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any


class ResultCache:
    def __init__(self, max_entries: int = 64, ttl_s: float = 600.0) -> None:
        self.max_entries, self.ttl_s = max(0, max_entries), ttl_s
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = self.misses = 0

    @staticmethod
    def key(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()

    def get(self, key: str) -> Any | None:
        entry = self._items.get(key)
        if entry is None or entry[0] < time.monotonic():
            self._items.pop(key, None)
            self.misses += 1
            return None
        self._items.move_to_end(key)
        self.hits += 1
        return entry[1]

    def put(self, key: str, value: Any) -> None:
        if not self.max_entries:
            return
        self._items[key] = (time.monotonic() + self.ttl_s, value)
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)
