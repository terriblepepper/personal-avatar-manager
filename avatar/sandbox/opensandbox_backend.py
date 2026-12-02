"""One deny-egress OpenSandbox container per authorized execution."""
import asyncio
import hashlib
import json
import math
import sys
from contextlib import ExitStack, aclosing
from datetime import timedelta
from pathlib import Path, PurePosixPath
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxError, SandboxException
from opensandbox.models import NetworkPolicy, WriteEntry
from opensandbox.models.execd import ExecutionHandlers

from avatar.core.artifact_limits import MAX_SOURCE_BYTES
from avatar.core.resource_budget import SandboxBudget
from avatar.core.execution import run_blocking
from avatar.sandbox.backend import SandboxExecutionError, SandboxUnavailable
from avatar.sandbox.https_inputs import fetch_inputs
from avatar.sandbox.limits import (MAX_ENTRIES, MIB, SandboxConcurrencyLimiter, collect_inputs,
                                   user_workspace, validate_exported_files)

GUEST = '/workspace/'
RUNNER = '/opt/avatar/runner.py'
ENV = {'MPLBACKEND': 'Agg', 'MPLCONFIGDIR': '/tmp/matplotlib', 'HOME': '/tmp/sandbox-home',
       'PYTHONDONTWRITEBYTECODE': '1', 'TMPDIR': '/tmp', 'OPENBLAS_NUM_THREADS': '1'}


class BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        total = 0
        async for block in self.stream:
            total += len(block)
            if total > 30 * MIB:
                raise SandboxExecutionError('沙箱原始输出超过 30 MiB')
            yield block

    async def aclose(self):
        await self.stream.aclose()


class SandboxTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        request.headers['Accept-Encoding'] = 'identity'
        response = await super().handle_async_request(request)
        if response.headers.get('content-encoding', 'identity') != 'identity':
            await response.aclose()
            raise SandboxExecutionError('沙箱数据面返回了未经允许的压缩响应')
        if not (request.method == 'GET' and request.url.path.endswith('/files/download') and response.is_success):
            response.stream = BoundedStream(response.stream)
        return response


def error_chain(error):
    seen = set()
    while error is not None and id(error) not in seen:
        yield error
        seen.add(id(error))
        error = error.__cause__ or getattr(error, 'cause', None) or error.__context__


async def command(box, argv, *, user_code=False):
    size = 0
    stdout, stderr = [], []

    async def append(chunks, message):
        nonlocal size
        size += max(1, len(message.text.encode()))
        if size > MIB:
            raise SandboxExecutionError('沙箱文字输出超过 1 MiB')
        chunks.append(message.text)

    handlers = ExecutionHandlers(on_stdout=lambda event: append(stdout, event),
                                 on_stderr=lambda event: append(stderr, event), skip_accumulation=True)
    try:
        result = await box.commands.run(argv, handlers=handlers)
    except (SandboxException, httpx.HTTPError, OSError) as exc:
        causes = list(error_chain(exc))
        for cause in causes:
            if isinstance(cause, SandboxExecutionError):
                raise cause from None
        if any(isinstance(c, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError)) for c in causes):
            raise SandboxUnavailable() from exc
        code = getattr(getattr(exc, 'error', None), 'code', '')
        if user_code and (code in (SandboxError.COMMAND_STREAM_INCOMPLETE, SandboxError.CONNECTION)
                          or any(isinstance(c, (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError,
                                                ConnectionResetError, BrokenPipeError)) for c in causes)):
            try:
                async with asyncio.timeout(2):
                    status = (await box.get_info()).status
            except (SandboxException, httpx.HTTPError, OSError):
                status = None
            if status and any(word in f'{status.reason} {status.message}'.lower()
                              for word in ('oomkilled', 'out of memory', 'out-of-memory')):
                raise SandboxExecutionError('沙箱内存超过限制，执行已终止') from exc
            raise RuntimeError('沙箱命令已发出，执行回执未确认') from exc
        raise SandboxExecutionError('沙箱命令执行失败') from exc
    if result.error or result.exit_code != 0:
        detail = ''.join(stderr)[-1600:] or str(getattr(result.error, 'value', ''))[:1600]
        raise SandboxExecutionError(f'沙箱执行失败（退出码 {result.exit_code}）{detail}')
    return ''.join(stdout).splitlines(), ''.join(stderr).splitlines()


async def download(box, path, target, maximum):
    size = 0
    async with aclosing(await box.files.read_bytes_stream(path)) as stream:
        with target.open('xb') as output:
            target.chmod(0o600)
            async for chunk in stream:
                size += len(chunk)
                if size > maximum:
                    raise SandboxExecutionError('沙箱文件超过读取上限')
                output.write(chunk)
    return target.read_bytes()


async def exported(box, work, maximum):
    manifest = GUEST + '_runtime/' + uuid4().hex
    digest, _ = await command(box, ['/usr/local/bin/python', '-I', RUNNER, 'export', manifest])
    body = await download(box, manifest, work / 'manifest.json', MIB)
    if digest != [hashlib.sha256(body).hexdigest()]:
        raise SandboxExecutionError('沙箱产物清单在读取中改变')
    listing = json.loads(body)
    if not isinstance(listing, list) or len(listing) > MAX_ENTRIES:
        raise SandboxExecutionError('沙箱产物清单无效')
    files = []
    total = 0
    for index, row in enumerate(listing):
        if not isinstance(row, list) or len(row) != 3:
            raise SandboxExecutionError('沙箱产物记录无效')
        name, size, digest = row
        path = PurePosixPath(name)
        if (not path.parts or path.is_absolute() or '..' in path.parts or str(path) != name
                or '\\' in name or type(size) is not int or not 0 <= size <= maximum):
            raise SandboxExecutionError('沙箱产物路径或大小无效')
        total += size
        if total > maximum:
            raise SandboxExecutionError('沙箱生成文件总量超限')
        if total > MAX_SOURCE_BYTES:
            raise SandboxExecutionError('单次会话交付的生成文件合计不能超过 100 MiB')
        data = await download(box, GUEST+'outputs/'+name, work / str(index), size)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise SandboxExecutionError('沙箱产物在读取中改变')
        files.append((path.name, data))
    return validate_exported_files(files, maximum)


async def destroy(box):
    try:
        for attempt in range(3):
            try:
                async with asyncio.timeout(6):
                    await box.kill()
                return
            except (SandboxException, httpx.HTTPError, OSError) as exc:
                if isinstance(exc, SandboxApiException) and exc.status_code == 404:
                    return
                if attempt == 2:
                    raise SandboxExecutionError('容器回收尚未确认，控制端将按 TTL 回收') from exc
                await asyncio.sleep(.2 * (attempt + 1))
    finally:
        await box.close()


async def finish(task):
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def destroy_when_created(creating):
    try:
        box = await creating
    except Exception:
        return
    await destroy(box)


class OpenSandboxBackend:
    def __init__(self, settings):
        self.settings = settings
        self.limiter = SandboxConcurrencyLimiter(SandboxBudget.from_settings(settings) if settings.sandbox_enabled else SandboxBudget())
        self.transport = None
        self.tasks = set()
        self.closed = False

    @property
    def policy(self):
        return self.limiter.policy

    def configure(self, policy):
        self.limiter.configure(policy)

    def connection(self):
        s = self.settings
        try:
            url = urlsplit(s.sandbox_url)
            url.port
        except ValueError:
            raise SandboxUnavailable() from None
        if (self.closed or not s.sandbox_enabled or s.sandbox_network_policy != 'deny'
                or not url.hostname or url.username is not None
                or url.password is not None or url.path not in ('', '/') or url.query or url.fragment
                or url.scheme not in ('http', 'https')
                or (url.scheme == 'http' and url.hostname not in ('127.0.0.1', '::1', 'localhost'))):
            raise SandboxUnavailable()
        key = s.sandbox_api_key
        if not key and s.sandbox_managed and url.hostname == '127.0.0.1':
            path = s.sandbox_data_dir / 'api.key'
            try:
                if not path.is_symlink() and path.is_file() and path.stat().st_mode & 0o077 == 0:
                    key = path.read_text().strip()
            except (OSError, UnicodeError):
                raise SandboxUnavailable() from None
        if not key or not key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise SandboxUnavailable()
        if self.transport is None:
            self.transport = SandboxTransport(trust_env=False)
        return ConnectionConfig(api_key=key, domain=url.netloc, protocol=url.scheme, transport=self.transport,
                                use_server_proxy=s.sandbox_use_server_proxy, follow_redirects=False,
                                request_timeout=timedelta(seconds=max(30, s.sandbox_ready_timeout)))

    async def execute(self, user_id, resources, script, args, *, timeout=None, https_inputs=None, authorize=None):
        if not isinstance(script, str) or script not in resources or not script.endswith('.py'):
            raise ValueError('只支持执行已授权的 Python 脚本')
        if not isinstance(args, list) or len(args) > 40 or any(not isinstance(a, str) or len(a) > 2000 for a in args):
            raise ValueError('脚本参数必须为最多 40 个短字符串')
        s = self.settings
        if (timeout is not None and (not math.isfinite(timeout) or timeout <= 0)) or not 0 < s.sandbox_ready_timeout <= 300:
            raise SandboxUnavailable()
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with self.limiter.acquire(user_id) as policy:
                seconds = min(policy.timeout_seconds, timeout) if timeout is not None else policy.timeout_seconds
                connection = self.connection()
                if authorize:
                    await run_blocking(authorize)
                remote = await fetch_inputs(https_inputs or [])
                with user_workspace(s.sandbox_data_dir, user_id) as work:
                    inputs = await run_blocking(collect_inputs, resources, remote, policy.storage_bytes, work)
                    return await self._run(work, connection, inputs, script, args, seconds, authorize, policy)
        finally:
            self.tasks.discard(task)

    async def _run(self, work, connection, inputs, script, args, timeout, authorize, policy):
        s = self.settings
        creating = asyncio.create_task(Sandbox.create(
            s.sandbox_image, connection_config=connection, resource={
                'cpu': f'{policy.cpu:g}', 'memory': f'{policy.memory_mib}Mi', 'ephemeral-storage': f'{policy.storage_mib}Mi'},
            env=ENV.copy(), network_policy=NetworkPolicy(default_action='deny', egress=[]),
            metadata={'avatar-account': work.parent.name[:48], 'avatar-account-suffix': work.parent.name[48:],
                      'avatar-run': work.name.rstrip('_-')},
            timeout=timedelta(seconds=max(120, 2*timeout+s.sandbox_ready_timeout)),
            ready_timeout=timedelta(seconds=s.sandbox_ready_timeout),
            entrypoint=['/bin/sh', '-ec', 'umask 077; mkdir -p /workspace/inputs /workspace/https '
                        '/workspace/outputs /workspace/_runtime /tmp/sandbox-home; exec sleep infinity'],
        ))
        try:
            box = await asyncio.shield(creating)
        except asyncio.CancelledError:
            await finish(asyncio.create_task(destroy_when_created(creating)))
            raise
        except SandboxApiException as exc:
            if exc.status_code in (409, 429):
                raise SandboxExecutionError('沙箱资源暂不可用') from exc
            raise SandboxUnavailable() from exc
        except (SandboxException, OSError, httpx.HTTPError, ValueError) as exc:
            raise SandboxUnavailable() from exc
        try:
            async with asyncio.timeout(timeout):
                try:
                    capacity, _ = await command(box, ['/usr/local/bin/python', '-I', RUNNER, 'guard',
                                                      str(s.sandbox_pids_limit), str(policy.storage_bytes)])
                    if capacity != [str(policy.storage_bytes)]:
                        raise SandboxExecutionError('控制端未落实容器存储配额')
                except SandboxExecutionError as exc:
                    raise SandboxUnavailable() from exc
                with ExitStack() as handles:
                    entries = [WriteEntry(path=GUEST+name, mode=600,
                                          data=handles.enter_context(body.open('rb')) if isinstance(body, Path) else body)
                               for name, body in inputs.items()]
                    await box.files.write_files(entries)
                if authorize:
                    await run_blocking(authorize)
                stdout, stderr = await command(box, ['/usr/local/bin/python', '-I', RUNNER, 'run', script, *args],
                                               user_code=True)
                files = await exported(box, work, policy.storage_bytes)
                return dict(status='success', stdout=stdout, stderr=stderr, error='', files=files)
        except TimeoutError:
            raise SandboxExecutionError(f'沙箱执行超过 {timeout:g} 秒，已终止') from None
        except (SandboxException, httpx.HTTPError) as exc:
            raise SandboxExecutionError('沙箱文件传输失败') from exc
        finally:
            active_error = sys.exception()
            try:
                await finish(asyncio.create_task(destroy(box)))
            except SandboxExecutionError as error:
                if active_error is None:
                    raise
                active_error.add_note(str(error))

    async def healthcheck(self):
        source = b"""import os,socket
from pathlib import Path
import numpy as np
assert os.getuid() != 0
for host in ('1.1.1.1', 'example.com', '169.254.169.254'):
    try:
        socket.create_connection((host, 443), timeout=1).close()
    except OSError:
        continue
    raise RuntimeError('egress reachable')
print(int(np.arange(4).sum()))
Path('outputs/probe.txt').write_bytes(Path('inputs/check.txt').read_bytes())
"""
        result = await self.execute('runtime-check', {'check.py': source, 'inputs/check.txt': b'avatar'},
                                    'check.py', [])
        if result['stdout'] != ['6'] or result['files'] != [{'filename': 'probe.txt', 'data': b'avatar'}]:
            raise SandboxExecutionError('离线计算或文件回传自检失败')
        return {'status': 'ready'}

    async def aclose(self):
        self.closed = True
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.transport is not None:
            await self.transport.aclose()
