"""One deny-egress OpenSandbox container per authorized execution."""
import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
from time import monotonic
from functools import partial
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, nullcontext
from datetime import timedelta
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4
from urllib.parse import urlsplit

import httpx
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.exceptions import SandboxApiException, SandboxError, SandboxException
from opensandbox.models import NetworkPolicy, WriteEntry
from opensandbox.models.execd import ExecutionHandlers

from avatar.core.artifact_limits import MAX_SOURCE_BYTES
from avatar.core.resource_budget import SandboxBudget
from avatar.core.execution import finish_on_cancel, run_blocking
from avatar.sandbox.backend import SandboxExecutionError, SandboxUnavailable, VerifiedInput
from avatar.sandbox.pool import SandboxWarmPool
from avatar.sandbox.https_inputs import fetch_inputs
from avatar.sandbox.limits import (MAX_ENTRIES, MIB, SandboxConcurrencyLimiter, collect_inputs,
                                   user_workspace, validate_exported_files)

GUEST = '/workspace/'
DISK = '/mnt/avatar-disk/workspace/'
RUNTIME = DISK + '_runtime/'
RUNNER = '/opt/avatar/runner.py'
ENV = {'MPLBACKEND': 'Agg', 'HOME': '/tmp/sandbox-home',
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


async def command(box, argv, *, user_code=False, report_nonce=None):
    size = 0
    stdout, stderr = [], []

    async def append(chunks, message):
        nonlocal size
        size += max(1, len(message.text.encode()))
        # A report has its own bounded frame. Check the user text separately after extraction.
        if size > (2 * MIB + 64 if report_nonce else MIB):
            raise SandboxExecutionError('沙箱文字输出超过 1 MiB')
        chunks.append(message.text)

    async def unconfirmed():
        try:
            async with asyncio.timeout(2):
                status = (await box.get_info()).status
        except (SandboxException, httpx.HTTPError, OSError):
            status = None
        if status and any(word in f'{status.reason} {status.message}'.lower()
                          for word in ('oomkilled', 'out of memory', 'out-of-memory')):
            return SandboxExecutionError('沙箱内存超过限制，执行已终止')
        return RuntimeError('沙箱命令已发出，执行回执未确认')

    handlers = ExecutionHandlers(on_stdout=lambda event: append(stdout, event),
                                 on_stderr=lambda event: append(stderr, event), skip_accumulation=True)
    try:
        result = await box.commands.run(argv, handlers=handlers)
    except (SandboxException, httpx.HTTPError, OSError) as exc:
        causes = list(error_chain(exc))
        for cause in causes:
            if isinstance(cause, SandboxExecutionError):
                raise cause from None
        if not user_code and any(isinstance(c, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionRefusedError))
                                 for c in causes):
            raise SandboxUnavailable() from exc
        code = getattr(getattr(exc, 'error', None), 'code', '')
        if user_code and (code in (SandboxError.COMMAND_STREAM_INCOMPLETE, SandboxError.CONNECTION)
                          or any(isinstance(c, (httpx.TransportError, ConnectionError)) for c in causes)
                          or any(isinstance(c, SandboxApiException) and (c.status_code is None or c.status_code >= 500)
                                 for c in causes)):
            raise await unconfirmed() from exc
        raise SandboxExecutionError('沙箱命令执行失败') from exc
    if result.error or result.exit_code != 0:
        if user_code:
            if getattr(result.error, 'name', '') == 'CommandTimeout':
                raise SandboxExecutionError('沙箱执行超时，已终止')
            # Only a clean supervisor exit can authenticate the guest status in its final frame.
            raise await unconfirmed()
        detail = ''.join(stderr)[-1600:] or str(getattr(result.error, 'value', ''))[:1600]
        raise SandboxExecutionError(f'沙箱执行失败（退出码 {result.exit_code}）{detail}')
    body, errors = ''.join(stdout), ''.join(stderr)
    if report_nonce is None:
        return body.splitlines(), errors.splitlines()
    body, found, frame = body.rpartition('\nAVATAR-REPORT-' + report_nonce + ' ')
    if not found or len(frame.encode()) > MIB:
        raise RuntimeError('沙箱操作已执行，产物回执未确认')
    if len(body.encode()) + len(errors.encode()) > MIB:
        raise SandboxExecutionError('沙箱文字输出超过 1 MiB')
    try:
        report = json.loads(frame)
    except json.JSONDecodeError as exc:
        raise RuntimeError('沙箱操作已执行，产物回执未确认') from exc
    if report == {'error': 'oom'}:
        raise SandboxExecutionError('沙箱内存超过限制，执行已终止')
    code = report.get('exit_code') if isinstance(report, dict) else None
    if type(code) is int and 0 < code <= 255 and set(report) == {'exit_code'}:
        return body.splitlines(), errors.splitlines(), code, []
    if type(code) is not int or code != 0 or set(report) != {'exit_code', 'files'} or not isinstance(report['files'], list):
        raise RuntimeError('沙箱操作已执行，产物回执未确认')
    return body.splitlines(), errors.splitlines(), code, report['files']


async def download(box, path, target, maximum):
    size = 0
    async with aclosing(await box.files.read_bytes_stream(path)) as stream:
        with target.open('xb') as output:
            target.chmod(0o600)
            async for chunk in stream:
                size += len(chunk)
                if size > maximum:
                    raise RuntimeError('沙箱操作已执行，产物大小与清单不符，回执未确认')
                output.write(chunk)
    return await run_blocking(target.read_bytes)


async def exported(box, workspace, maximum, previous, copies, listing):
    if len(listing) > MAX_ENTRIES:
        raise SandboxExecutionError('沙箱产物清单无效')
    current = {}
    changed = []
    total = delta = inline_size = 0
    for row in listing:
        if not isinstance(row, list) or len(row) not in (3, 4):
            raise SandboxExecutionError('沙箱产物记录无效')
        name, size, digest = row[:3]
        if not isinstance(name, str):
            raise SandboxExecutionError('沙箱产物路径无效')
        path = PurePosixPath(name)
        if (not path.parts or path.is_absolute() or '..' in path.parts or str(path) != name or name in current
                or chr(92) in name or type(size) is not int or not 0 <= size <= maximum
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
            raise SandboxExecutionError('沙箱产物路径、大小或摘要无效')
        inline = None
        if len(row) == 4:
            inline_size += size
            if size > 4096 or inline_size > 32768 or not isinstance(row[3], str) or len(row[3]) != 4 * ((size+2)//3):
                raise SandboxExecutionError('沙箱内联产物超限')
            try:
                inline = base64.b64decode(row[3], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise SandboxExecutionError('沙箱内联产物编码无效') from exc
        total += size
        current[name] = (size, digest)
        if previous.get(name) != current[name]:
            delta += size
            changed.append((path, size, digest, inline))
    if total > maximum:
        raise SandboxExecutionError('沙箱生成文件总量超限')
    if delta > MAX_SOURCE_BYTES:
        raise SandboxExecutionError('单次会话交付的生成文件合计不能超过 100 MiB')
    files = []
    async with AsyncExitStack() as stack:
        folder = None
        for index, (path, size, digest, data) in enumerate(changed):
            if data is None:
                if folder is None:
                    await stack.enter_async_context(copies)
                    folder = stack.enter_context(workspace())
                data = await download(box, GUEST+'outputs/'+str(path), folder/str(index), size)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError('沙箱操作已执行，产物长度或摘要不符，回执未确认')
            files.append((path.name, data))
    return validate_exported_files(files, maximum), current


async def destroy(box):
    try:
        for attempt in range(3):
            try:
                async with asyncio.timeout(30):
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


def lease_labels(user, run):
    account = hashlib.sha256(user.encode()).hexdigest() if user is not None else '0' * 64
    run_hash = hashlib.sha256(run.encode()).hexdigest()[:48] if run is not None else 'warm'
    return {'avatar-account': account[:48], 'avatar-account-suffix': account[48:], 'avatar-run': run_hash}


class OpenSandboxBackend:
    def __init__(self, settings):
        self.settings = settings
        self._runner_prefix = ['/usr/local/bin/python', '-I', RUNNER]
        if settings.sandbox_managed:
            self._runner_prefix.append('--managed-unix-ipc')
        self.limiter = SandboxConcurrencyLimiter(SandboxBudget.from_settings(settings))
        self.transport = None
        self.control = None
        self.tasks = set()
        self.sessions = set()
        self.copies = asyncio.Semaphore(2)
        self.closed = False
        self.pool = SandboxWarmPool(settings, self.policy, create=self._create, claim=self._claim, destroy=destroy)

    @property
    def policy(self):
        return self.limiter.policy

    def configure(self, policy):
        self.limiter.configure(policy)
        self.pool.configure(policy)

    async def start(self, pressure_provider=None):
        if self.settings.sandbox_enabled:
            self.pool.pressure = pressure_provider
            await self.pool.start()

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
            self.transport = SandboxTransport(trust_env=False, limits=httpx.Limits(
                max_connections=256, max_keepalive_connections=64, keepalive_expiry=30))
        return ConnectionConfig(api_key=key, domain=url.netloc, protocol=url.scheme, transport=self.transport,
                                use_server_proxy=s.sandbox_use_server_proxy, follow_redirects=False,
                                request_timeout=timedelta(seconds=max(30, s.sandbox_ready_timeout)))

    async def _create(self, policy, ttl, user, run):
        s = self.settings
        started = monotonic()
        try:
            box = await Sandbox.create(
                s.sandbox_image, connection_config=self.connection(), resource={
                    'cpu': f'{policy.cpu:g}', 'memory': f'{policy.memory_mib}Mi',
                    'ephemeral-storage': f'{policy.storage_mib}Mi'},
                env=ENV.copy(), network_policy=NetworkPolicy(default_action='deny', egress=[]),
                metadata=lease_labels(user, run), timeout=timedelta(seconds=ttl),
                ready_timeout=timedelta(seconds=s.sandbox_ready_timeout),
                entrypoint=['/bin/sh', '-ec', 'umask 077; mkdir -p /tmp/sandbox-home /tmp/matplotlib; '
                            'ln -s /opt/avatar/mpl-cache/fontlist-v*.json /tmp/matplotlib/; exec sleep infinity'],
            )
        except SandboxApiException as exc:
            if exc.status_code in (409, 429, 507):
                raise SandboxExecutionError('沙箱容量暂不可用') from exc
            raise SandboxUnavailable() from exc
        except (SandboxException, OSError, httpx.HTTPError, ValueError) as exc:
            raise SandboxUnavailable() from exc
        try:
            async with asyncio.timeout(s.sandbox_ready_timeout):
                capacity, _ = await command(box, [*self._runner_prefix, 'guard',
                                                  str(s.sandbox_pids_limit), str(policy.storage_bytes)])
                if capacity != [f'avatar-report-v2 {policy.storage_bytes}']:
                    raise SandboxUnavailable()
        except BaseException as exc:
            await finish_on_cancel(destroy(box))
            if isinstance(exc, (SandboxExecutionError, TimeoutError)):
                raise SandboxUnavailable() from exc
            raise
        box._avatar_expires = started + ttl
        return box

    async def _control_put(self, box, action, *, headers=None, **payload):
        config = box.connection_config
        if self.control is None:
            self.control = httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                                             timeout=config.request_timeout.total_seconds())
        endpoint = f'{config.get_base_url()}/sandboxes/{UUID(box.id)}/{action}'
        headers = {**(headers or {}), 'OPEN-SANDBOX-API-KEY': config.get_api_key()}
        response = await self.control.put(endpoint, headers=headers, **payload)
        if response.status_code in (401, 403):
            raise SandboxExecutionError('控制端拒绝平台身份或租约权限，未发送执行命令')
        if response.status_code in (404, 410) and action != 'avatar-lease':
            raise SandboxExecutionError('沙箱租约已过期，未发送执行命令')
        if response.status_code == 409:
            raise SandboxExecutionError('沙箱租约或步骤文件冲突，未发送执行命令')
        if response.status_code == 413:
            raise SandboxExecutionError('步骤文件大小超限，未发送执行命令')
        # Preserve a missing warm lease status so the pool can replace it with a cold instance.
        response.raise_for_status()
        if response.status_code != 204:
            raise SandboxExecutionError('控制端未确认沙箱请求')

    async def _claim(self, box, account, run, ttl):
        labels = lease_labels(account, run)
        if self.settings.sandbox_managed:
            await self._control_put(box, 'avatar-lease', json=labels)
        else:
            info = await box.patch_metadata(labels)
            metadata = info.metadata or {}
            if any(metadata.get(key) != value for key, value in labels.items()):
                raise SandboxExecutionError('外部控制端未确认账户和任务的租约')
        started = monotonic()
        if getattr(box, '_avatar_expires', 0.) < started + ttl:
            await box.renew(timedelta(seconds=ttl))
            box._avatar_expires = started + ttl

    async def open_session(self, user_id, run_id):
        if self.closed or not 0 < self.settings.sandbox_ready_timeout <= 300:
            raise SandboxUnavailable()
        if not isinstance(user_id, str) or not user_id or not isinstance(run_id, str) or not run_id:
            raise ValueError('沙箱需要账户和任务编号')
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            slots = self.limiter.acquire(user_id)
            policy = await slots.__aenter__()
            try:
                ttl = max(120, 2 * policy.timeout_seconds + self.settings.sandbox_ready_timeout)
                box = await self.pool.acquire(user_id, run_id, policy, ttl)
                try:
                    session = RunSession(self, box, slots, policy, ttl, user_id, run_id)
                    self.sessions.add(session)
                    return session
                except BaseException:
                    self.pool.discard(box)
                    raise
            except BaseException:
                await slots.__aexit__(None, None, None)
                raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (409, 429, 507):
                raise SandboxExecutionError('沙箱容量或租约暂不可用') from exc
            raise SandboxUnavailable() from exc
        except (SandboxException, httpx.HTTPError) as exc:
            raise SandboxUnavailable() from exc
        finally:
            self.tasks.discard(task)

    async def execute(self, user_id, resources, script, args, *, timeout=None, https_inputs=None, authorize=None):
        if not isinstance(script, str) or script not in resources or not script.endswith('.py'):
            raise ValueError('只支持执行已授权的 Python 脚本')
        if authorize:
            await run_blocking(authorize)
        session = await self.open_session(user_id, uuid4().hex)
        try:
            await session.sync_inputs(resources, https_inputs)
            return await session.run_python(script, args, timeout=timeout, authorize=authorize)
        finally:
            await session.aclose()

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
        session = await self.open_session('runtime-check', uuid4().hex)
        healthy = False
        try:
            await session.sync_inputs({'check.py': source, 'inputs/check.txt': b'avatar'})
            result = await session.run_python('check.py', [])
            if (result['status'] != 'success' or result['stdout'] != ['6']
                    or result['files'] != [{'filename': 'probe.txt', 'data': b'avatar'}]):
                raise SandboxExecutionError('离线计算或文件回传自检失败')
            shell = await session.run_bash('cat outputs/probe.txt')
            if shell['status'] != 'success' or shell['stdout'] != ['avatar'] or shell['files']:
                raise SandboxExecutionError('跨步骤命令沙箱与增量交付自检失败')
            healthy = True
            return {'status': 'ready'}
        finally:
            await session.aclose(completed=healthy)

    async def aclose(self):
        self.closed = True
        tasks = list(self.tasks - {asyncio.current_task()})
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for session in list(self.sessions):
            await session.aclose()
        await self.pool.aclose()
        if self.control is not None:
            await self.control.aclose()
        elif self.transport is not None:
            await self.transport.aclose()


class RunSession:
    def __init__(self, backend, box, slots, policy, ttl, user_id, run_id):
        self.backend = backend
        self.box = box
        self.slots = slots
        self.policy = policy
        self.ttl = ttl
        self.expires = box._avatar_expires
        self.confirmed = False
        self.workspace = partial(user_workspace, backend.settings.sandbox_data_dir, user_id)
        identity = lease_labels(user_id, run_id)
        self.code_headers = {'Content-Type': 'application/octet-stream',
                             'X-Avatar-Account': identity['avatar-account'] + identity['avatar-account-suffix'],
                             'X-Avatar-Run': identity['avatar-run']}
        self.inputs = {}
        self.scripts = {}
        self.outputs = {}
        self.operation = None
        self.idle = asyncio.Event()
        self.closed = False

    @asynccontextmanager
    async def _step(self, timeout=None):
        if self.closed:
            raise SandboxUnavailable()
        if self.operation is not None:
            raise SandboxExecutionError('当前沙箱步骤尚未结束')
        self.confirmed = False
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            await self.aclose()
            raise ValueError('沙箱超时须为正数')
        seconds = self.policy.timeout_seconds if timeout is None else min(timeout, self.policy.timeout_seconds)
        task = asyncio.current_task()
        self.operation = task
        self.idle.clear()
        self.backend.tasks.add(task)
        try:
            async with asyncio.timeout(seconds):
                if self.expires - monotonic() < seconds + 15:
                    await self.box.renew(timedelta(seconds=self.ttl))
                    self.expires = monotonic() + self.ttl
                yield
        except BaseException as exc:
            await self.aclose()
            if isinstance(exc, TimeoutError):
                raise SandboxExecutionError(f'沙箱执行超过 {seconds:g} 秒，已终止') from None
            if isinstance(exc, (SandboxException, httpx.HTTPError)):
                raise SandboxExecutionError('沙箱文件传输失败') from exc
            raise
        finally:
            self.backend.tasks.discard(task)
            self.operation = None
            self.idle.set()

    async def _write_code(self, nonce, kind, data):
        await self.backend._control_put(self.box, f'avatar-code/{nonce}/{kind}', headers=self.code_headers,
                                        content=data)

    async def sync_inputs(self, resources, https_inputs=None):
        async with self._step():
            remote = await fetch_inputs(https_inputs or [], self.backend.settings.sandbox_https_resources)
            if len(resources) + len(remote) > MAX_ENTRIES:
                raise ValueError('沙箱输入超过 512 个文件')
            pending = {}
            remaining = self.policy.storage_bytes
            for name, source in resources.items():
                if (isinstance(name, str) and name.startswith('inputs/') and isinstance(source, VerifiedInput)
                        and source.digest is not None and self.inputs.get(name) == source.digest):
                    remaining -= source.size
                else:
                    pending[name] = source
            if remaining < 0:
                raise ValueError('输入文件超出单容器存储上限')
            staging = self.workspace() if any(isinstance(i, VerifiedInput) for i in pending.values()) else nullcontext()
            with staging as folder:
                inputs = await run_blocking(collect_inputs, pending, remote, remaining, folder)
                nonce = uuid4().hex
                step_root = RUNTIME + nonce + '/'
                scripts = {}
                entries = []
                replace = []
                with ExitStack() as handles:
                    for name, data in inputs.items():
                        stable = name.startswith(('inputs/', 'https/'))
                        path = DISK + name if stable else step_root + name
                        if not stable:
                            scripts[name] = path
                        digest = None
                        source = resources.get(name)
                        if isinstance(source, VerifiedInput):
                            digest = source.digest
                        if stable and not digest:
                            if isinstance(data, Path):
                                with data.open('rb') as stream:
                                    digest = (await run_blocking(hashlib.file_digest, stream, 'sha256')).hexdigest()
                            else:
                                digest = hashlib.sha256(data).hexdigest()
                        if stable and name in self.inputs:
                            if digest == self.inputs[name]:
                                continue
                            replace.append(path)
                        if stable:
                            self.inputs[name] = digest
                        body = handles.enter_context(data.open('rb')) if isinstance(data, Path) else data
                        entries.append(WriteEntry(path=path, mode=400, data=body))
                    if replace:
                        await self.box.files.delete_files(replace)
                    if (self.backend.settings.sandbox_managed and len(entries) == 1
                            and entries[0].path == step_root + '__task__.py'
                            and isinstance(entries[0].data, bytes) and len(entries[0].data) <= 96*1024):
                        await self._write_code(nonce, 'python', entries[0].data)
                    elif entries:
                        await self.box.files.write_files(entries)
                self.scripts = scripts

    async def _result(self, argv, nonce, authorize):
        if authorize:
            await run_blocking(authorize)
        stdout, stderr, code, listing = await command(self.box, [*self.backend._runner_prefix, *argv],
                                                      user_code=True, report_nonce=nonce)
        if code:
            if authorize:
                await run_blocking(authorize)
            return dict(status='error', exit_code=code, stdout=stdout, stderr=stderr,
                        error=f'沙箱命令退出码 {code}', files=[])
        try:
            files, current = await exported(self.box, self.workspace, self.policy.storage_bytes,
                                            self.outputs, self.backend.copies, listing)
        except (httpx.HTTPError, SandboxException, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError('沙箱操作已执行，产物回执未确认') from exc
        if authorize:
            await run_blocking(authorize)
        self.outputs = current
        self.confirmed = True
        return dict(status='success', exit_code=0, stdout=stdout, stderr=stderr, error='', files=files)

    async def run_python(self, script, args, *, timeout=None, authorize=None):
        async with self._step(timeout):
            if not isinstance(script, str) or script not in self.scripts or not script.endswith('.py'):
                raise ValueError('只支持执行本步已授权的 Python 脚本')
            if not isinstance(args, list) or len(args) > 40 or any(not isinstance(a, str) or len(a) > 2000 for a in args):
                raise ValueError('脚本参数必须为最多 40 个短字符串')
            nonce = uuid4().hex
            return await self._result(['run-report', self.scripts[script], nonce, *args], nonce, authorize)

    async def run_bash(self, command, *, workdir='.', timeout=None, authorize=None):
        from avatar.sandbox.bash_policy import validate_bash
        async with self._step(timeout):
            validate_bash(command, workdir)
            nonce = uuid4().hex
            path = RUNTIME + 'cmd-' + nonce + '.sh'
            if self.backend.settings.sandbox_managed:
                await self._write_code(nonce, 'bash', command.encode())
            else:
                await self.box.files.write_files([WriteEntry(path=path, mode=400, data=command.encode())])
            return await self._result(['bash-report', workdir, path, nonce], nonce, authorize)

    async def aclose(self, *, completed=True):
        if self.closed:
            return
        self.closed = True
        completed = (completed and self.confirmed and self.operation is None and not self.backend.closed
                     and not asyncio.current_task().cancelling() and self.expires > monotonic())
        try:
            if self.operation is not None and self.operation is not asyncio.current_task():
                self.operation.cancel()
                await finish_on_cancel(self.idle.wait())
        finally:
            self.backend.sessions.discard(self)
            self.backend.pool.discard(self.box, completed=completed)
            await self.slots.__aexit__(None, None, None)
