"""Bounded, aggregate-only observations of the platform HTTP surface."""
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from itertools import accumulate
from math import ceil
from operator import add
import re
from time import perf_counter, time

from starlette.requests import ClientDisconnect
from starlette.routing import Mount

from avatar.core.performance import collect_request_timings, record_duration, request_timing_snapshot


LIMITS_MS = (1, 2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 90, 100, 110, 120,
             130, 140, 150, 160, 175, 200, 250, 300, 400, 500, 750,
             1000, 2000, 5000, 15000, 30000, 60000, 120000, 300000)
METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'))
HISTORY_MINUTES = 7 * 24 * 60
BUFFER_MINUTES = 120
COUNTERS = ('requests', 'client_errors', 'server_errors', 'interrupted', 'received_bytes', 'sent_bytes')
ROUTE_HISTOGRAMS = 'http_routes_v1'
_SSE_NEWLINE = re.compile(rb'\r\n?|\n')


@dataclass
class Histogram:
    counts: list = field(default_factory=lambda: [0] * (len(LIMITS_MS) + 1))
    peak: float = 0

    def record(self, seconds):
        ms = seconds * 1000
        self.counts[bisect_left(LIMITS_MS, ms)] += 1
        self.peak = max(self.peak, ms)

    def merge(self, other):
        self.counts = list(map(add, self.counts, other.counts))
        self.peak = max(self.peak, other.peak)

    def _quantiles(self, *fractions):
        cumulative = list(accumulate(self.counts))
        count = cumulative[-1]
        if not count:
            return 0, None, (None,) * len(fractions)
        peak = round(self.peak, 2)
        positions = (bisect_left(cumulative, ceil(count * fraction)) for fraction in fractions)
        values = tuple(min(LIMITS_MS[index], peak) if index < len(LIMITS_MS) else peak
                       for index in positions)
        return count, peak, values

    def percentile(self, fraction):
        return self._quantiles(fraction)[2][0]

    def metrics(self):
        count, peak, (p50, p95, p99) = self._quantiles(.50, .95, .99)
        return {'sample_count': count, 'p50_ms': p50, 'p95_ms': p95, 'p99_ms': p99, 'max_ms': peak}

    def encode(self):
        return [self.peak, [[index, count] for index, count in enumerate(self.counts) if count]]

    @classmethod
    def decode(cls, encoded):
        peak, buckets = encoded
        sample = cls(peak=peak)
        for index, count in buckets:
            sample.counts[index] = count
        return sample


@dataclass
class RouteSample:
    requests: int = 0
    status_codes: Counter = field(default_factory=Counter)
    interrupted: int = 0
    distributions: dict = field(default_factory=dict)

    def record(self, name, seconds):
        histogram = self.distributions.get(name)
        if histogram is None:
            histogram = self.distributions[name] = Histogram()
        histogram.record(seconds)

    def merge(self, other):
        self.requests += other.requests
        self.status_codes.update(other.status_codes)
        self.interrupted += other.interrupted
        for name, source in other.distributions.items():
            if name not in self.distributions:
                self.distributions[name] = Histogram()
            self.distributions[name].merge(source)

    def metrics(self, route):
        histograms = {name: histogram.metrics() for name, histogram in self.distributions.items()}
        latency = histograms.pop('latency', None)
        return {
            'route': route, 'count': self.requests, 'status_codes': dict(self.status_codes),
            'interrupted': self.interrupted,
            **(Histogram().metrics() if latency is None else latency),
            'first_event': histograms.pop('first_event', None),
            'stream_duration': histograms.pop('stream_duration', None),
            'stages': histograms,
        }

    def encode(self):
        return [self.requests, dict(self.status_codes), self.interrupted,
                {name: histogram.encode() for name, histogram in self.distributions.items()}]

    @classmethod
    def decode(cls, encoded):
        requests, statuses, interrupted, distributions = encoded
        return cls(requests, Counter(statuses), interrupted,
                   {name: Histogram.decode(histogram) for name, histogram in distributions.items()})


def summarize_routes(windows):
    combined = {}
    for routes in windows:
        for route, sample in routes.items():
            if route not in combined:
                combined[route] = RouteSample()
            combined[route].merge(sample)
    return [sample.metrics(route) for route, sample in sorted(
        combined.items(), key=lambda item: (-item[1].requests, item[0]),
    )]


@dataclass
class Minute:
    counts: Counter = field(default_factory=Counter)
    routes: dict = field(default_factory=dict)
    latency: Histogram = field(default_factory=Histogram)
    first_byte: Histogram = field(default_factory=Histogram)

    def totals(self):
        return {key: self.counts[key] for key in COUNTERS}

    def route(self, key):
        sample = self.routes.get(key)
        if sample is None:
            sample = self.routes[key] = RouteSample()
        return sample

    def encode(self):
        totals = self.totals()
        if self.routes:
            totals[ROUTE_HISTOGRAMS] = {key: sample.encode() for key, sample in self.routes.items()}
        return totals


class HttpMetrics:
    def __init__(self):
        self.started_at = time()
        self.minutes = {}
        self.in_flight = 0
        self.open_streams = 0

    def at(self, minute=None):
        minute = int(time() // 60) if minute is None else minute
        if minute not in self.minutes:
            self.minutes[minute] = Minute()
            for key in tuple(self.minutes):
                if key < minute - BUFFER_MINUTES:
                    del self.minutes[key]
        return self.minutes[minute]

    def recent(self):
        current = int(time() // 60)
        windows = [sample for key, sample in self.minutes.items() if current - 4 <= key <= current]
        counts = Counter()
        latency, first_byte = Histogram(), Histogram()
        for sample in windows:
            counts.update(sample.counts)
            latency.merge(sample.latency)
            first_byte.merge(sample.first_byte)
        route_metrics = summarize_routes(sample.routes for sample in windows)
        top_routes = [{key: route[key] for key in ('route', 'count', 'p95_ms')}
                      for route in route_metrics[:12]]
        seconds = round(max(1., time() - max(self.started_at, (current - 4) * 60)), 1)
        duration = latency.metrics()
        return {**{key: counts[key] for key in COUNTERS},
                'span_seconds': seconds, 'in_flight': self.in_flight,
                'open_streams': self.open_streams,
                'p50_ms': duration['p50_ms'], 'p95_ms': duration['p95_ms'],
                'p99_ms': duration['p99_ms'], 'first_byte_p95_ms': first_byte.percentile(.95),
                'routes': top_routes, 'route_metrics': route_metrics}


def route_key(scope):
    effective = scope.get('fastapi', {}).get('effective_route_context')
    path = getattr(effective, 'path', None) or getattr(scope.get('route'), 'path', None)
    if path is None:
        endpoint = scope.get('endpoint')
        for registered in getattr(scope.get('app'), 'routes', ()):
            if isinstance(registered, Mount) and registered.app is endpoint:
                path = registered.path + '/{path:path}'
                break
            if endpoint is not None and getattr(registered, 'endpoint', None) is endpoint:
                path = getattr(registered, 'path', None)
                break
    method = scope['method'] if scope['method'] in METHODS else 'OTHER'
    return f"{method} {path or '未匹配路由'}"


class FirstEvent:
    """Track only line boundaries and the SSE data field prefix."""

    def __init__(self):
        self.prefix = b''
        self.has_data = False
        self.trailing_cr = False

    def feed(self, chunk):
        if not chunk:
            return False
        start = int(self.trailing_cr and chunk.startswith(b'\n'))
        self.trailing_cr = chunk.endswith(b'\r')
        for delimiter in _SSE_NEWLINE.finditer(chunk, start):
            self.prefix += chunk[start:min(delimiter.start(), start + 5 - len(self.prefix))]
            if self.prefix:
                self.has_data |= self.prefix in (b'data', b'data:')
                self.prefix = b''
            elif self.has_data:
                return True
            start = delimiter.end()
        self.prefix += chunk[start:start + 5 - len(self.prefix)]
        return False


class ObserveHTTP:
    def __init__(self, app, metrics):
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        started = perf_counter()
        self.metrics.in_flight += 1
        status, streaming, exception = 0, False, False
        first_body = False
        event = None
        completed = False
        receive_duration = send_duration = to_headers = 0.
        response_headers = ()

        def record_stages(route):
            phases = request_timing_snapshot()
            phases.update(request_receive=receive_duration, response_send=send_duration, to_headers=to_headers)
            for name, seconds in phases.items():
                route.record(name, seconds)

        def record_response(sample, end, *, interrupted, exception=False):
            self.metrics.in_flight -= 1
            sample.counts['requests'] += 1
            key = route_key(scope)
            route = sample.route(key)
            route.requests += 1
            if status:
                route.status_codes[str(status)] += 1
            if streaming:
                self.metrics.open_streams -= 1
                route.record('stream_duration', end - started)
            elif not interrupted:
                elapsed = end - started
                sample.latency.record(elapsed)
                if 200 <= status < 300:
                    route.record('latency', elapsed)
                    record_stages(route)
                    record_duration(key, elapsed)
            if interrupted:
                sample.counts['interrupted'] += 1
                route.interrupted += 1
            if 400 <= status < 500:
                sample.counts['client_errors'] += 1
            if status >= 500 or (exception and not status):
                sample.counts['server_errors'] += 1

        async def observe_receive():
            nonlocal receive_duration
            before_receive = perf_counter()
            message = await receive()
            if message['type'] == 'http.request':
                receive_duration += perf_counter() - before_receive
                size = len(message.get('body', b''))
                if size:
                    self.metrics.at().counts['received_bytes'] += size
            return message

        async def observe_send(message):
            nonlocal status, streaming, event, first_body, response_headers
            nonlocal completed, send_duration, to_headers
            before_send = perf_counter()
            await send(message)
            after_send = perf_counter()
            send_duration += after_send - before_send
            if message['type'] == 'http.response.start':
                status = message['status']
                to_headers = before_send - started
                response_headers = message.get('headers', ())
                streaming = any(key.lower() == b'content-type' and b'text/event-stream' in value.lower()
                                for key, value in response_headers)
                if streaming:
                    self.metrics.open_streams += 1
                    if 200 <= status < 300:
                        event = FirstEvent()
            if message['type'] in ('http.response.body', 'http.response.pathsend'):
                sample = self.metrics.at()
                if not first_body:
                    first_body = True
                    sample.first_byte.record(after_send - started)
                body = message.get('body', b'')
                size = len(body)
                if message['type'] == 'http.response.pathsend':
                    length = next((value for key, value in response_headers if key.lower() == b'content-length'), b'0')
                    if length.isdigit():
                        size = int(length)
                if size:
                    sample.counts['sent_bytes'] += size
                if event is not None and event.feed(body):
                    route = sample.route(route_key(scope))
                    route.record('first_event', after_send - started)
                    record_stages(route)
                    event = None
                if not completed and not message.get('more_body', False):
                    completed = True
                    record_response(sample, after_send, interrupted=False)

        try:
            with collect_request_timings():
                await self.app(scope, observe_receive, observe_send)
        except ClientDisconnect:
            raise
        except Exception:
            exception = True
            raise
        finally:
            if not completed:
                record_response(self.metrics.at(), perf_counter(), interrupted=True, exception=exception)
