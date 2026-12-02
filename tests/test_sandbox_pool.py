import asyncio
from types import SimpleNamespace

import pytest

from avatar.core.resource_budget import SandboxBudget
from avatar.sandbox.pool import SandboxWarmPool


class Runtime:
    def __init__(self):
        self.created = []
        self.claimed = []
        self.destroyed = []
        self.pressure = False
        self.create_gate = asyncio.Event()
        self.create_gate.set()
        self.claim_gate = asyncio.Event()
        self.claim_gate.set()
        self.destroy_gate = asyncio.Event()
        self.destroy_gate.set()

    async def create(self, policy, ttl, user, run):
        box = object()
        self.created.append((box, policy, ttl, user, run))
        await self.create_gate.wait()
        return box

    async def claim(self, box, user, run, ttl):
        self.claimed.append((box, user, run))
        await self.claim_gate.wait()

    async def destroy(self, box):
        await self.destroy_gate.wait()
        self.destroyed.append(box)

    def pool(self, *, minimum=1, maximum=2, ttl=60, window=300):
        settings = SimpleNamespace(sandbox_pool_enabled=True, sandbox_pool_min_warm=minimum,
                                   sandbox_pool_max_warm=maximum, sandbox_pool_idle_ttl=ttl,
                                   sandbox_pool_scale_window=window, sandbox_ready_timeout=2)
        return SandboxWarmPool(settings, SandboxBudget(), create=self.create, claim=self.claim,
                               destroy=self.destroy, pressure=lambda: self.pressure)


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.005)


def test_claim_is_one_use_and_reaping_does_not_block():
    async def check():
        runtime = Runtime()
        pool = runtime.pool()
        policy = SandboxBudget()
        await pool.start()
        try:
            await until(lambda: pool.ready)
            runtime.destroy_gate.clear()
            first = await pool.acquire('a', '1', policy, 120)
            pool.discard(first)
            pool.discard(first)
            other = await pool.acquire('b', '2', policy, 120)
            assert first is not other and runtime.claimed[0] == (first, 'a', '1')
            assert not runtime.destroyed
            pool.discard(other)
            assert pool.hits >= 1
        finally:
            runtime.destroy_gate.set()
            await pool.aclose()
        assert sorted(map(id, runtime.destroyed)) == sorted(id(item[0]) for item in runtime.created)
    asyncio.run(check())


def test_pool_replaces_policy_and_rejects_stale_refills():
    async def check():
        runtime = Runtime()
        runtime.create_gate.clear()
        pool = runtime.pool()
        old = SandboxBudget()
        new = SandboxBudget(memory_mib=768)
        await pool.start()
        try:
            await until(lambda: runtime.created)
            pool.configure(new)
            runtime.create_gate.set()
            await until(lambda: pool.ready)
            assert runtime.created[0][1] == old
            box = await pool.acquire('a', 'one', new, 60)
            assert box is not runtime.created[0][0]
            assert next(x[1] for x in runtime.created if x[0] is box) == new
            await until(lambda: runtime.created[0][0] in runtime.destroyed)
            pool.discard(box)
            await until(lambda: pool.ready)
            previous = len(runtime.created)
            pool.configure(new.model_copy(update={'per_user': 4}))
            assert pool.ready and len(runtime.created) == previous
            runtime.pressure = True
            await until(lambda: not pool.ready)
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_cancelled_cold_create_and_hot_claim_are_reaped_on_close():
    async def check():
        for hot in (False, True):
            runtime = Runtime()
            pool = runtime.pool(minimum=int(hot), maximum=int(hot))
            await pool.start()
            if hot:
                await until(lambda: pool.ready)
                runtime.claim_gate.clear()
            else:
                runtime.create_gate.clear()
            task = asyncio.create_task(pool.acquire('user', 'run', SandboxBudget(), 120))
            await until(lambda: runtime.claimed if hot else runtime.created)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            close = asyncio.create_task(pool.aclose())
            await asyncio.sleep(0)
            runtime.claim_gate.set()
            runtime.create_gate.set()
            await asyncio.wait_for(close, 3)
            assert sorted(map(id, runtime.destroyed)) == sorted(id(x[0]) for x in runtime.created)
    asyncio.run(check())


def test_expiry_and_pressure_recover_without_new_requests():
    async def check():
        runtime = Runtime()
        runtime.pressure = True
        pool = runtime.pool(ttl=.08)
        await pool.start()
        try:
            await asyncio.sleep(.02)
            assert not runtime.created
            runtime.pressure = False
            await until(lambda: len(runtime.created) >= 2)
            await until(lambda: runtime.created[0][0] in runtime.destroyed)
        finally:
            await pool.aclose()
    asyncio.run(check())

def test_evicted_ready_box_falls_back_cold_once_and_recovers():
    async def check():
        runtime = Runtime()
        pool = runtime.pool()
        class Gone(Exception):
            status_code = 404

        async def evicted(box, user, run, ttl):
            raise Gone()

        pool.claim = evicted
        await pool.start()
        try:
            await until(lambda: pool.ready)
            first = pool.ready[0].box
            box = await pool.acquire('u', 'r', SandboxBudget(), 120)
            assert box is not first
            assert next(row[3:] for row in runtime.created if row[0] is box) == ('u', 'r')
            assert (pool.hits, pool.misses) == (0, 1)
            pool.discard(box)
        finally:
            await pool.aclose()
        assert first in runtime.destroyed
    asyncio.run(check())

def test_ready_expiry_uses_start_time_across_out_of_order_guards(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        runtime = Runtime()
        clock = [100.]
        monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
        pool = runtime.pool(minimum=2, maximum=2, ttl=10)
        gates = [asyncio.Event(), asyncio.Event()]

        async def create(policy, ttl, user, run):
            box = await runtime.create(policy, ttl, user, run)
            i = len(runtime.created) - 1
            if i < 2:
                clock[0] = 105.
                await gates[i].wait()
            return box

        pool.create = create
        await pool.start()
        try:
            await until(lambda: len(runtime.created) == 2)
            first, second = [x[0] for x in runtime.created]
            gates[1].set()
            await until(lambda: len(pool.ready) == 1)
            gates[0].set()
            await until(lambda: len(pool.ready) == 2)
            clock[0] = 111.
            pool._expire(clock[0])
            assert [x.box for x in pool.ready] == [second]
            assert await pool.acquire('u', 'r', SandboxBudget(), 60) is second
            await until(lambda: first in runtime.destroyed)
            assert first not in [x.box for x in pool.ready]
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_concurrent_shutdown_waiters_can_cancel_without_losing_cleanup():
    async def check():
        runtime = Runtime()
        pool = runtime.pool(minimum=0, maximum=0)
        await pool.start()
        box = await pool.acquire('u', 'r', SandboxBudget(), 120)
        runtime.destroy_gate.clear()
        first = asyncio.create_task(pool.aclose())
        second = asyncio.create_task(pool.aclose())
        await until(lambda: pool.closed)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        runtime.destroy_gate.set()
        await second
        await pool.aclose()
        assert runtime.destroyed == [box] and not pool.leases
    asyncio.run(check())


def test_optional_refill_yields_to_hit_but_cold_miss_wakes_it():
    async def check():
        runtime = Runtime()
        pool = runtime.pool(minimum=1, maximum=1)
        await pool.start()
        try:
            await until(lambda: pool.ready)
            first = await pool.acquire('a', '1', SandboxBudget(), 60)
            await asyncio.sleep(.02)
            assert len(runtime.created) == 1
            cold = await pool.acquire('b', '2', SandboxBudget(), 60)
            await asyncio.wait_for(until(lambda: pool.ready), .3)
            assert pool.misses == 1
            second = await pool.acquire('c', '3', SandboxBudget(), 60)
            await until(lambda: pool.ready)
            assert {first, cold, second} == set(pool.leases.values())
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_only_completed_leases_can_wait_briefly_for_reaping(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        monkeypatch.setattr(module, 'SUCCESS_REAP_GRACE', .08)
        runtime = Runtime()
        pool = runtime.pool(minimum=2, maximum=2)
        budget = SandboxBudget()
        await pool.start()
        try:
            await until(lambda: len(pool.ready) == 2)
            a = await pool.acquire('a', '1', budget, 60)
            pool.discard(a, completed=True)
            assert a not in pool.leases.values() and a not in runtime.destroyed
            b = await pool.acquire('b', '2', budget, 60)
            assert a is not b
            pool.discard(b, completed=True)
            await until(lambda: a in runtime.destroyed and b in runtime.destroyed)
            c = await pool.acquire('c', '3', budget, 60)
            pool.discard(c, completed=True)
            await until(lambda: c in runtime.destroyed)
            urgent = await pool.acquire('d', '4', budget, 60)
            runtime.pressure = True
            pool.discard(urgent, completed=True)
            await asyncio.sleep(0)
            assert urgent in runtime.destroyed
        finally:
            await pool.aclose()
        assert all(runtime.destroyed.count(x[0]) == 1 for x in runtime.created)
    asyncio.run(check())
