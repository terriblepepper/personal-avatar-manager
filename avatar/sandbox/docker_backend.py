"""One deny-egress Docker container per authorized execution."""
import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
from time import monotonic
from functools import partial
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

import httpx
from avatar.core.artifact_limits import MAX_SOURCE_BYTES
from avatar.core.resource_budget import SandboxBudget
from avatar.core.execution import finish_on_cancel, run_blocking
from avatar.sandbox.backend import SandboxExecutionError, SandboxUnavailable, VerifiedInput
from avatar.sandbox.pool import SandboxWarmPool
from avatar.sandbox.https_inputs import fetch_inputs
from avatar.sandbox.limits import (MAX_ENTRIES, MIB, SandboxConcurrencyLimiter, collect_inputs,
                                   user_workspace, validate_exported_files)

RUNTIME = '_runtime/'


def owner(user, run):
    return {'X-Avatar-Account': hashlib.sha256(user.encode()).hexdigest(),
            'X-Avatar-Run': hashlib.sha256(run.encode()).hexdigest()[:48]}


@dataclass
class Box:
    id: str
    _avatar_expires: float
    owner: dict | None = None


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
        if not (request.method == 'GET' and request.url.path.endswith('/output') and response.is_success):
            response.stream = BoundedStream(response.stream)
        return response


def confirmed(response):
    if response.status_code in (401, 403):
        raise SandboxExecutionError('控制端拒绝平台身份或租约权限，未发送执行命令')
    if response.status_code in (404, 410):
        raise SandboxExecutionError('沙箱租约已过期，未发送执行命令')
    if response.status_code == 409:
        raise SandboxExecutionError('沙箱租约或步骤文件冲突，未发送执行命令')
    if response.status_code == 413:
        raise SandboxExecutionError('步骤文件大小超限，未发送执行命令')
    if response.status_code != 204:
        raise SandboxExecutionError('控制端未确认沙箱请求')


async def command(client, box, argv, report_nonce):
    try:
        response = await client.post(f'/boxes/{box.id}/execute', headers=box.owner, json=argv, timeout=None)
        if response.status_code == 507:
            raise SandboxExecutionError('沙箱内存超过限制，执行已终止')
        if response.status_code == 413:
            raise SandboxExecutionError('沙箱文字输出超过 1 MiB')
        response.raise_for_status()
        result = response.json()
        body, errors = result['stdout'], result['stderr']
        if (type(result['status']) is not int or result['status'] != 0
                or not isinstance(body, str) or not isinstance(errors, str)):
            raise ValueError('invalid execution result')
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError('沙箱命令已发出，执行回执未确认') from exc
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


async def download(client, box, path, target, maximum):
    size = 0
    async with client.stream('GET', f'/boxes/{box.id}/output', params={'path': str(path)},
                             headers=box.owner) as stream:
        stream.raise_for_status()
        with target.open('xb') as output:
            target.chmod(0o600)
            async for chunk in stream.aiter_bytes():
                size += len(chunk)
                if size > maximum:
                    raise RuntimeError('沙箱操作已执行，产物大小与清单不符，回执未确认')
                output.write(chunk)
    return await run_blocking(target.read_bytes)


async def exported(client, box, workspace, maximum, previous, copies, listing):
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
                data = await download(client, box, path, folder/str(index), size)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise RuntimeError('沙箱操作已执行，产物长度或摘要不符，回执未确认')
            files.append((path.name, data))
    return validate_exported_files(files, maximum), current


class DockerBackend:
    def __init__(self, settings):
        self.settings = settings
        self.limiter = SandboxConcurrencyLimiter(SandboxBudget.from_settings(settings))
        self.control = None
        self.tasks = set()
        self.sessions = set()
        self.copies = asyncio.Semaphore(2)
        self.closed = False
        self.pool = SandboxWarmPool(settings, self.policy, create=self._create, claim=self._claim, destroy=self._destroy)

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
        if self.closed or not s.sandbox_enabled or s.sandbox_network_policy != 'deny':
            raise SandboxUnavailable()
        if self.control is None:
            path = s.sandbox_data_dir / 'docker.sock'
            transport = SandboxTransport(uds=min(str(path), os.path.relpath(path), key=len), limits=httpx.Limits(
                max_connections=256, max_keepalive_connections=64, keepalive_expiry=30))
            self.control = httpx.AsyncClient(transport=transport, base_url='http://sandbox',
                                             timeout=max(30, s.sandbox_ready_timeout))
        return self.control

    async def _create(self, policy, ttl, user, run):
        started = monotonic()
        headers = owner(user, run) if user is not None else None
        try:
            async with asyncio.timeout(self.settings.sandbox_ready_timeout):
                response = await self.connection().post('/boxes', headers=headers,
                    json={'budget': policy.model_dump(), 'ttl': ttl, 'image': self.settings.sandbox_image})
            if response.status_code in (409, 429, 507):
                raise SandboxExecutionError('沙箱容量暂不可用')
            response.raise_for_status()
            return Box(str(UUID(response.json()['id'])), started + ttl, headers)
        except (OSError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise SandboxUnavailable() from exc

    async def _claim(self, box, account, run, ttl):
        headers = owner(account, run)
        started = monotonic()
        response = await self.connection().put(f'/boxes/{box.id}/lease', headers=headers, params={'ttl': ttl})
        if response.status_code in (404, 410):
            response.raise_for_status()
        confirmed(response)
        box.owner = headers
        box._avatar_expires = started + ttl

    async def _destroy(self, box):
        for attempt in range(3):
            try:
                response = await self.control.delete(f'/boxes/{box.id}', headers=box.owner, timeout=30)
                if response.status_code in (204, 404, 410):
                    return
                response.raise_for_status()
                raise OSError('回收未确认')
            except (httpx.HTTPError, OSError) as exc:
                if attempt == 2:
                    raise SandboxExecutionError('容器回收尚未确认，控制端将按 TTL 回收') from exc
                await asyncio.sleep(.2 * (attempt + 1))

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
                    session = RunSession(self, box, slots, policy, ttl, user_id)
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
        except httpx.HTTPError as exc:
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


class RunSession:
    def __init__(self, backend, box, slots, policy, ttl, user_id):
        self.backend = backend
        self.box = box
        self.slots = slots
        self.policy = policy
        self.ttl = ttl
        self.expires = box._avatar_expires
        self.confirmed = False
        self.workspace = partial(user_workspace, backend.settings.sandbox_data_dir, user_id)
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
                    started = monotonic()
                    confirmed(await self.backend.control.put(f'/boxes/{self.box.id}/lease',
                                                             headers=self.box.owner, params={'ttl': self.ttl}))
                    self.expires = started + self.ttl
                yield
        except BaseException as exc:
            await self.aclose()
            if isinstance(exc, TimeoutError):
                raise SandboxExecutionError(f'沙箱执行超过 {seconds:g} 秒，已终止') from None
            if isinstance(exc, httpx.HTTPError):
                raise SandboxExecutionError('沙箱文件传输失败') from exc
            raise
        finally:
            self.backend.tasks.discard(task)
            self.operation = None
            self.idle.set()

    async def _upload(self, path, data):
        async def chunks():
            with data.open('rb') as stream:
                while chunk := await run_blocking(stream.read, MIB):
                    yield chunk

        size = data.stat().st_size if isinstance(data, Path) else len(data)
        response = await self.backend.control.put(f'/boxes/{self.box.id}/input',
            headers={**self.box.owner, 'Content-Length': str(size)}, params={'path': path},
            content=chunks() if isinstance(data, Path) else data)
        confirmed(response)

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
                for name, data in inputs.items():
                    stable = name.startswith(('inputs/', 'https/'))
                    path = name if stable else step_root + name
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
                    if stable and self.inputs.get(name) == digest:
                        continue
                    await self._upload(path, data)
                    if stable:
                        self.inputs[name] = digest
                self.scripts = scripts

    async def _result(self, argv, nonce, authorize):
        if authorize:
            await run_blocking(authorize)
        stdout, stderr, code, listing = await command(self.backend.control, self.box, argv, nonce)
        if code:
            if authorize:
                await run_blocking(authorize)
            return dict(status='error', exit_code=code, stdout=stdout, stderr=stderr,
                        error=f'沙箱命令退出码 {code}', files=[])
        try:
            files, current = await exported(self.backend.control, self.box, self.workspace, self.policy.storage_bytes,
                                            self.outputs, self.backend.copies, listing)
        except (httpx.HTTPError, OSError, json.JSONDecodeError) as exc:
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
            await self._upload(path, command.encode())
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
