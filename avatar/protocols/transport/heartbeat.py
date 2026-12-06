"""Schedule AMP heartbeats only for identities currently accepting mTLS."""
import asyncio
import gzip
import heapq
import itertools
import logging
import os
import random
import re
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from acps_sdk.amp.models import HeartbeatBody, HeartbeatLogRecord
from wit.acps.atr.storage import PrivateDirectory

from avatar.core.execution import run_blocking
from avatar.protocols.transport.amp_kafka import AmpKafka

log = logging.getLogger(__name__)
NAME = 'heartbeat.log'


def rotate(directory, backups):
    if backups == 0:
        directory.unlink(NAME)
        return
    if backups >= 2:
        try:
            previous = directory.open(NAME + '.1')
        except FileNotFoundError:
            pass
        else:
            temp = NAME + '.gz.tmp'
            try:
                with os.fdopen(previous, 'rb') as source:
                    directory.validate(source.fileno(), NAME + '.1')
                    with os.fdopen(directory.open(temp, create=True), 'wb') as dest:
                        directory.validate(dest.fileno(), temp)
                        dest.truncate(0)
                        with gzip.GzipFile(fileobj=dest, mode='wb', compresslevel=1) as archive:
                            shutil.copyfileobj(source, archive)
                for index in range(backups, 2, -1):
                    try:
                        directory.replace(f'{NAME}.{index - 1}.gz', f'{NAME}.{index}.gz')
                    except FileNotFoundError:
                        continue
                directory.replace(temp, NAME + '.2.gz')
            finally:
                directory.unlink(temp, missing_ok=True)
    directory.replace(NAME, NAME + '.1')


def append_heartbeat(target, payload, settings):
    line = payload + b'\n'
    with PrivateDirectory(target.root / 'amp-logs', create=True) as logs, logs.child(target.aic, create=True) as directory:
        if not target.log_ready:
            # Apply a reduced retention limit to backups left by the previous process.
            for name in os.listdir(directory.fd):
                backup = re.fullmatch(r'heartbeat\.log\.(1|([1-9][0-9]*)\.gz)', name)
                if backup and int(backup[2] or 1) > settings.amp_heartbeat_log_backups:
                    directory.unlink(name)
            target.log_ready = True
        with os.fdopen(directory.open(NAME, create=True), 'r+b', buffering=0) as stream:
            directory.validate(stream.fileno(), NAME)
            length = stream.seek(0, os.SEEK_END)
            if not length or length + len(line) <= settings.amp_heartbeat_log_max_bytes:
                try:
                    if stream.write(line) != len(line):
                        raise OSError('short AMP heartbeat write')
                except OSError:
                    stream.truncate(length)
                    raise
                return
        rotate(directory, settings.amp_heartbeat_log_backups)
        with os.fdopen(directory.open(NAME, create=True, exclusive=True), 'wb') as stream:
            directory.validate(stream.fileno(), NAME)
            stream.write(line)


@dataclass(eq=False)
class Target:
    kind: str
    owner: str
    aic: str
    root: Path
    listener: object
    started: float = field(default_factory=monotonic)
    last_sent_at: str | None = None
    last_ok: bool | None = None
    failures: int = 0
    skipped: int = 0
    log_ready: bool = False
    task: asyncio.Task | None = None


class AmpHeartbeatScheduler:
    def __init__(self, settings):
        self.settings = settings
        self.interval = settings.amp_heartbeat_interval
        self._open_publishers()
        self.registration_lock = asyncio.Lock()
        self.targets = {}
        self.queue = []
        self.sequence = itertools.count()
        self.changed = asyncio.Event()
        self.worker = None
        self.running = set()
        self.sent = self.failed = 0
        self.warn_after = 0.

    def _schedule(self, target, due):
        heapq.heappush(self.queue, (due, next(self.sequence), target))
        self.changed.set()

    def _open_publishers(self):
        self.kafka = AmpKafka(self.settings.amp_kafka_brokers)
        brokers = self.settings.amp_heartbeat_kafka_brokers
        self.heartbeat_kafka = AmpKafka(brokers) if brokers and brokers != self.kafka.brokers else self.kafka

    def start(self):
        if self.kafka.closed:
            self._open_publishers()
            self.changed = asyncio.Event()
            self.registration_lock = asyncio.Lock()

    async def register(self, kind, owner, aic, root, listener, *, batch_size=1):
        async with self.registration_lock:
            if self.kafka.closed:
                raise RuntimeError('AMP heartbeat scheduler is closed')
            previous = self.targets.get((kind, owner))
            if previous and previous.aic == aic and previous.root == root and previous.listener is listener:
                return
            await self._remove(kind, owner)
            if not self.interval or not aic or aic.startswith('DEMO-'):
                return
            target = Target(kind, owner, aic, root, listener)
            self.targets[kind, owner] = target
            spread = min(self.interval, max(1., batch_size * .05))
            self._schedule(target, target.started + (random.uniform(0, spread) if kind == 'personal' else 0))
            if self.worker is None:
                self.worker = asyncio.create_task(self._run(), name='amp-heartbeats')

    async def unregister(self, kind, owner):
        async with self.registration_lock:
            await self._remove(kind, owner)

    async def _remove(self, kind, owner):
        target = self.targets.pop((kind, owner), None)
        self.changed.set()
        if target and target.task:
            target.task.cancel()
            await asyncio.gather(target.task, return_exceptions=True)

    async def _run(self):
        while True:
            self.changed.clear()
            delay = None
            while self.queue and len(self.running) < 16:
                due, _, target = self.queue[0]
                if self.targets.get((target.kind, target.owner)) is not target:
                    heapq.heappop(self.queue)
                    continue
                delay = due - monotonic()
                if delay > 0:
                    break
                heapq.heappop(self.queue)
                task = asyncio.create_task(self._tick(target, due))
                target.task = task
                self.running.add(task)
                task.add_done_callback(self._done)
                delay = None
            try:
                async with asyncio.timeout(delay):
                    await self.changed.wait()
            except TimeoutError:
                pass

    def _done(self, task):
        self.running.discard(task)
        self.changed.set()

    async def _tick(self, target, due):
        try:
            await self.emit(target)
        finally:
            target.task = None
            if self.targets.get((target.kind, target.owner)) is target:
                now = monotonic()
                missed = max(1, int((now - due) / self.interval) + 1)
                self._schedule(target, due + missed * self.interval)

    async def emit(self, target):
        try:
            if not target.listener.serving:
                target.skipped += 1
                return
            stamp = datetime.now(UTC).isoformat()
            record = HeartbeatLogRecord(aic=target.aic, log_id=HeartbeatLogRecord.new_log_id(),
                                        timestamp=stamp, body=HeartbeatBody(
                                            uptime_seconds=round(monotonic() - target.started, 3)))
            payload = record.model_dump_json(by_alias=True, exclude_none=True).encode()
            try:
                await run_blocking(append_heartbeat, target, payload, self.settings)
            except Exception:
                # A full disk must not make a healthy listener disappear from Kafka.
                if target.listener.serving:
                    await self._publish(target, payload)
                raise
            if not target.listener.serving:
                target.skipped += 1
                return
            await self._publish(target, payload)
        except Exception as exc:
            self.failed += 1
            target.last_ok = False
            target.failures += 1
            if monotonic() >= self.warn_after:
                log.warning('AMP heartbeat failed (%s, %s)', target.kind, type(exc).__name__,
                            extra={'local_aic': target.aic})
                self.warn_after = monotonic() + 60
        else:
            self.sent += 1
            target.failures = 0
            target.last_ok = True
            target.last_sent_at = stamp

    async def _publish(self, target, payload):
        async with asyncio.timeout(3):
            await self.heartbeat_kafka.publish('amp.heartbeat', target.aic, payload)

    def status(self, kind, owner):
        target = self.targets.get((kind, owner))
        return {'enabled': bool(self.interval), 'interval_seconds': self.interval,
                'active': bool(target and target.listener.serving),
                'last_sent_at': target.last_sent_at if target else None,
                'last_ok': target.last_ok if target else None,
                'consecutive_failures': target.failures if target else 0,
                'skipped_total': target.skipped if target else 0}

    def summary(self):
        system = self.status('system', 'system')
        return {'enabled': bool(self.interval), 'interval_seconds': self.interval,
                'schema_version': '2.3.0', 'system': system,
                'system_active': system['active'],
                'personal_active_count': sum(1 for t in tuple(self.targets.values())
                                             if t.kind == 'personal' and t.listener.serving),
                'sent_total': self.sent, 'failed_total': self.failed, 'kafka_connected': self.kafka.connected,
                'heartbeat_kafka_connected': self.heartbeat_kafka.connected}

    async def close(self):
        async with self.registration_lock:
            self.targets.clear()
            self.queue.clear()
            tasks = list(self.running)
            if self.worker is not None:
                tasks.append(self.worker)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.worker = None
            if self.heartbeat_kafka is self.kafka:
                await self.kafka.close()
            else:
                await asyncio.gather(self.kafka.close(), self.heartbeat_kafka.close())
