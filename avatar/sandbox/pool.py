"""Blank sandboxes are guarded before admission and consumed exactly once."""
import asyncio
from bisect import insort_right
from collections import deque
from dataclasses import dataclass
import logging
import math
from operator import attrgetter
from time import monotonic

from avatar.sandbox.backend import ImageMismatch, SandboxUnavailable


log = logging.getLogger(__name__)
SUCCESS_REAP_GRACE = 2.


class AsyncSandboxReaper:
    def __init__(self, destroy, changed):
        self.changed = changed
        self.destroy = destroy
        self.queue = deque()
        self.workers = set()
        self.timer = None

    def postpone(self, box):
        if self.workers or self.queue:
            self.enqueue(box)
            return
        self.queue.append(box)
        self.timer = asyncio.get_running_loop().call_later(SUCCESS_REAP_GRACE, self.expedite)

    def enqueue(self, box):
        self.queue.append(box)
        self.expedite()

    def expedite(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
            self.changed.set()
        for _ in range(min(len(self.queue), 4 - len(self.workers))):
            worker = asyncio.create_task(self._drain(), name='avatar-sandbox-reaper')
            self.workers.add(worker)

    async def _drain(self):
        try:
            while self.queue:
                box = self.queue.popleft()
                try:
                    await self.destroy(box)
                except Exception:
                    log.exception('沙箱回收未获确认，等待控制端 TTL 清理')
        finally:
            self.workers.discard(asyncio.current_task())

    async def join(self):
        self.expedite()
        while self.workers:
            await asyncio.gather(*self.workers)


@dataclass(eq=False)
class WarmBox:
    box: object
    fingerprint: str
    expires: float
    refresh_at: float


@dataclass
class Demand:
    bucket: int
    peak: int
    misses: int


class SandboxWarmPool:
    def __init__(self, settings, policy, *, create, claim, destroy, pressure=None):
        self.settings = settings
        self.policy = policy
        self.fingerprint = policy.policy_fingerprint()
        self.create = create
        self.claim = claim
        self.changed = asyncio.Event()
        self.reaper = AsyncSandboxReaper(destroy, self.changed)
        self.pressure = pressure
        self.minimum = settings.sandbox_pool_min_warm
        self.maximum = settings.sandbox_pool_max_warm
        self.ttl = settings.sandbox_pool_idle_ttl
        self.window = settings.sandbox_pool_scale_window
        if (not 0 <= self.minimum <= self.maximum or not math.isfinite(self.ttl) or self.ttl <= 0
                or not math.isfinite(self.window) or self.window <= 0):
            raise ValueError('沙箱预热池的水位或时间配置无效')
        self.bucket_seconds = self.window / 60
        self.demand = deque()
        self.ready = deque()
        self.leases = {}
        self.refills = set()
        self.pending = set()
        self.hits = self.misses = 0
        self.maintainer = self.closing = None
        self.rotation_index = 0
        self.retry_at = 0.
        self.refill_after = 0.
        self.failures = 0
        self.closed = False

    async def start(self):
        if self.closed:
            raise SandboxUnavailable()
        if self.settings.sandbox_pool_enabled and self.maximum and self.maintainer is None:
            self.maintainer = asyncio.create_task(self._maintain(), name='avatar-sandbox-prewarm')

    def configure(self, policy):
        fingerprint = policy.policy_fingerprint()
        if fingerprint != self.fingerprint:
            self.fingerprint = fingerprint
            while self.ready:
                self.reaper.enqueue(self.ready.popleft().box)
            self.reaper.expedite()
            self.retry_at = self.refill_after = 0.
            self.failures = 0
        self.policy = policy
        self.changed.set()

    def _bucket(self, now):
        return math.floor(now / self.bucket_seconds)

    def _record_demand(self, now, missed):
        bucket = self._bucket(now)
        count = len(self.leases) + len(self.pending) + 1
        if not self.demand or self.demand[-1].bucket != bucket:
            self.demand.append(Demand(bucket, count, int(missed)))
        else:
            last = self.demand[-1]
            last.peak = max(last.peak, count)
            last.misses += int(missed)

    def _under_pressure(self):
        try:
            return bool(self.pressure and self.pressure())
        except Exception:
            log.warning('主机压力采样不可用，暂停补充沙箱', exc_info=True)
            return True

    def _target(self, now):
        cutoff = self._bucket(now) - 60
        while self.demand and self.demand[0].bucket <= cutoff:
            self.demand.popleft()
        if self._under_pressure():
            return 0
        peak = max((d.peak for d in self.demand), default=0)
        misses = sum(d.misses for d in self.demand)
        return min(self.maximum, max(self.minimum, math.ceil(peak * 1.5) + misses))

    async def _refill(self, policy, fingerprint, replacing=None):
        started = monotonic()
        try:
            if self.closed or fingerprint != self.fingerprint:
                return
            ttl = math.ceil(self.ttl + self.settings.sandbox_ready_timeout + 30)
            box = await self.create(policy, ttl, None, None)
            now = monotonic()
            expires = min(started + self.ttl, box.expires)
            target = self._target(now)
            if self.closed or fingerprint != self.fingerprint or expires <= now or not target:
                self.reaper.enqueue(box)
                if expires <= now:
                    self.retry_at = now + 1.
                return
            if len(self.ready) >= target:
                if replacing is None or replacing not in self.ready:
                    self.reaper.enqueue(box)
                    return
                self.ready.remove(replacing)
                self.reaper.enqueue(replacing.box)
            # Stagger siblings that share a deadline; a guarded replacement precedes each retirement.
            lead = min((expires - now) / 3, max(self.settings.sandbox_ready_timeout, 2 * (now - started)))
            spread = min((expires - now) / 3, lead * (target - 1))
            offset = spread * (self.rotation_index % target) / max(1, target - 1)
            self.rotation_index += 1
            slot = WarmBox(box, fingerprint, expires, expires - lead - offset)
            insort_right(self.ready, slot, key=attrgetter('expires'))
            if fingerprint == self.fingerprint:
                self.failures = 0
        except ImageMismatch:
            self.failures += 1
            self.retry_at = math.inf
            log.error('沙箱镜像不匹配，暂停预热，请重启控制端及平台')
        except Exception:
            if fingerprint == self.fingerprint:
                self.failures = min(6, self.failures + 1)
                self.retry_at = monotonic() + min(30., 2 ** (self.failures - 1))
            log.warning('空白沙箱创建或隔离自检失败，稍后重试', exc_info=True)
        finally:
            self.refills.discard(asyncio.current_task())
            self.changed.set()

    def _expire(self, now):
        while self.ready and self.ready[0].expires <= now:
            self.reaper.enqueue(self.ready.popleft().box)

    async def _maintain(self):
        while not self.closed:
            self.changed.clear()
            now = monotonic()
            self._expire(now)
            target = self._target(now)
            if not target and self.reaper.timer is not None:
                self.reaper.expedite()
            while len(self.ready) > target:
                self.reaper.enqueue(self.ready.popleft().box)
            needed = min(target - len(self.ready) - len(self.refills), 4 - len(self.refills))
            if now >= self.refill_after:
                self.refill_after = 0.
            replacing = None
            if self.ready and len(self.ready) == target and not self.refills:
                replacing = min(self.ready, key=attrgetter('refresh_at'))
                if replacing.refresh_at <= now:
                    needed = 1
            if self.reaper.timer is not None:
                needed = min(needed, self.minimum - len(self.ready) - len(self.refills))
            if not self.refill_after and now >= self.retry_at:
                for _ in range(needed):
                    worker = asyncio.create_task(self._refill(self.policy, self.fingerprint, replacing),
                                                 name='avatar-sandbox-refill')
                    self.refills.add(worker)
            tick = max(.01, min(1., self.ttl / 2, self.window / 2))
            if replacing is not None and replacing.refresh_at > now:
                tick = min(tick, replacing.refresh_at - now)
            if self.ready:
                tick = min(tick, self.ready[0].expires - now)
            if self.refill_after:
                tick = min(tick, self.refill_after - now)
            try:
                await asyncio.wait_for(self.changed.wait(), tick)
            except TimeoutError:
                pass

    async def _allocate(self, warm, user_id, run_id, policy, ttl):
        if warm is None:
            box = await self.create(policy, ttl, user_id, run_id)
        else:
            box = warm.box
            try:
                await self.claim(box, user_id, run_id, ttl, policy.timeout_seconds)
            except BaseException as exc:
                status = getattr(exc, 'status_code', None) or getattr(getattr(exc, 'response', None), 'status_code', None)
                if status not in (404, 410):
                    self.reaper.enqueue(box)
                    raise
                if self.closed:
                    raise
                # A controller may expire an otherwise valid ready entry before the claim reaches it.
                self.hits -= 1
                self.misses += 1
                self.refill_after = 0.
                self.reaper.expedite()
                self._record_demand(monotonic(), True)
                self.changed.set()
                box = await self.create(policy, ttl, user_id, run_id)
        if self.closed:
            self.reaper.enqueue(box)
            raise SandboxUnavailable()
        self.leases[id(box)] = box
        return box

    def _abandon(self, allocation):
        if not allocation.cancelled() and allocation.exception() is None:
            self.discard(allocation.result())

    async def acquire(self, user_id, run_id, policy, ttl_seconds):
        if self.closed:
            raise SandboxUnavailable()
        if not user_id or not run_id:
            raise ValueError('沙箱认领需要账户与执行编号')
        now = monotonic()
        self._expire(now)
        warm = None
        if self.ready and self.fingerprint == policy.policy_fingerprint():
            warm = self.ready.popleft()
            self.hits += 1
        else:
            self.misses += 1
        if self.maintainer is not None:
            # Give the hit its first disk writes before background Docker creates contend for I/O.
            if warm is None:
                self.refill_after = 0.
                self.reaper.expedite()
            elif not self.refill_after:
                self.refill_after = now + .75
            self._record_demand(now, warm is None)
            self.changed.set()
        job = asyncio.create_task(self._allocate(warm, user_id, run_id, policy, ttl_seconds))
        self.pending.add(job)
        job.add_done_callback(self.pending.discard)
        try:
            box = await asyncio.shield(job)
            if self.closed:
                self.discard(box)
                raise SandboxUnavailable()
            return box
        except asyncio.CancelledError:
            # The controller can complete a create after cancellation of its HTTP caller.
            job.add_done_callback(self._abandon)
            raise

    def discard(self, box, *, completed=False):
        if self.leases.pop(id(box), None) is None:
            return
        if (completed and not self.closed and self.maintainer is not None and not self._under_pressure()
                and box.expires > monotonic() + SUCCESS_REAP_GRACE):
            self.reaper.postpone(box)
        else:
            self.reaper.enqueue(box)

    async def _close(self):
        if self.maintainer is not None:
            await self.maintainer
        while self.ready:
            self.reaper.enqueue(self.ready.popleft().box)
        for box in list(self.leases.values()):
            self.discard(box)
        await asyncio.gather(*self.refills, *self.pending, return_exceptions=True)
        await self.reaper.join()

    async def aclose(self):
        if self.closing is None:
            self.closed = True
            self.reaper.expedite()
            self.changed.set()
            self.closing = asyncio.create_task(self._close())
        await asyncio.shield(self.closing)
