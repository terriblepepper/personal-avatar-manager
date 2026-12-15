"""Local Docker controller. Only the fixed runner protocol crosses the private Unix socket."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
import errno
from hashlib import sha256
import fcntl
import socket
import stat
import logging
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, Field
import uvicorn

from avatar.core.resource_budget import SandboxBudget
from avatar.core.execution import blocking_context, finish_on_cancel, run_blocking
from disk import MIB, POOL_ACCOUNT, RunDisks, private_directory, validate_size
from docker_api import DockerEngineClient, OutputLimit


LOG = logging.getLogger(__name__)
WORK = '/mnt/avatar-disk/workspace/'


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


def container_config(root, disk, budget, pids):
    mounts = [{'Type': 'bind', 'Source': str(disk), 'Target': '/mnt/avatar-disk',
               'ReadOnly': True, 'BindOptions': {'ReadOnlyNonRecursive': True}}]
    wheels = root / 'wheelhouse'
    if wheels.exists() or wheels.is_symlink():
        if (wheels.is_symlink() or not wheels.is_dir() or wheels.stat().st_uid != os.getuid()
                or wheels.stat().st_mode & 0o022):
            raise ValueError('离线软件包目录的路径、权限或归属无效')
        mounts.append({'Type': 'bind', 'Source': str(wheels), 'Target': '/opt/wheelhouse',
                       'ReadOnly': True, 'BindOptions': {'NonRecursive': True}})
    else:
        mounts.append({'Type': 'bind', 'Source': str(root / 'managed-unix-ipc-v1'),
                       'Target': '/run/avatar-managed-ipc-v1', 'ReadOnly': True})
    return {
        'User': f'{os.getuid()}:{os.getgid()}', 'Cmd': ['/bin/sleep', 'infinity'],
        'Env': ['PATH=/usr/local/bin:/usr/bin:/bin', 'OPENBLAS_NUM_THREADS=1', 'OMP_NUM_THREADS=1',
                'MKL_NUM_THREADS=1', 'NUMEXPR_NUM_THREADS=1', 'BLIS_NUM_THREADS=1', 'VECLIB_MAXIMUM_THREADS=1'],
        'HostConfig': {
            'NetworkMode': 'none', 'IpcMode': 'none', 'ReadonlyRootfs': True, 'CapDrop': ['ALL'],
            'SecurityOpt': ['no-new-privileges'], 'LogConfig': {'Type': 'none'},
            'NanoCpus': round(budget.cpu * 10**9), 'PidsLimit': pids, 'Memory': budget.memory_mib * MIB,
            'MemorySwap': budget.memory_mib * MIB, 'Mounts': mounts,
        },
    }


def guard_args(budget, pids):
    return 'guard', str(pids), str(budget.storage_bytes), str(budget.cpu), str(budget.memory_mib * MIB)


def cgroup_oom_kills(container_id):
    if not re.fullmatch('[a-f0-9]{64}', container_id):
        return None
    for directory in (f'system.slice/docker-{container_id}.scope', f'docker/{container_id}'):
        with suppress(OSError, ValueError):
            lines = (Path('/sys/fs/cgroup') / directory / 'memory.events').read_text().splitlines()
            counters = dict(line.split() for line in lines)
            return int(counters.get('oom_kill', 0)) + int(counters.get('oom_group_kill', 0))
    return None


class Execution(BaseModel):
    argv: list[str] = Field(min_length=1, max_length=43)
    timeout: float = Field(ge=1, le=3600)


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
    remove_task: asyncio.Task | None = None


def identity(request):
    account = request.headers.get('X-Avatar-Account', '')
    run = request.headers.get('X-Avatar-Run', '')
    if not account and not run:
        return POOL_ACCOUNT, ''
    if (not re.fullmatch('[0-9a-f]{64}', account) or account == POOL_ACCOUNT
            or not re.fullmatch('[0-9a-f]{48}', run)):
        raise HTTPException(403)
    return account, run


class OutputResponse(StreamingResponse):
    def __init__(self, stack, fd, size):
        self.stack = stack

        async def chunks():
            remaining = size
            while remaining:
                chunk = await run_blocking(os.read, fd, min(remaining, 256 * 1024))
                if not chunk:
                    raise OSError('产物传输中断')
                remaining -= len(chunk)
                yield chunk

        super().__init__(chunks(), media_type='application/octet-stream', headers={'Content-Length': str(size)})

    async def __call__(self, scope, receive, send):
        try:
            async with asyncio.timeout(125):
                await super().__call__(scope, receive, send)
        finally:
            await finish_on_cancel(self.stack.aclose())


@asynccontextmanager
async def transfer():
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404) from exc
    except TimeoutError as exc:
        raise HTTPException(408) from exc
    except (ClientDisconnect, ValueError) as exc:
        raise HTTPException(400) from exc
    except FileExistsError as exc:
        raise HTTPException(409) from exc
    except OSError as exc:
        status = {errno.ENOENT: 404, errno.EFBIG: 413,
                  errno.ENOSPC: 507, errno.EDQUOT: 507}.get(exc.errno)
        if status is None:
            raise
        raise HTTPException(status) from exc


def application(root, image, pids, storage):
    if not 1 <= pids <= 1024:
        raise ValueError('沙箱 PID 限额必须为 1–1024')
    validate_size(storage * MIB)
    labels = {'avatar.docker': sha256(os.fsencode(root)).hexdigest()}
    disks = RunDisks(root, int(os.environ.get('AVATAR_SANDBOX_POOL_MIN_WARM') or 2))
    engine = DockerEngineClient()
    boxes = {}
    outputs = asyncio.Semaphore(4)
    cleanup = asyncio.Semaphore(4)

    async def destroy(key, box):
        try:
            async with cleanup:
                if box.container:
                    await engine.remove(box.container)
                await run_blocking(disks.release, key)
                boxes.pop(key, None)
        except BaseException:
            box.remove_task = None
            LOG.exception('沙箱回收失败，将重试')
            raise

    async def remove(key):
        box = boxes.get(key)
        if box is None:
            return
        if box.remove_task is None:
            box.expires = 0
            box.remove_task = asyncio.create_task(destroy(key, box))
        await asyncio.shield(box.remove_task)

    async def sweep():
        while True:
            await asyncio.sleep(2)
            now = monotonic()
            stale = [key for key, box in boxes.items() if box.expires + (125 if box.busy else 0) <= now]
            await asyncio.gather(*(remove(key) for key in stale), return_exceptions=True)

    @asynccontextmanager
    async def lifespan(app):
        async with engine.http:
            app.state.image_id = await engine.inspect_image(image, labels)
            # No client can resume an unconfirmed execution after a controller restart.
            for previous in await engine.previous('avatar.docker=' + labels['avatar.docker']):
                await engine.remove(previous)
            await run_blocking(disks.recover, set())
            create_ipc_marker(root)
            disks.start(storage * MIB)
            worker = asyncio.create_task(sweep())
            try:
                yield
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await asyncio.gather(*(remove(key) for key in list(boxes)), return_exceptions=True)
                await run_blocking(disks.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/health')
    async def health():
        return {'status': 'ready'}

    @app.get('/stats')
    async def stats():
        return {'active_boxes': len(boxes), 'removing': sum(b.remove_task is not None for b in boxes.values()),
                'disks': await run_blocking(disks.stats)}

    @app.post('/boxes')
    async def create(request: Request, spec: Provision):
        if spec.image != image:
            raise HTTPException(409, 'image_mismatch')
        owner = identity(request)
        key = str(uuid4())
        box = Lease('', owner, monotonic() + spec.ttl, spec.budget)

        async def connected():
            if await request.is_disconnected():
                raise HTTPException(408)

        try:
            disk = await run_blocking(disks.create, key, owner[0], spec.budget.storage_bytes)
            await connected()
            if owner[1]:
                await run_blocking(disks.claim, key, *owner)
            config = container_config(root, disk, spec.budget, pids)
            config.update(Image=app.state.image_id, Labels=labels)
            box.container = 'avatar-' + key
            box.container = await finish_on_cancel(engine.create(box.container, config))
            await connected()
            await finish_on_cancel(engine.request('POST', f'/containers/{box.container}/start'))
            await connected()
            async with asyncio.timeout(30):
                status, out, err = await engine.run(box.container, *guard_args(spec.budget, pids))
            if status or out.strip() != f'avatar-report-v2 {spec.budget.storage_bytes}'.encode():
                raise RuntimeError('沙箱预检失败：' + err.decode(errors='replace')[-1600:])
            await connected()
            boxes[key] = box
            return {'id': key}
        except BaseException as exc:
            boxes[key] = box
            await finish_on_cancel(remove(key))
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise HTTPException(507) from exc
            raise

    def owned(key, request, *, claim=False):
        box = boxes.get(key)
        if not box or box.remove_task or box.expires <= monotonic():
            raise HTTPException(404)
        if box.owner != identity(request) and not (claim and not box.owner[1]):
            raise HTTPException(403)
        return box

    @app.delete('/boxes/{key}')
    async def delete(key: str, request: Request):
        box = boxes.get(key)
        if not box:
            raise HTTPException(404)
        if box.owner != identity(request):
            raise HTTPException(403)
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
    async def claim(key: str, request: Request, ttl: float, timeout_seconds: float):
        if not 0 < ttl <= 86400 or not 1 <= timeout_seconds <= 3600:
            raise HTTPException(400)
        async with operation(key, request, claim=True) as box, transfer():
            owner = identity(request)
            if owner != box.owner:
                await run_blocking(disks.claim, key, *owner)
                box.owner = owner
            box.budget = box.budget.model_copy(update={'timeout_seconds': timeout_seconds})
            box.expires = monotonic() + ttl
            return Response(status_code=204)

    @app.put('/boxes/{key}/input')
    async def upload(key: str, path: str, request: Request):
        async with operation(key, request) as box, transfer(), asyncio.timeout(125):
            raw = request.headers.get('content-length', '')
            if not re.fullmatch('[0-9]{1,20}', raw):
                raise HTTPException(400)
            length = int(raw)
            if length > box.budget.storage_bytes:
                raise HTTPException(413)
            async with blocking_context(disks.write_input_stream(key, *box.owner, path, length)) as stream:
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > length:
                        raise HTTPException(400)
                    if chunk:
                        await run_blocking(stream.write, chunk)
            return Response(status_code=204)

    @app.post('/boxes/{key}/execute')
    async def execute(key: str, request: Request, spec: Execution):
        async with operation(key, request) as box:
            argv = spec.argv
            if any('\0' in arg for arg in argv) or not (
                    (argv[0] == 'run-report' and 3 <= len(argv) <= 43)
                    or (argv[0] == 'bash-report' and len(argv) == 4)):
                raise HTTPException(400)
            index = 1 if argv[0] == 'run-report' else 2
            source = PurePosixPath(argv[index])
            if source.parts[:1] != ('_runtime',) or '..' in source.parts or str(source) != argv[index]:
                raise HTTPException(400)
            argv[index] = WORK + str(source)
            before = cgroup_oom_kills(box.container)
            try:
                async with asyncio.timeout(min(spec.timeout, box.budget.timeout_seconds) + 5):
                    status, out, err = await engine.run(box.container, *argv)
                if status:
                    after = cgroup_oom_kills(box.container)
                    oom = before is not None and after is not None and after > before
                    if not oom:
                        info = await engine.request('GET', f'/containers/{box.container}/json', missing=True)
                        if info is None:
                            raise HTTPException(410)
                        oom = info['State']['OOMKilled']
                    if oom:
                        raise HTTPException(507)
            except BaseException as exc:
                await finish_on_cancel(remove(key))
                if isinstance(exc, TimeoutError):
                    raise HTTPException(504) from exc
                if isinstance(exc, OutputLimit):
                    raise HTTPException(413) from exc
                raise
            return {'status': status, 'stdout': out.decode(errors='replace'), 'stderr': err.decode(errors='replace')}

    @app.get('/boxes/{key}/output')
    async def download(key: str, request: Request, path: str):
        async with transfer(), AsyncExitStack() as stack:
            box = await stack.enter_async_context(operation(key, request))
            await stack.enter_async_context(outputs)
            fd, size = await stack.enter_async_context(blocking_context(disks.open_output_fd(key, *box.owner, path)))
            return OutputResponse(stack.pop_all(), fd, size)

    return app


if __name__ == '__main__':
    os.umask(0o077)
    root = private_directory(Path.cwd())
    if os.getuid() == 0:
        raise RuntimeError('沙箱需要非 root 服务账户')
    app = application(root, os.environ['AVATAR_SANDBOX_IMAGE'], int(os.environ['AVATAR_SANDBOX_PIDS_LIMIT']),
                      int(os.environ['AVATAR_SANDBOX_STORAGE_MIB']))
    # service.sh serializes start/stop; this lock also covers direct launches by systemd.
    lock = os.open('controller.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path = Path('docker.sock')
    with suppress(FileNotFoundError):
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError('沙箱控制端 socket 归属或类型错误')
        path.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        try:
            config = uvicorn.Config(app, access_log=False, proxy_headers=False, timeout_graceful_shutdown=15)
            uvicorn.Server(config).run(sockets=[listener])
        finally:
            path.unlink(missing_ok=True)
