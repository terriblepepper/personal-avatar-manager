"""Shared dashboard samples and seven days of platform-level HTTP aggregates."""
import asyncio
from collections import Counter, deque
import logging
from datetime import datetime, timezone
from time import time

import psutil
from psycopg import Error
from redis.exceptions import RedisError

from avatar.core.execution import run_blocking
from avatar.core.http_metrics import (
    COUNTERS, HISTORY_MINUTES, ROUTE_HISTOGRAMS, HttpMetrics, RouteSample,
)
from avatar.core.performance import snapshot as timings_snapshot


WINDOWS = {'1h': (60, 1), '24h': (1440, 10), '7d': (10080, 60)}
TIMINGS = ('event_loop_lag', 'db_pool_acquire', 'db_write_lock', 'dispatch_poll', 'document_image_process_start')


def iso_stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class PlatformMonitor:
    def __init__(self, repository, changes, redis, heartbeat=None, sandbox=None):
        self.sandbox = sandbox
        self.heartbeat = heartbeat
        self.repository = repository
        self.changes = changes
        self.redis = redis
        self.http = HttpMetrics()
        self.process = psutil.Process()
        self.history = deque(maxlen=HISTORY_MINUTES)
        self.series_cache = {}
        self.loaded = False
        self.pending_until = int(self.http.started_at // 60) - 1
        self.services = None

    def _rollup(self, rows, minute, restore):
        return self.repository.rollup_metrics(rows, minute, restore)

    def _redis(self):
        if self.redis is None:
            return {'state': 'disabled'}
        try:
            with self.redis.pipeline(transaction=False) as pipe:
                pipe.info('stats')
                pipe.info('memory')
                stats, memory = pipe.execute()
            return {'state': 'ready', 'hits': stats['keyspace_hits'],
                    'misses': stats['keyspace_misses'], 'evicted': stats['evicted_keys'],
                    'memory_bytes': memory['used_memory'], 'limit_bytes': memory['maxmemory']}
        except (RedisError, OSError, KeyError):
            return {'state': 'unavailable'}

    def _resources(self, health):
        postgres, queues, pending = self.repository.postgres_status()
        try:
            process = {'cpu_percent': self.process.cpu_percent(), 'memory_bytes': self.process.memory_info().rss,
                       'threads': self.process.num_threads()}
        except psutil.Error:
            process = None
        result = {
            'sampled_at': iso_stamp(time()), 'process': process,
            'postgres': postgres, 'redis': self._redis(),
            'kafka': {'state': 'ready' if health['kafka'] else
                      ('unavailable' if self.changes.kafka_bootstrap else 'disabled'),
                      'relay_pending': pending},
            'queues': queues,
        }
        return result

    async def persist_completed(self):
        minute = int(time() // 60)
        self.http.at(minute)
        rows = [(key, sample.encode()) for key, sample in sorted(self.http.minutes.items())
                if self.pending_until < key < minute]
        if rows or not self.loaded:
            try:
                previous = await run_blocking(self._rollup, rows, minute, not self.loaded)
            except (Error, OSError):
                pass
            else:
                if previous:
                    # The upsert and the in-memory history must select the same minute.
                    replacing = {key for key, _ in rows}
                    self.history.extend(row for row in previous if row[0] not in replacing)
                self.history.extend((key, {metric: values[metric] for metric in COUNTERS})
                                    for key, values in rows)
                if rows:
                    self.pending_until = rows[-1][0]
                self.loaded = True
    async def refresh(self):
        await self.persist_completed()
        services = await run_blocking(self._resources, dict(self.changes.health))
        if self.sandbox is not None:
            services['sandbox'] = await self.sandbox.stats()
        self.services = services

    async def run(self):
        try:
            while True:
                try:
                    await self.refresh()
                except Exception as error:
                    logging.getLogger(__name__).warning('Platform sample unavailable (%s)', type(error).__name__)
                await asyncio.sleep(15)
        finally:
            await self.persist_completed()

    @staticmethod
    def _group_series(history, current, minutes, step):
        lower = current - minutes
        groups = {}
        for key, metrics in history:
            if lower <= key < current:
                group = groups.setdefault(key // step * step, Counter())
                group.update({metric: metrics[metric] for metric in COUNTERS})
                group['sample_minutes'] += 1
        return [{'time': iso_stamp(key * 60), 'sample_minutes': row['sample_minutes'],
                 **{metric: row[metric] for metric in COUNTERS}}
                for key, row in sorted(groups.items())], step

    def read_minutes(self, start, count):
        lower = max(start, int(time() // 60) - HISTORY_MINUTES)
        return [{'time': iso_stamp(minute * 60), 'sample_minutes': 1, **metrics}
                for minute, metrics in self.history if lower <= minute < start + count]

    def _read_routes(self, lower, upper, route):
        observed = self.repository.route_histograms(lower, upper, route)
        if not observed:
            return []
        summary = RouteSample()
        for sample in observed:
            summary.merge(RouteSample.decode(sample))
        return [summary.metrics(route)]

    async def read_routes(self, start, count, route):
        current = int(time() // 60)
        return await run_blocking(self._read_routes, max(start, current - HISTORY_MINUTES),
                                  min(start + count, current), route)

    async def read(self, selection):
        current = int(time() // 60)
        stamp = (current, self.pending_until, self.loaded)
        cached = self.series_cache.get(selection)
        if cached is None or cached[0] != stamp:
            history = tuple(self.history)
            minutes, step = WINDOWS[selection]
            cached = stamp, await asyncio.to_thread(self._group_series, history, current, minutes, step)
            self.series_cache[selection] = cached
        history, bucket = cached[1]
        timers = timings_snapshot(TIMINGS)
        http = self.http.recent()
        services = self.services
        if self.heartbeat is not None:
            services = {**(services or {}), 'amp_heartbeat': self.heartbeat.summary()}
        return {'now': iso_stamp(time()), 'started_at': iso_stamp(self.http.started_at),
                'http': http, 'series': history, 'bucket_minutes': bucket,
                'history_ready': self.loaded, 'services': services,
                'timings': timers}
