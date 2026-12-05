"""API-level ordering tests for same-name admin operations (no lifespan needed).

Only the admin routes are exercised, so the resolver's UDP client is never
started; the authoritative admin client is replaced by a fake with controllable
latency.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.proxy.locks import DomainLocks
from app.proxy.resolver import Resolver
from app.proxy.main import app


class SlowFakeAdmin:
    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.revokes: list[str] = []
        self.upserts: list[str] = []

    async def revoke_domain(self, name, revocation_id=None,
                            target_listing_gen=None, notify=True):
        await asyncio.sleep(self.delay)
        self.revokes.append(name)
        return {"ok": True, "domain": name, "revoked": True,
                "addresses": [], "revocation_id": revocation_id,
                "target_listing_gen": target_listing_gen,
                "webhook": {"delivered": False, "reason": "fake"}}

    async def upsert_domain(self, name, addresses, ttl, delay=None):
        await asyncio.sleep(self.delay)
        self.upserts.append(name)
        return {"ok": True, "domain": name}


@pytest.fixture
def race_app():
    app.state.resolver = Resolver("127.0.0.1", 1)  # UDP client not started
    app.state.locks = DomainLocks(wait_seconds=1.0)
    app.state.admin = SlowFakeAdmin()
    return app


async def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_same_name_ops_are_ordered_and_other_domains_are_not(race_app):
    race_app.state.admin.delay = 0.5
    # Pre-cache the other domain so its query is an instant cache hit (no UDP
    # client is started in this test).
    race_app.state.resolver.cache.put("other.local", ["10.0.0.2"], ttl=60)
    async with await _client(race_app) as client:
        revoke_task = asyncio.create_task(client.post("/admin/revoke/same.local"))
        await asyncio.sleep(0.05)  # let the revoke acquire the domain lock

        async def timed_upsert():
            t0 = time.monotonic()
            r = await client.put(
                "/admin/auth/domains/same.local",
                json={"addresses": ["10.0.0.1"], "ttl": 60},
            )
            return time.monotonic() - t0, r

        async def timed_other_upsert():
            t0 = time.monotonic()
            r = await client.put(
                "/admin/auth/domains/other.local",
                json={"addresses": ["10.0.0.2"], "ttl": 60},
            )
            return time.monotonic() - t0, r

        async def timed_other_query():
            t0 = time.monotonic()
            r = await client.get("/v1/a/other.local", params={"timeout": 2})
            return time.monotonic() - t0, r

        # Launch all three; only the same-name upsert should wait for the revoke's
        # own upstream latency (another 0.5s).  The other-name operations should
        # finish in their own 0.5s fake latency only.
        (wait_same, same_resp), (other_up, _), (other_q, _) = await asyncio.gather(
            timed_upsert(), timed_other_upsert(), timed_other_query()
        )
        await revoke_task

    assert same_resp.status_code == 200
    assert wait_same >= 0.9, f"same-name re-list should wait, took {wait_same:.3f}s"
    assert other_up < 0.75, f"other domain upsert must not wait, took {other_up:.3f}s"
    assert other_q < 0.75, f"other domain query must not wait, took {other_q:.3f}s"


async def test_lock_wait_is_bounded(race_app):
    race_app.state.admin.delay = 0.0
    locks: DomainLocks = race_app.state.locks
    holder = locks.guard("held.local")
    await holder.__aenter__()  # the test itself holds the lock

    async def try_acquire():
        t0 = time.monotonic()
        async with locks.guard("held.local") as acquired:
            return time.monotonic() - t0, acquired

    waited, acquired = await try_acquire()
    # Bounded by wait_seconds (1.0) rather than blocking forever.
    assert acquired is False
    assert 0.8 <= waited < 1.5, f"waited {waited:.3f}s"
    await holder.__aexit__(None, None, None)
