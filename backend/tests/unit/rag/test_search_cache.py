import uuid

from app.rag.cache import SearchCache, get_search_cache, invalidate_search_cache


def test_search_cache_ttl_lru_and_tenant_invalidation():
    now = [100.0]
    cache = SearchCache(max_size=2, ttl_s=10.0, clock=lambda: now[0])
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    key_a1 = (str(tenant_a), "问题一", 5)
    key_a2 = (str(tenant_a), "问题二", 5)
    key_b = (str(tenant_b), "问题一", 5)

    cache.set(key_a1, {"results": [1]})
    cache.set(key_a2, {"results": [2]})
    assert cache.get(key_a1) == {"results": [1]}
    # LRU：访问 a1 后 a2 成为最旧，写入 b 淘汰 a2
    cache.set(key_b, {"results": [3]})
    assert cache.get(key_a2) is None
    assert cache.get(key_a1) == {"results": [1]}
    assert cache.get(key_b) == {"results": [3]}

    # TTL 过期
    now[0] += 11.0
    assert cache.get(key_a1) is None

    cache.set(key_a1, {"results": [4]})
    cache.set(key_b, {"results": [5]})
    assert cache.invalidate(tenant_a) == 1
    assert cache.get(key_a1) is None
    assert cache.get(key_b) == {"results": [5]}


def test_global_cache_invalidation_clears_all():
    cache = get_search_cache()
    cache.clear()
    tenant = uuid.uuid4()
    cache.set((str(tenant), "q", 5), {"results": []})
    invalidate_search_cache()
    assert cache.get((str(tenant), "q", 5)) is None
