"""Small in-process cache for stable repository resources.

Labels, milestones and workflow definitions are read frequently and mutate
rarely compared with issue/project-item state. This cache avoids repeated
network calls during interactive MCP sessions while remaining conservative:
entries are credential-scoped, short-lived, and explicitly invalidated by the
mutation tools in this repository.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from core.config import get_settings

T = TypeVar("T")

_ENTRIES: dict[tuple[str, str, str], tuple[float, Any]] = {}
_LOCKS: dict[tuple[str, str, str], asyncio.Lock] = {}
_GUARD = asyncio.Lock()


def credential_fingerprint(token: str) -> str:
    """Return a secret-free cache key fragment for a credential."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def cache_key(kind: str, target: str, token: str, discriminator: str = "") -> tuple[str, str, str]:
    """Build a process-local key that cannot leak credentials or targets."""
    identity = hashlib.sha256(f"{target}\0{discriminator}".encode("utf-8")).hexdigest()
    return (kind, credential_fingerprint(token), identity)


def _evict_lru_if_needed() -> None:
    """Bound cache memory by evicting the oldest entries."""
    max_entries = get_settings().resource_cache_max_entries
    while len(_ENTRIES) >= max_entries and _ENTRIES:
        oldest = min(_ENTRIES, key=lambda key: _ENTRIES[key][0])
        _ENTRIES.pop(oldest, None)
        lock = _LOCKS.get(oldest)
        if lock is not None and not lock.locked():
            _LOCKS.pop(oldest, None)


def _evict_unlocked_locks() -> None:
    """Keep the lock table bounded; in-flight locks remain live transiently."""
    max_entries = get_settings().resource_cache_max_entries
    while len(_LOCKS) > max_entries:
        candidate = next(
            (key for key, lock in _LOCKS.items() if not lock.locked()),
            None,
        )
        if candidate is None:
            break
        _LOCKS.pop(candidate, None)


async def get_or_load(
    key: tuple[str, str, str],
    *,
    ttl_seconds: float,
    loader: Callable[[], Awaitable[T]],
) -> tuple[T, bool]:
    """Return a cached value or load it once per key.

    The boolean is ``True`` when the returned value came from cache. Locks are
    per key, so different repositories/resources can refresh concurrently
    without duplicating simultaneous refreshes of the same resource.
    """
    now = time.monotonic()
    entry = _ENTRIES.get(key)
    if entry is not None and now - entry[0] < ttl_seconds:
        return entry[1], True

    async with _GUARD:
        lock = _LOCKS.setdefault(key, asyncio.Lock())
        _evict_unlocked_locks()
        if _LOCKS.get(key) is not lock:
            _LOCKS[key] = lock
    async with lock:
        now = time.monotonic()
        entry = _ENTRIES.get(key)
        if entry is not None and now - entry[0] < ttl_seconds:
            return entry[1], True
        value = await loader()
        async with _GUARD:
            _evict_lru_if_needed()
            _ENTRIES[key] = (time.monotonic(), value)
        return value, False


def invalidate(kind: str | None = None, target: str | None = None) -> None:
    """Invalidate entries by resource kind and/or target text.

    Targets are hashed into cache keys, so exact target-aware invalidation is
    not possible without retaining sensitive target text. The cache is small;
    clearing a resource kind after a mutation is cheap and safer than stale
    reads. The ``target`` argument is accepted for forward-compatible callers.
    """
    del target  # kind-wide invalidation is intentionally conservative today
    for key in list(_ENTRIES):
        if kind is None or key[0] == kind:
            _ENTRIES.pop(key, None)
    for key, lock in list(_LOCKS.items()):
        if (kind is None or key[0] == kind) and not lock.locked():
            _LOCKS.pop(key, None)


def clear() -> None:
    """Clear all resource cache entries (used by tests)."""
    _ENTRIES.clear()
    _LOCKS.clear()


async def scoped_key(factory: Any, kind: str, target: str, discriminator: str = "") -> tuple[str, str, str] | None:
    """Build a credential-scoped key, returning None for injected fake transports."""
    try:
        token = await factory.token()
    except (Exception, SystemExit):  # noqa: BLE001 - injected transports need no credential
        return None
    return cache_key(kind, target, token, discriminator)


__all__ = ["cache_key", "clear", "credential_fingerprint", "get_or_load", "invalidate", "scoped_key"]
