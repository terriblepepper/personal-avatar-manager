"""Local Docker controller. Only the fixed runner protocol crosses the private Unix socket."""
import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import errno
from hashlib import sha256
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field
import uvicorn

from avatar.core.resource_budget import SandboxBudget
from disk import MIB, POOL_ACCOUNT, RunDisks, private_directory


LOG = logging.getLogger(__name__)
WORK = '/mnt/avatar-disk/workspace/'
RUNNER = ('/usr/local/bin/python', '-I', '/opt/avatar/runner.py', '--managed-unix-ipc')
BOOT = ('umask 077; mkdir -p /tmp/sandbox-home /tmp/matplotlib; '
        'ln -s /opt/avatar/mpl-cache/fontlist-v*.json /tmp/matplotlib/; exec /bin/sleep infinity')


def create_ipc_marker(root):
    target = root / 'managed-unix-ipc-v1'
    with NamedTemporaryFile(dir=root, prefix='.managed-ipc-', delete=False) as tmp:
        try:
            tmp.write(b'avatar-managed-unix-ipc-v1\n')
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o444)
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return target


def container_flags(root, disk, budget, pids):
    flags = ['--network=none', '--ipc=none', '--read-only', '--cap-drop=ALL',
             '--security-opt=no-new-privileges', '--log-driver=none', '--pull=never',
             f'--user={os.getuid()}:{os.getgid()}', f'--cpus={budget.cpu:g}', f'--pids-limit={pids}',
             f'--memory={budget.memory_mib}m', f'--memory-swap={budget.memory_mib}m',
             '--env=PATH=/usr/local/bin:/usr/bin:/bin', '--env=OPENBLAS_NUM_THREADS=1',
             '--mount', f'type=bind,src={disk},dst=/mnt/avatar-disk,readonly,bind-recursive=writable']
    wheels = root / 'wheelhouse'
    if wheels.exists() or wheels.is_symlink():
        if (wheels.is_symlink() or not wheels.is_dir() or wheels.stat().st_uid != os.getuid()
                or wheels.stat().st_mode & 0o022):
            raise ValueError('离线软件包目录的路径、权限或归属无效')
        flags.extend(['--mount', f'type=bind,src={wheels},dst=/opt/wheelhouse,readonly,bind-recursive=disabled'])
    else:
        flags.extend(['--mount', f'type=bind,src={root}/managed-unix-ipc-v1,dst=/run/avatar-managed-ipc-v1,readonly'])
    return flags


def guard_args(budget, pids):
    return 'guard', str(pids), str(budget.storage_bytes), str(budget.cpu), str(budget.memory_mib * MIB)


def inspect_image(name):
    image = json.loads(subprocess.check_output(['docker', 'image', 'inspect', name], timeout=15))[0]
    cfg = image['Config']
    if cfg.get('Volumes') or cfg.get('Healthcheck') or cfg.get('Entrypoint'):
        raise RuntimeError('执行镜像禁止额外卷、健康命令及自定义启动入口')
    # Read bytes from a stopped container. No guest executable participates in attestation.
    probe = subprocess.check_output(['docker', 'create', '--pull=never', '--network=none', '--read-only',
                                     '--cap-drop=ALL', image['Id'], '/bin/true'], text=True, timeout=30).strip()
    try:
        with TemporaryDirectory() as tmp:
            for filename in ('runner.py', 'runner_limits.py', 'runner_metadata.py'):
                subprocess.run(['docker', 'cp', f'{probe}:/opt/avatar/{filename}', tmp], check=True, timeout=15)
                path = Path(tmp) / filename
                if path.is_symlink() or path.read_bytes() != Path(__file__).with_name(filename).read_bytes():
                    raise RuntimeError('沙箱镜像协议不匹配，请重建镜像：' + filename)
    finally:
        subprocess.run(['docker', 'rm', '-f', probe], check=True, timeout=15)
    return image['Id']


class Provision(BaseModel):
    budget: SandboxBudget
    image: str
    ttl: float = Field(gt=0, le=86400)


@dataclass
class Lease:
    container: str
    owner: tuple
    expires: float
    budget: SandboxBudget
    busy: bool = False
    removing: bool = False


def identity(request):
    account = request.headers.get('X-Avatar-Account', '')
    run = request.headers.get('X-Avatar-Run', '')
    if not account and not run:
        return POOL_ACCOUNT, ''
    if (not re.fullmatch('[0-9a-f]{64}', account) or account == POOL_ACCOUNT
            or not re.fullmatch('[0-9a-f]{48}', run)):
        raise HTTPException(403)
    return account, run


async def docker(*args):
    result = await asyncio.to_thread(subprocess.run, ['docker', *args], capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(result.stderr[:512])
    return result.stdout.strip()


async def runner(container, *args, stream=None, limit=2*MIB+64):
    proc = await asyncio.create_subprocess_exec(
        'docker', 'exec', '-i', container, *RUNNER, *args, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    remaining = limit

    async def read(pipe):
        nonlocal remaining
        chunks = []
        while chunk := await pipe.read(65536):
            remaining -= len(chunk)
            if remaining < 0:
                raise HTTPException(413)
            chunks.append(chunk)
        return b''.join(chunks)

    async def send():
        try:
            if stream is not None:
                async for block in stream:
                    proc.stdin.write(block)
                    await proc.stdin.drain()
        finally:
            proc.stdin.close()

    tasks = [asyncio.create_task(coro) for coro in (read(proc.stdout), read(proc.stderr), send())]
    try:
        out, err, _ = await asyncio.gather(*tasks)
        return await proc.wait(), out, err
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            # Drain the bounded pipes after stopping the CLI, even on oversized output.
            await proc.communicate()


def application(root, image, pids, storage):
    scope = 'avatar.docker=' + sha256(os.fsencode(root)).hexdigest()
    disks = RunDisks(root)
    boxes = {}
    outputs = asyncio.Semaphore(2)

    async def remove(key):
        box = boxes.get(key)
        if not box or box.removing:
            return
        box.expires = 0
        box.removing = True
        try:
            if box.container:
                try:
                    await docker('rm', '-f', box.container)
                except RuntimeError:
                    if await docker('ps', '-aq', '--filter', 'id=' + box.container):
                        raise
            await asyncio.to_thread(disks.release, key)
            boxes.pop(key, None)
        finally:
            box.removing = False

    async def sweep():
        while True:
            await asyncio.sleep(2)
            for key, box in list(boxes.items()):
                if box.expires <= monotonic():
                    try:
                        await remove(key)
                    except Exception:
                        LOG.exception('沙箱到期回收失败，将重试')

    @asynccontextmanager
    async def lifespan(app):
        image_id = await asyncio.to_thread(inspect_image, image)
        app.state.image_id = image_id
        # No client can resume an unconfirmed execution after a controller restart.
        previous = await docker('ps', '-aq', '--no-trunc', '--filter', 'label=' + scope)
        if previous:
            await docker('rm', '-f', *previous.splitlines())
        await asyncio.to_thread(disks.recover, set())
        create_ipc_marker(root)
        disks.start(storage * MIB)
        worker = asyncio.create_task(sweep())
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            try:
                await asyncio.gather(*(remove(key) for key in list(boxes)))
            finally:
                await asyncio.to_thread(disks.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/health')
    async def health():
        return {'status': 'ready'}

    @app.post('/boxes')
    async def create(request: Request, spec: Provision):
        if spec.image != image:
            raise HTTPException(409)
        owner = identity(request)
        key = str(uuid4())
        box = Lease('', owner, monotonic() + spec.ttl, spec.budget)
        try:
            disk = await asyncio.to_thread(disks.create, key, owner[0], spec.budget.storage_bytes)
            if owner[1]:
                await asyncio.to_thread(disks.claim, key, *owner)
            flags = container_flags(root, disk, spec.budget, pids)
            box.container = await docker('create', '--name', 'avatar-' + key, '--label', scope, *flags,
                                         app.state.image_id, '/bin/sh', '-ec', BOOT)
            await docker('start', box.container)
            async with asyncio.timeout(30):
                status, out, err = await runner(box.container, *guard_args(spec.budget, pids))
            if status or out.strip() != f'avatar-report-v2 {spec.budget.storage_bytes}'.encode():
                raise RuntimeError('沙箱预检失败：' + err.decode(errors='replace')[-1600:])
            boxes[key] = box
            if await request.is_disconnected():
                raise HTTPException(408)
            return {'id': key}
        except BaseException as exc:
            boxes[key] = box
            await remove(key)
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise HTTPException(507) from exc
            raise

    def owned(key, request, *, claim=False):
        box = boxes.get(key)
        if not box or box.removing or box.expires <= monotonic():
            raise HTTPException(404)
        if box.owner != identity(request) and not (claim and not box.owner[1]):
            raise HTTPException(403)
        return box

    @app.delete('/boxes/{key}')
    async def delete(key: str, request: Request):
        owned(key, request)
        await remove(key)
        return Response(status_code=204)

    @asynccontextmanager
    async def operation(key, request, *, claim=False):
        box = owned(key, request, claim=claim)
        if box.busy or not request.headers.get('X-Avatar-Run'):
            raise HTTPException(409)
        box.busy = True
        try:
            yield box
        finally:
            box.busy = False

    @app.put('/boxes/{key}/lease')
    async def claim(key: str, request: Request, ttl: float):
        if not 0 < ttl <= 86400:
            raise HTTPException(400)
        async with operation(key, request, claim=True) as box:
            owner = identity(request)
            if owner != box.owner:
                await asyncio.to_thread(disks.claim, key, *owner)
                box.owner = owner
            box.expires = monotonic() + ttl
            return Response(status_code=204)

    @app.put('/boxes/{key}/input')
    async def upload(key: str, path: str, request: Request):
        async with operation(key, request) as box:
            length = int(request.headers.get('content-length', -1))
            if not 0 <= length <= box.budget.storage_bytes:
                raise HTTPException(413)
            short = re.fullmatch(r'_runtime/(?:cmd-([a-f0-9]{32})\.sh|([a-f0-9]{32})/__task__\.py)', path)
            if short and 0 < length <= 96*1024:
                body = await request.body()
                await asyncio.to_thread(disks.write_code, key, *box.owner, short[1] or short[2],
                                        'bash' if short[1] else 'python', body)
            else:
                status, _, _ = await runner(box.container, 'input', path, str(length), stream=request.stream())
                if status:
                    raise HTTPException(409)
            return Response(status_code=204)

    @app.post('/boxes/{key}/execute')
    async def execute(key: str, request: Request, argv: list[str]):
        async with operation(key, request) as box:
            if not argv or not ((argv[0] == 'run-report' and 3 <= len(argv) <= 43)
                                or (argv[0] == 'bash-report' and len(argv) == 4)):
                raise HTTPException(400)
            index = 1 if argv[0] == 'run-report' else 2
            source = PurePosixPath(argv[index])
            if source.parts[:1] != ('_runtime',) or '..' in source.parts:
                raise HTTPException(400)
            argv[index] = WORK + str(source)
            try:
                async with asyncio.timeout(box.budget.timeout_seconds + 5):
                    status, out, err = await runner(box.container, *argv)
            except BaseException:
                await remove(key)
                raise
            if status and await docker('inspect', '-f', '{{.State.OOMKilled}}', box.container) == 'true':
                raise HTTPException(507)
            return {'status': status, 'stdout': out.decode(errors='replace'), 'stderr': err.decode(errors='replace')}

    @app.get('/boxes/{key}/output')
    async def download(key: str, request: Request, path: str):
        async with operation(key, request) as box, outputs:
            status, data, _ = await runner(box.container, 'output', path, limit=100*MIB)
            if status:
                raise HTTPException(409)
            return Response(data, media_type='application/octet-stream')

    return app


if __name__ == '__main__':
    root = private_directory(Path.cwd())
    if os.getuid() == 0:
        raise RuntimeError('沙箱需要非 root 服务账户')
    app = application(root, os.environ['AVATAR_SANDBOX_IMAGE'], int(os.environ['AVATAR_SANDBOX_PIDS_LIMIT']),
                      int(os.environ['AVATAR_SANDBOX_STORAGE_MIB']))
    uvicorn.run(app, uds='docker.sock', access_log=False, proxy_headers=False)
