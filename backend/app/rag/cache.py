"""进程内检索结果 LRU 缓存（带 TTL 与租户级失效）。

只缓存完整的 ``RetrievalOutcome``，不缓存向量或伪造分数。默认在 ``ENV=test``
下禁用，避免测试事务回滚后读到上一用例的缓存结果。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable


class SearchCache:
    def __init__(
        self,
        *,
        max_size: int = 256,
        ttl_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_size = max(0, int(max_size))
        self.ttl_s = float(ttl_s)
        self._clock = clock
        self._items: OrderedDict[tuple[str, str, int], tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str, int]) -> Any | None:
        if self.max_size <= 0 or self.ttl_s <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return copy.deepcopy(value)

    def set(self, key: tuple[str, str, int], value: Any) -> None:
        if self.max_size <= 0 or self.ttl_s <= 0:
            return
        expires_at = self._clock() + self.ttl_s
        with self._lock:
            self._items[key] = (expires_at, copy.deepcopy(value))
            self._items.move_to_end(key)
            while len(self._items) > self.max_size:
                self._items.popitem(last=False)

    def invalidate(self, tenant_id: uuid.UUID | None = None) -> int:
        with self._lock:
            if tenant_id is None:
                removed = len(self._items)
                self._items.clear()
                return removed
            prefix = str(tenant_id)
            keys = [key for key in self._items if key[0] == prefix]
            for key in keys:
                self._items.pop(key, None)
            return len(keys)

    def clear(self) -> None:
        self.invalidate(None)


_search_cache = SearchCache()


def get_search_cache() -> SearchCache:
    return _search_cache


def configure_search_cache(*, max_size: int, ttl_s: float) -> SearchCache:
    """按配置初始化/更新进程内缓存；配置变更时清空旧条目避免口径混用。"""
    global _search_cache
    if (
        _search_cache.max_size != max(0, int(max_size))
        or _search_cache.ttl_s != float(ttl_s)
    ):
        _search_cache = SearchCache(max_size=max_size, ttl_s=ttl_s)
    return _search_cache


def invalidate_search_cache(tenant_id: uuid.UUID | None = None) -> int:
    return _search_cache.invalidate(tenant_id)
