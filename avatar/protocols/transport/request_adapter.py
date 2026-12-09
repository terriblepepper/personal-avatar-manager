"""Bind a verified mTLS connection to one advertised WIT Partner endpoint."""
import asyncio
import ipaddress
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from wit.acps.aip.direct import BaseDirectPartnerComponent
from wit.acps.identity import use_local_entity

from avatar.core.platform_settings import DNS_LABEL


_AUTHORITY = re.compile(r'(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::([0-9]{1,5}))?')


def parse_authority(value):
    match = _AUTHORITY.fullmatch(value)
    if not match:
        raise ValueError('无效的 AIP Host')
    host, raw_port = match.groups()
    port = int(raw_port) if raw_port else 443
    if not 1 <= port <= 65535:
        raise ValueError('无效的 AIP Host 端口')
    host = host.lower()
    if host.startswith('['):
        return str(ipaddress.IPv6Address(host[1:-1])), port
    try:
        return str(ipaddress.IPv4Address(host)), port
    except ValueError:
        if not 0 < len(host) <= 253 or not all(DNS_LABEL.fullmatch(label) for label in host.split('.')):
            raise ValueError('无效的 AIP 域名') from None
        return host, port


async def reject(send, status):
    await send({'type': 'http.response.start', 'status': status, 'headers': [(b'connection', b'close')]})
    await send({'type': 'http.response.body', 'body': b''})


class RequestRejected(ValueError):
    def __init__(self, status):
        self.status = status


@dataclass(frozen=True, slots=True, eq=False)
class EntityRoute:
    aic: str
    directory: object
    partner_endpoint: object
    public_endpoint: str
    adapter: 'AipRequestAdapter'
    require_sni: bool
    domain: str = field(init=False)
    public_port: int = field(init=False)
    base_path: str = field(init=False)

    def __post_init__(self):
        url = urlsplit(self.public_endpoint)
        host, port = parse_authority(url.netloc)
        base_path = self.partner_endpoint.base_path.rstrip('/')
        if (url.scheme != 'https' or url.path != f'{base_path}/rpc' or url.query or url.fragment):
            raise ValueError('AIP 入口须是已配置 Partner 路径的 HTTPS RPC 端点')
        if self.require_sni:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                raise ValueError('共享 SNI 入口须使用域名')
        object.__setattr__(self, 'domain', host)
        object.__setattr__(self, 'public_port', port)
        object.__setattr__(self, 'base_path', base_path)

    def verify(self, entity):
        declared = entity.material.acs['endPoints']
        if entity.aic != self.aic or not any(endpoint['url'] == self.public_endpoint for endpoint in declared):
            raise ValueError('监听端点与已注册身份不符')


@dataclass(frozen=True, slots=True)
class AdaptedAipRequest:
    entity: object
    route: EntityRoute
    peer: object
    sni: str | None


async def adapt_http_request(scope, binding, peer):
    route, entity, sni = binding.route, binding.entity, binding.sni
    hosts = [value for name, value in scope['headers'] if name == b'host']
    if len(hosts) != 1:
        raise RequestRejected(400)
    try:
        host, port = parse_authority(hosts[0].decode('ascii'))
    except ValueError:
        raise RequestRejected(400) from None
    if (host != route.domain or port != route.public_port or (route.require_sni and sni is None)
            or (sni is not None and sni != host)
            or not scope['path'].startswith(route.base_path + '/')):
        raise RequestRejected(403)
    await revalidate(route, entity)
    return AdaptedAipRequest(entity, route, peer, sni)


async def revalidate(route, entity):
    try:
        current = await route.directory.select(route.aic)
        if current != entity:
            raise ValueError('本地身份已更新')
        route.verify(current)
    except Exception:
        raise RequestRejected(403) from None


def targets_another_entity(body, aic):
    try:
        mentions = json.loads(body)['params']['command']['mentions']
    except (KeyError, TypeError, ValueError, RecursionError):
        return False  # WIT owns the JSON-RPC schema and its errors.
    return isinstance(mentions, list) and bool(mentions) and aic not in mentions


class AipRequestAdapter:
    def __init__(self, *, max_streams=16, request_timeout=30.0, stream_timeout=300.0,
                 max_body_bytes=1048576, request_log=None):
        if min(request_timeout, stream_timeout, max_body_bytes) <= 0 or max_streams < 0:
            raise ValueError('AIP listener limits must be positive')
        self.max_streams, self.streams = max_streams, 0
        self.request_timeout, self.stream_timeout = request_timeout, stream_timeout
        self.max_body_bytes, self.request_log = max_body_bytes, request_log

    async def deliver(self, scope, receive, send, binding, peer):
        try:
            async with asyncio.timeout(self.request_timeout):
                adapted = await adapt_http_request(scope, binding, peer)
        except RequestRejected as error:
            return await reject(send, error.status)
        stream = scope['path'].rstrip('/').rsplit('/', 1)[-1] in ('stream', 'restream')
        if stream and self.streams >= self.max_streams:
            return await reject(send, 503)
        self.streams += int(stream)
        try:
            async with asyncio.timeout(self.stream_timeout if stream else self.request_timeout):
                limit = str(self.max_body_bytes).encode('ascii')
                for name, value in scope['headers']:
                    if name != b'content-length':
                        continue
                    if not value.isdigit():
                        return await reject(send, 400)
                    digits = value.lstrip(b'0')
                    if (len(digits), digits) > (len(limit), limit):
                        return await reject(send, 413)
                body = bytearray()
                while True:
                    event = await receive()
                    if event['type'] == 'http.disconnect':
                        return
                    chunk = event.get('body', b'')
                    if len(body) + len(chunk) > self.max_body_bytes:
                        return await reject(send, 413)
                    body.extend(chunk)
                    if not event.get('more_body'):
                        break
                if scope['method'] == 'POST':
                    if targets_another_entity(body, adapted.entity.aic):
                        return await reject(send, 403)
                    if self.request_log is not None:
                        await asyncio.to_thread(self.request_log, scope, adapted.entity.aic, adapted.peer.aic, bytes(body))

                async def bounded_receive():
                    nonlocal body
                    if body is None:
                        return await receive()
                    event = {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                    body = None
                    return event

                await revalidate(adapted.route, adapted.entity)
                await self._deliver_verified(scope, bounded_receive, send, adapted)
        except RequestRejected as error:
            await reject(send, error.status)
        finally:
            self.streams -= int(stream)

    @staticmethod
    async def _deliver_verified(scope, receive, send, adapted):
        endpoint = adapted.route.partner_endpoint
        host = adapted.route.domain
        entity, peer = adapted.entity, adapted.peer
        sni = adapted.sni
        if isinstance(endpoint, BaseDirectPartnerComponent) and host != entity.hostname.lower():
            # The original Host and SNI were checked against the signed route. WIT accepts one logical Host per entity.
            scope = {**scope, 'headers': [(name, entity.hostname.encode('ascii') if name == b'host' else value)
                                          for name, value in scope['headers']]}
            sni = None
        with use_local_entity(entity):
            return await endpoint.deliver_asgi(scope, receive, send, entity=entity, peer=peer, tls_server_name=sni)
