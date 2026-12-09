"""WIT Direct TLS admission. Uvicorn parses HTTP and WIT dispatches the authenticated request."""
import asyncio
import errno
import ipaddress
import logging
import socket
import ssl
from dataclasses import dataclass, replace

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from uvicorn import Config
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState
from wit.acps.aip.direct import BaseAipListenerComponent, DIRECT_PARTNER_ENDPOINT
from wit.acps.identity import VerifiedPeer, peer_aic_from_certificate
from wit.acps.atr.storage import temporary_secrets

from avatar.protocols.transport.proxy_protocol import ProxyProtocolDecoder
from avatar.protocols.transport.request_adapter import AipRequestAdapter, EntityRoute, reject


def load_cert_chain(context, certificate, private_key):
    with temporary_secrets([certificate.encode(), private_key.encode()]) as paths:
        context.load_cert_chain(*paths)


def server_context(entity):
    material = entity.material
    der = x509.load_pem_x509_certificate(material.server_certificate.encode()).public_bytes(Encoding.DER)
    if peer_aic_from_certificate(der) != entity.aic:
        raise ValueError('服务端证书 AIC 与本地实体不一致')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.num_tickets = 0
    context.load_verify_locations(cadata=material.trust_bundle)
    load_cert_chain(context, material.server_certificate, material.server_private_key)
    return context


@dataclass(frozen=True, slots=True)
class _TlsBinding:
    route: EntityRoute
    entity: object
    context: ssl.SSLContext
    sni: str | None = None


class _HttpConnection(H11Protocol):
    def __init__(self, listener, source):
        super().__init__(listener.http_config, listener.http_state, {})
        self.listener, self.source = listener, source
        self.closed = asyncio.Event()
        self.binding = self.request_task = None
        self.app = self.deliver

    def connection_made(self, transport):
        super().connection_made(transport)
        if self.source is not None:
            self.client = self.source
        tls = transport.get_extra_info('ssl_object')
        try:
            binding = tls.avatar_binding
            if not self.listener.component._binding_current(binding):
                raise ValueError('握手完成前本地身份已更新')
            self.peer = VerifiedPeer.from_tls(tls)
            self.binding = binding
        except (AttributeError, ValueError):
            transport.abort()

    def connection_lost(self, exc):
        try:
            super().connection_lost(exc)
        finally:
            self.closed.set()

    def abort(self):
        self.transport.abort()
        if self.request_task is not None:
            self.request_task.cancel()
        return self.request_task

    async def deliver(self, scope, receive, send):
        binding = self.binding
        if binding is None or not self.listener.serving or not self.listener.component._binding_current(binding):
            return await reject(send, 403)
        self.request_task = asyncio.current_task()
        try:
            await binding.route.adapter.deliver(scope, receive, send, binding, self.peer)
        except TimeoutError:
            self.transport.abort()
        finally:
            self.request_task = None


class _MtlsHttpServer:
    def __init__(self, component, ctx):
        self.component, self.ctx = component, ctx
        self.active = set()
        self.http_state = ServerState()
        self.streams = 0
        self.ready = False
        self.closed = False
        self.accept_backoff = False

    async def open(self):
        component = self.component
        await component._refresh_tls(self.ctx)
        # TLS verifies the peer against the context selected for this specific SNI.
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_3
        self.tls.verify_mode = ssl.CERT_REQUIRED
        self.tls.num_tickets = 0
        self.tls.sni_callback = self._select
        self.http_config = Config(reject, http='h11', ws='none', lifespan='off', proxy_headers=False,
                                  access_log=False, log_config=None, interface='asgi3')
        self.http_config.load()
        family = socket.AF_INET6 if ':' in component.bind_address else socket.AF_INET
        self.sock = socket.create_server((component.bind_address, component.bind_port), family=family, backlog=component.max_connections)
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.slots = asyncio.Semaphore(component.max_connections)
        self.ready = True
        self.accepting = asyncio.create_task(self._accept())
        self.refreshing = asyncio.create_task(self._refresh())
        return self

    @property
    def serving(self):
        return (self.ready and not self.closed and not self.accept_backoff
                and not self.accepting.done() and not self.refreshing.done())

    def _select(self, tls, name, initial):
        if not self.serving:
            return ssl.ALERT_DESCRIPTION_ACCESS_DENIED
        try:
            sni = name.lower() if name else None
            binding = self.component._select_binding(sni)
            tls.context = binding.context
            tls.avatar_binding = replace(binding, sni=sni)
        except (LookupError, ValueError):
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME

    async def _refresh(self):
        while True:
            await asyncio.sleep(1)
            try:
                await self.component._refresh_tls(self.ctx)
                self.ready = True
                for protocol in tuple(self.http_state.connections):
                    if protocol.binding is not None and not self.component._binding_current(protocol.binding):
                        protocol.abort()
            except Exception as exc:
                if self.ready:
                    logging.getLogger(__name__).warning('AIP certificate refresh failed (%s)', type(exc).__name__)
                self.ready = False
                self._abort_clients()

    def _abort_clients(self):
        for task in (*self.active, *self.http_state.tasks):
            task.cancel()

    def abort_route(self, route):
        tasks = []
        for protocol in tuple(self.http_state.connections):
            if protocol.binding is not None and protocol.binding.route is route:
                task = protocol.abort()
                if task is not None:
                    tasks.append(task)
        return tasks

    async def _accept(self):
        loop = asyncio.get_running_loop()
        retry_delay = 0.05
        while True:
            await self.slots.acquire()
            try:
                connection, _ = await loop.sock_accept(self.sock)
            except asyncio.CancelledError:
                self.slots.release()
                raise
            except OSError as exc:
                self.slots.release()
                if retry_delay == 0.05:
                    logging.getLogger(__name__).warning('AIP socket accept failed (errno %s)', exc.errno)
                if exc.errno in (errno.EBADF, errno.EINVAL, errno.ENOTSOCK):
                    return
                self.accept_backoff = True
                await asyncio.sleep(retry_delay)
                self.accept_backoff = False
                retry_delay = min(retry_delay * 2, 1.0)
                continue
            retry_delay = 0.05
            task = asyncio.create_task(self._serve(connection))
            self.active.add(task)
            def finished(job, sock=connection):
                self.active.discard(job)
                sock.close()
                self.slots.release()
                if not job.cancelled() and job.exception():
                    logging.getLogger(__name__).warning('AIP connection ended (%s)', type(job.exception()).__name__)
            task.add_done_callback(finished)

    async def _serve(self, connection):
        transport = None
        try:
            async with asyncio.timeout(self.component.handshake_timeout):
                source = await self.component.proxy_decoder.source(connection) if self.component.proxy_decoder else None
                transport, protocol = await asyncio.get_running_loop().connect_accepted_socket(
                    lambda: _HttpConnection(self, source), connection, ssl=self.tls,
                    ssl_handshake_timeout=self.component.handshake_timeout)
            if protocol.binding is not None:
                adapter = protocol.binding.route.adapter
                # Bounds clients that authenticate and then never finish HTTP headers.
                async with asyncio.timeout(max(adapter.request_timeout, adapter.stream_timeout) + 5):
                    await protocol.closed.wait()
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            if transport is not None:
                transport.abort()

    async def close_admission(self):
        if not self.closed:
            self.closed = True
            self.accepting.cancel()
            self.refreshing.cancel()
            self.sock.close()
            for protocol in tuple(self.http_state.connections):
                protocol.shutdown()
            await asyncio.gather(self.accepting, self.refreshing, return_exceptions=True)

    async def drain(self):
        await asyncio.gather(*self.active, *self.http_state.tasks, return_exceptions=True)

    async def stop(self):
        await self.close_admission()
        self._abort_clients()
        await self.drain()


class TlsListenerComponent(BaseAipListenerComponent):
    prepare_tls_context = staticmethod(server_context)
    proxy_decoder = None

    def __init__(self, directory, *, bind_address='127.0.0.1', bind_port=0, max_connections=64,
                 max_streams=16, request_timeout=30.0, stream_timeout=300.0, max_body_bytes=1048576,
                 request_log=None):
        super().__init__()
        if max_connections <= 0:
            raise ValueError('AIP listener limits must be positive')
        self.directory, self.bind_address, self.bind_port = directory, bind_address, bind_port
        self.max_connections = max_connections
        self.handshake_timeout = min(request_timeout, 15)
        self.adapter = AipRequestAdapter(max_streams=max_streams, request_timeout=request_timeout,
                                         stream_timeout=stream_timeout, max_body_bytes=max_body_bytes,
                                         request_log=request_log)

    async def _open_listener(self, ctx):
        return await _MtlsHttpServer(self, ctx).open()


class FixedEntityListener(TlsListenerComponent):
    requires = (DIRECT_PARTNER_ENDPOINT,)

    def __init__(self, directory, *, local_aic, endpoint_url=None, **options):
        super().__init__(directory, **options)
        self.local_aic, self.endpoint_url = local_aic, endpoint_url
        self.binding = None

    async def _refresh_tls(self, ctx):
        entity = await self.directory.select(self.local_aic)
        if self.binding is not None and entity == self.binding.entity:
            return
        endpoint = ctx.get(DIRECT_PARTNER_ENDPOINT)
        route = EntityRoute(self.local_aic, self.directory, endpoint, self.endpoint_url or endpoint.public_endpoint,
                            self.adapter, require_sni=False)
        route.verify(entity)
        self.binding = _TlsBinding(route, entity, self.prepare_tls_context(entity))

    def _select_binding(self, sni):
        if sni is not None and sni != self.binding.route.domain:
            raise LookupError('SNI 与固定端点不符')
        return self.binding

    def _binding_current(self, binding):
        return self.binding.context is binding.context


class DomainRouteRegistry:
    """Own SNI routes and invalidate only the entity whose verified material changed."""

    def __init__(self, close_connections):
        self.routes, self.bindings = {}, {}
        self.close_connections = close_connections

    @staticmethod
    def _key(route):
        return route.domain if route.require_sni else None

    @staticmethod
    async def _load(route, current=None):
        select = getattr(route.directory, 'select_for_tls', route.directory.select)
        entity = await select(route.aic)
        route.verify(entity)
        if current is not None and current.entity == entity:
            return current
        return _TlsBinding(route, entity, server_context(entity))

    async def register(self, route):
        key = self._key(route)
        if key in self.routes:
            raise ValueError('共享 AIP 入口已绑定')
        binding = await self._load(route)
        if key in self.routes:
            raise ValueError('共享 AIP 入口已绑定')
        self.routes[key], self.bindings[key] = route, binding
        return route

    def remove(self, route):
        key = self._key(route)
        if self.routes.get(key) is not route:
            return []
        self.routes.pop(key)
        self.bindings.pop(key, None)
        return self.close_connections(route)

    def unregister(self, aic):
        for route in tuple(self.routes.values()):
            if route.aic == aic:
                self.remove(route)

    def select_for_sni(self, sni):
        return self.bindings[sni.lower() if sni is not None else None]

    def ready(self, route):
        binding = self.bindings.get(self._key(route))
        return binding is not None and binding.route is route

    def current(self, binding):
        current = self.bindings.get(self._key(binding.route))
        return current is not None and current.context is binding.context

    async def _refresh(self, key, route):
        previous = self.bindings.get(key)
        try:
            current = await self._load(route, previous)
        except Exception as error:
            if self.routes.get(key) is route and previous is not None and self.bindings.get(key) is previous:
                self.bindings.pop(key, None)
                self.close_connections(route)
                logging.getLogger(__name__).warning('Shared AIP certificate unavailable (%s)', type(error).__name__)
            return
        if self.routes.get(key) is route and self.bindings.get(key) is previous and current is not previous:
            self.bindings[key] = current
            if previous is not None:
                self.close_connections(route)

    async def refresh_all(self):
        await asyncio.gather(*(self._refresh(key, route) for key, route in tuple(self.routes.items())))


class SharedMtlsIngress:
    """One TCP listener for all registered domain selectors and an optional fixed system endpoint."""

    def __init__(self, *, bind_address='127.0.0.1', bind_port=0, max_connections=64,
                 trusted_proxies=(), proxy_protocol=False):
        if max_connections <= 0:
            raise ValueError('AIP listener limits must be positive')
        self.bind_address, self.bind_port = bind_address, bind_port
        self.max_connections, self.handshake_timeout = max_connections, 15
        self.proxy_decoder = ProxyProtocolDecoder(trusted_proxies) if proxy_protocol else None
        self.registry = DomainRouteRegistry(self._abort_route)
        self.server = None
        self.lock = asyncio.Lock()

    @property
    def serving(self):
        return self.server is not None and self.server.serving

    @property
    def port(self):
        return self.server.port if self.server is not None else self.bind_port

    async def start(self):
        async with self.lock:
            if self.server is None:
                self.server = await _MtlsHttpServer(self, None).open()
        return self

    async def stop(self):
        async with self.lock:
            if self.server is not None:
                await self.server.stop()
                for route in tuple(self.registry.routes.values()):
                    self.registry.remove(route)
                self.server = None

    def _abort_route(self, route):
        return self.server.abort_route(route) if self.server else []

    async def _refresh_tls(self, ctx):
        await self.registry.refresh_all()

    def _select_binding(self, sni):
        return self.registry.select_for_sni(sni)

    def _binding_current(self, binding):
        return self.registry.current(binding)


class _SharedEntityServer:
    def __init__(self, ingress, routes, fixed_url=None):
        self.ingress, self.routes, self.fixed_url = ingress, routes, fixed_url
        self.fixed = None
        self.draining = []
        self.closed = False

    @property
    def serving(self):
        return all(self.serving_for(route.public_endpoint) for route in self.routes) and (
            self.fixed is None or self.fixed.serving)

    def serving_for(self, url):
        if self.closed:
            return False
        if self.fixed is not None and url == self.fixed_url:
            return self.fixed.serving
        return self.ingress.serving and any(route.public_endpoint == url and self.ingress.registry.ready(route)
                                            for route in self.routes)

    @property
    def port(self):
        return self.ingress.port

    async def close_admission(self):
        if not self.closed:
            self.closed = True
            for route in self.routes:
                self.draining.extend(self.ingress.registry.remove(route))
            if self.fixed is not None:
                await self.fixed.close_admission()

    async def drain(self):
        await asyncio.gather(*self.draining, return_exceptions=True)
        self.draining.clear()
        if self.fixed is not None:
            await self.fixed.drain()

    async def stop(self):
        await self.close_admission()
        if self.fixed is not None:
            await self.fixed.stop()
        await self.drain()


class SharedEntityListenerAdapter(BaseAipListenerComponent):
    requires = (DIRECT_PARTNER_ENDPOINT,)

    def __init__(self, ingress, directory, *, local_aic, domain_endpoint=None, ip_endpoint=None,
                 fixed_listener=None, **limits):
        super().__init__()
        if not (domain_endpoint or ip_endpoint):
            raise ValueError('需要已注册的共享 AIP 端点')
        self.ingress, self.directory, self.local_aic = ingress, directory, local_aic
        self.domain_endpoint, self.ip_endpoint = domain_endpoint, ip_endpoint
        self.fixed_listener = fixed_listener
        self.adapter = AipRequestAdapter(**limits)

    async def _open_listener(self, ctx):
        if not self.ingress.serving:
            raise ValueError('共享 AIP 监听未启用')
        endpoint = ctx.get(DIRECT_PARTNER_ENDPOINT)
        routes = tuple(EntityRoute(self.local_aic, self.directory, endpoint, url, self.adapter, require_sni)
                       for url, require_sni in ((self.domain_endpoint, True), (self.ip_endpoint, False)) if url)
        for route in routes:
            if not route.require_sni:
                ipaddress.ip_address(route.domain)
        fixed_url = (self.fixed_listener.endpoint_url or endpoint.public_endpoint) if self.fixed_listener else None
        server = _SharedEntityServer(self.ingress, routes, fixed_url)
        try:
            for route in routes:
                await self.ingress.registry.register(route)
            if self.fixed_listener is not None:
                self.fixed_listener.adapter = self.adapter
                server.fixed = await self.fixed_listener._open_listener(ctx)
        except BaseException:
            await server.stop()
            raise
        return server
