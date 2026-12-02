"""Bounded pooling helpers for credential-scoped HTTP clients."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any

import httpx

from core.config import get_settings

PoolKey = tuple[asyncio.AbstractEventLoop, str, float]
ClientPool = OrderedDict[PoolKey, httpx.AsyncClient]
StampKey = tuple[int, PoolKey]
_LAST_USED: dict[StampKey, float] = {}
_IN_FLIGHT: dict[StampKey, int] = {}


def _timestamp_key(pool: ClientPool, key: PoolKey) -> StampKey:
    return (id(pool), key)


def _close_on_loop(client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop) -> None:
    """Close a pooled client on its owning loop without blocking callers."""
    if loop.is_closed():
        return

    def schedule_close() -> None:
        close = getattr(client, "aclose", None)
        if close is not None:
            asyncio.create_task(close())

    try:
        loop.call_soon_threadsafe(schedule_close)
    except RuntimeError:
        pass


def _evict(pool: ClientPool, key: PoolKey, client: httpx.AsyncClient) -> None:
    pool.pop(key, None)
    stamp = _timestamp_key(pool, key)
    _LAST_USED.pop(stamp, None)
    _IN_FLIGHT.pop(stamp, None)
    _close_on_loop(client, key[0])


def _trim_idle_excess(pool: ClientPool) -> None:
    """Evict idle LRU entries until the pool is back within its configured cap."""
    max_entries = get_settings().http_client_pool_max_entries
    while len(pool) > max_entries:
        candidate = next(
            (
                key
                for key in pool
                if _IN_FLIGHT.get(_timestamp_key(pool, key), 0) == 0
            ),
            None,
        )
        if candidate is None:
            break
        _evict(pool, candidate, pool[candidate])


def pooled_async_client(
    pool: ClientPool,
    key: PoolKey,
    *,
    timeout: float,
    base_url: str | None = None,
) -> httpx.AsyncClient:
    """Acquire a bounded LRU/idle-TTL pooled client for ``key``.

    Every acquisition must be paired with ``release_pooled_client``. In-flight
    entries are skipped during eviction so closing a pooled client cannot race
    an active request. The caller owns the pool instance and must serialize
    access with its own lock; GraphQL and REST transports retain separate pools
    while sharing identical eviction semantics.
    """
    settings = get_settings()
    now = time.monotonic()
    for cached_key, cached_client in list(pool.items()):
        cached_loop = cached_key[0]
        stamp = _timestamp_key(pool, cached_key)
        in_flight = _IN_FLIGHT.get(stamp, 0) > 0
        last_used = _LAST_USED.get(stamp, now)
        stale = now - last_used > settings.http_client_idle_ttl_seconds
        if cached_loop.is_closed() or cached_client.is_closed or (stale and not in_flight):
            _evict(pool, cached_key, cached_client)

    stamp = _timestamp_key(pool, key)
    client = pool.get(key)
    if client is not None:
        pool.move_to_end(key)
        _LAST_USED[stamp] = now
        _IN_FLIGHT[stamp] = _IN_FLIGHT.get(stamp, 0) + 1
        return client

    while len(pool) >= settings.http_client_pool_max_entries:
        evicted_key = next(
            (
                candidate
                for candidate in pool
                if _IN_FLIGHT.get(_timestamp_key(pool, candidate), 0) == 0
            ),
            None,
        )
        if evicted_key is None:
            # All entries are active. Exceeding the idle pool bound transiently
            # is safer than closing a client underneath an in-flight request.
            break
        _evict(pool, evicted_key, pool[evicted_key])

    options: dict[str, Any] = {
        "timeout": timeout,
        "limits": httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30.0,
        ),
        "follow_redirects": False,
    }
    if base_url is not None:
        options["base_url"] = base_url
    client = httpx.AsyncClient(**options)
    pool[key] = client
    _LAST_USED[stamp] = now
    _IN_FLIGHT[stamp] = 1
    return client


def release_pooled_client(pool: ClientPool, key: PoolKey) -> None:
    """Release one acquisition previously returned by ``pooled_async_client``."""
    stamp = _timestamp_key(pool, key)
    count = _IN_FLIGHT.get(stamp, 0)
    if count <= 1:
        _IN_FLIGHT.pop(stamp, None)
    else:
        _IN_FLIGHT[stamp] = count - 1
    _LAST_USED[stamp] = time.monotonic()
    if key in pool:
        pool.move_to_end(key)
    _trim_idle_excess(pool)


def clear_last_used(pool: ClientPool) -> None:
    """Drop bookkeeping for keys no longer present in ``pool`` (test helper)."""
    live = set(pool)
    pool_id = id(pool)
    for stamp_key in list(_LAST_USED):
        if stamp_key[0] == pool_id and stamp_key[1] not in live:
            _LAST_USED.pop(stamp_key, None)
    for stamp_key in list(_IN_FLIGHT):
        if stamp_key[0] == pool_id and stamp_key[1] not in live:
            _IN_FLIGHT.pop(stamp_key, None)


__all__ = [
    "ClientPool",
    "PoolKey",
    "clear_last_used",
    "pooled_async_client",
    "release_pooled_client",
]
