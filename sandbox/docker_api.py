"""Local Docker Engine API; exec streams use the Engine's upgraded connection."""
import asyncio
from contextlib import suppress
import io
import json
import os
from pathlib import Path
import re
import struct
import tarfile
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from avatar.core.execution import finish_on_cancel

API = '/v1.45'
OUTPUT_LIMIT = 2 * 1024**2
RUNNER = ['/usr/local/bin/python', '-I', '/opt/avatar/runner.py', '--managed-unix-ipc']


class OutputLimit(Exception):
    pass


def check_sources(body):
    expected = {f'avatar/{name}': Path(__file__).with_name(name).read_bytes()
                for name in ('runner.py', 'runner_limits.py', 'runner_metadata.py')}
    with tarfile.open(fileobj=io.BytesIO(body), mode='r:') as archive:
        for entry in archive:
            if entry.name in expected:
                data = expected.pop(entry.name)
                if (not entry.isfile() or entry.size != len(data)
                        or archive.extractfile(entry).read() != data):
                    raise RuntimeError('沙箱镜像协议不匹配，请重建镜像：' + entry.name)
    if expected:
        raise RuntimeError('沙箱镜像缺少执行文件，请重建镜像')


async def read_stream(reader):
    headers = await reader.readuntil(b'\r\n\r\n')
    if not headers.startswith(b'HTTP/1.1 101 '):
        raise RuntimeError('Docker 未确认执行通道')
    streams = (bytearray(), bytearray())
    remaining = OUTPUT_LIMIT
    while True:
        first = await reader.read(1)
        if not first:
            return tuple(map(bytes, streams))
        kind, padding, size = struct.unpack('>B3sI', first + await reader.readexactly(7))
        if kind not in (1, 2) or padding != bytes(3):
            raise RuntimeError('Docker 执行数据帧异常')
        if size > remaining:
            raise OutputLimit()
        streams[kind-1].extend(await reader.readexactly(size))
        remaining -= size


class DockerEngineClient:
    def __init__(self):
        host = urlsplit(os.environ.get('DOCKER_HOST') or 'unix:///var/run/docker.sock')
        if (host.scheme != 'unix' or host.netloc or not host.path.startswith('/')
                or host.query or host.fragment or '\0' in host.path):
            raise ValueError('仅支持本机 Docker Unix socket')
        self.socket = host.path
        limits = httpx.Limits(max_connections=128, max_keepalive_connections=64)
        transport = httpx.AsyncHTTPTransport(uds=self.socket, limits=limits)
        self.http = httpx.AsyncClient(transport=transport, base_url='http://docker' + API, timeout=45)

    async def request(self, method, path, *, missing=False, **options):
        response = await self.http.request(method, path, **options)
        if missing and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json() if response.content else None

    async def create(self, name, config):
        result = await self.request('POST', '/containers/create', params={'name': name}, json=config)
        return result['Id']

    async def remove(self, container):
        await self.request('DELETE', f'/containers/{container}', params={'force': True, 'v': True}, missing=True)

    async def previous(self, scope):
        rows = await self.request('GET', '/containers/json',
                                  params={'all': True, 'filters': json.dumps({'label': [scope]})})
        return [row['Id'] for row in rows]

    async def inspect_image(self, image, labels):
        metadata = await self.request('GET', f'/images/{quote(image, safe="/:")}/json')
        cfg = metadata['Config']
        if cfg.get('Volumes') or cfg.get('Healthcheck') or cfg.get('Entrypoint'):
            raise RuntimeError('执行镜像禁止额外卷、健康命令及自定义启动入口')
        probe = 'avatar-probe-' + uuid4().hex
        try:
            spec = {'Image': metadata['Id'], 'Cmd': ['/bin/true'], 'Labels': labels,
                    'HostConfig': {'NetworkMode': 'none', 'ReadonlyRootfs': True, 'CapDrop': ['ALL']}}
            identifier = await finish_on_cancel(self.create(probe, spec))
            # Read only the stopped image's archive, never execute a guest verification command.
            async with self.http.stream('GET', f'/containers/{identifier}/archive',
                                        params={'path': '/opt/avatar'}) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 8 * 1024**2:
                        raise ValueError('沙箱执行文件归档过大')
                    body.extend(chunk)
            check_sources(body)
        finally:
            await finish_on_cancel(self.remove(probe))
        return metadata['Id']

    async def run(self, container, *args):
        result = await self.request('POST', f'/containers/{container}/exec',
                                    json={'AttachStdout': True, 'AttachStderr': True, 'Tty': False,
                                          'Cmd': [*RUNNER, *args]})
        key = result['Id']
        if not re.fullmatch('[0-9a-f]{64}', key):
            raise RuntimeError('Docker 执行标识无效')
        reader, writer = await asyncio.open_unix_connection(self.socket)
        try:
            writer.write((f'POST {API}/exec/{key}/start HTTP/1.1\r\nHost: docker\r\n'
                          'Connection: Upgrade\r\nUpgrade: tcp\r\nContent-Type: application/json\r\n'
                          'Content-Length: 2\r\n\r\n{}').encode('ascii'))
            await writer.drain()
            stdout, stderr = await read_stream(reader)
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)
        # Stream EOF may precede exit publication. The caller's timeout covers both.
        delay = .005
        while True:
            state = await self.request('GET', f'/exec/{key}/json')
            if state.get('Running') is False and type(state.get('ExitCode')) is int:
                return state['ExitCode'], stdout, stderr
            if state.get('Running') is not True:
                raise RuntimeError('Docker 执行结果未确认')
            await asyncio.sleep(delay)
            delay = min(delay * 2, .05)
