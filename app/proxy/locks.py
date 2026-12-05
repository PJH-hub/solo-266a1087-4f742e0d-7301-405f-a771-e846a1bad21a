"""Per-domain async locks used to serialize same-name admin operations.

Queries and operations on *other* names never touch these locks, so they keep
running at full speed while a single name is being reconciled between the proxy
and the authoritative server.  Waiting is deliberately short: if a same-name
operation cannot get the lock within ``LOCK_WAIT_SECONDS`` it proceeds anyway
(the local mutations are synchronous and the revocation path is idempotent), so
a notification arriving *during* an in-flight admin call can never deadlock.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from .validation import normalize_domain

#: How long a same-name admin operation waits for another one to finish.
LOCK_WAIT_SECONDS = 1.0


class DomainLocks:
    def __init__(self, wait_seconds: float = LOCK_WAIT_SECONDS) -> None:
        self.wait_seconds = float(wait_seconds)
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, domain: str) -> asyncio.Lock:
        key = normalize_domain(domain)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @asynccontextmanager
    async def guard(self, domain: str) -> AsyncIterator[bool]:
        """Yield ``True`` if the lock was acquired, ``False`` if it timed out.

        The caller may proceed either way; the boolean merely reports whether
        it had exclusive ordering.
        """
        lock = self._lock_for(domain)
        acquired = False
        try:
            await asyncio.wait_for(lock.acquire(), self.wait_seconds)
            acquired = True
        except TimeoutError:
            pass
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()

    def guard_nowait(self, domain: str):
        """Return an already-resolved guard helper for notification paths."""
        return self.guard(domain)
