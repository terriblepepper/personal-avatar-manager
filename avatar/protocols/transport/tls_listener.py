"""WIT Direct TLS admission. Uvicorn parses HTTP and WIT dispatches the authenticated request."""
import asyncio
import errno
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
    def __init__(self, listener):
        super().__init__(listener.http_config, listener.http_state, {})
        self.listener = listener
        self.closed = asyncio.Event()
        self.binding = self.request_task = None
        self.app = self.deliver

    def connection_made(self, transport):
        super().connection_made(transport)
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
        self.ready = False
        self.closed = False
        self.accept_backoff = False

    async def open(self):
        component = self.component
        await component._refresh_tls(self.ctx)
        # Pin each handshake to the current certificate snapshot for this port.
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
                transport, protocol = await asyncio.get_running_loop().connect_accepted_socket(
                    lambda: _HttpConnection(self), connection, ssl=self.tls,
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


class FixedEntityListener(BaseAipListenerComponent):
    requires = (DIRECT_PARTNER_ENDPOINT,)
    prepare_tls_context = staticmethod(server_context)

    def __init__(self, directory, *, local_aic, bind_address='127.0.0.1', bind_port=0, max_connections=64,
                 max_streams=16, request_timeout=30.0, stream_timeout=300.0, max_body_bytes=1048576,
                 request_log=None):
        super().__init__()
        if max_connections <= 0:
            raise ValueError('AIP listener limits must be positive')
        self.directory, self.bind_address, self.bind_port = directory, bind_address, bind_port
        self.local_aic = local_aic
        self.binding = None
        self.max_connections = max_connections
        self.handshake_timeout = min(request_timeout, 15)
        self.adapter = AipRequestAdapter(max_streams=max_streams, request_timeout=request_timeout,
                                         stream_timeout=stream_timeout, max_body_bytes=max_body_bytes,
                                         request_log=request_log)

    async def _open_listener(self, ctx):
        return await _MtlsHttpServer(self, ctx).open()

    async def _refresh_tls(self, ctx):
        entity = await self.directory.select(self.local_aic)
        if self.binding is not None and entity == self.binding.entity:
            return
        endpoint = ctx.get(DIRECT_PARTNER_ENDPOINT)
        route = EntityRoute(self.local_aic, self.directory, endpoint, endpoint.public_endpoint, self.adapter)
        route.verify(entity)
        self.binding = _TlsBinding(route, entity, self.prepare_tls_context(entity))

    def _select_binding(self, sni):
        if sni is not None and sni != self.binding.route.domain:
            raise LookupError('SNI 与固定端点不符')
        return self.binding

    def _binding_current(self, binding):
        return self.binding.context is binding.context
