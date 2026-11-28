"""In-process utilities: a thread-safe TTL/LRU cache and a token-bucket rate limiter.

No external services. Shows locking, OrderedDict eviction, time-based expiry and a
memoising decorator. Indexing fixture only.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from functools import wraps
from typing import Any


class TTLCache:
    """Least-recently-used cache whose entries also expire after `ttl_seconds`."""

    def __init__(self, max_items: int = 1024, ttl_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic):
        if max_items < 1 or ttl_seconds <= 0:
            raise ValueError("max_items must be >= 1 and ttl_seconds > 0")
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._items: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable, default: Any = None) -> Any:
        """Return a fresh value and mark it recently used; expired entries count as misses."""
        with self._lock:
            entry = self._items.get(key)
            if entry is None or entry[0] <= self.clock():
                self._items.pop(key, None)
                self.misses += 1
                return default
            self._items.move_to_end(key)
            self.hits += 1
            return entry[1]

    def set(self, key: Hashable, value: Any) -> None:
        """Insert or replace a value, evicting the least-recently-used entry when full."""
        with self._lock:
            self._items[key] = (self.clock() + self.ttl_seconds, value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)


def cached(cache: TTLCache):
    """Decorator that memoises a function's result in `cache`, keyed by its positional arguments."""

    def decorate(func):
        @wraps(func)
        def wrapper(*args):
            key = (func.__qualname__, args)
            sentinel = object()
            value = cache.get(key, sentinel)
            if value is sentinel:
                value = func(*args)
                cache.set(key, value)
            return value

        return wrapper

    return decorate


class TokenBucket:
    """Allow bursts up to `capacity` requests, refilling at `rate_per_second`."""

    def __init__(self, capacity: int, rate_per_second: float, clock: Callable[[], float] = time.monotonic):
        self.capacity = capacity
        self.rate = rate_per_second
        self.clock = clock
        self.tokens = float(capacity)
        self.updated = clock()
        self._lock = threading.Lock()

    def try_acquire(self, cost: float = 1.0) -> bool:
        """Take `cost` tokens if available; never blocks. Returns False when rate limited."""
        if cost > self.capacity:
            raise ValueError("cost exceeds bucket capacity and could never succeed")
        with self._lock:
            now = self.clock()
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
            self.updated = now
            if self.tokens < cost:
                return False
            self.tokens -= cost
            return True
