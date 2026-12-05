"""Bounded process-local timings for administrator diagnostics."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil
from threading import Lock
from time import perf_counter

_lock = Lock()
_series = {}
_WINDOW = 256
_request_timings = ContextVar('request_timings', default=None)
REQUEST_STAGES = frozenset((
    'auth', 'thread_queue', 'handler', 'db_pool_acquire', 'db_write_lock', 'db_sql',
    'profile_overview', 'profile_audit', 'profile_models', 'profile_attachments',
    'profile_acs', 'profile_assembly', 'profile_serialize',
    'inbox_check', 'inbox_project', 'inbox_visible',
))


@contextmanager
def collect_request_timings():
    token = _request_timings.set({})
    try:
        yield
    finally:
        _request_timings.reset(token)


def request_timing_snapshot():
    with _lock:
        return dict(_request_timings.get() or {})


def record_duration(name, seconds):
    """Callers supply fixed stage names or registered route templates."""
    with _lock:
        series = _series.get(name)
        if series is None:
            series = _series[name] = [0, deque(maxlen=_WINDOW)]
        series[0] += 1
        series[1].append(seconds)
        timings = _request_timings.get()
        if timings is not None and name in REQUEST_STAGES:
            timings[name] = timings.get(name, 0.) + seconds


@contextmanager
def measure(name):
    started = perf_counter()
    try:
        yield
    finally:
        record_duration(name, perf_counter() - started)


def snapshot(names=None):
    with _lock:
        selected = _series if names is None else (name for name in names if name in _series)
        samples = [(name, _series[name][0], tuple(_series[name][1])) for name in selected]
    result = {}
    for name, count, window in samples:
        values = sorted(window)
        result[name] = {
            'count': count,
            'window_count': len(values),
            **{f'p{p}_ms': round(1000 * values[ceil(len(values) * p / 100) - 1], 3)
               for p in (50, 95, 99)},
        }
    return result
