"""Image-owned helper. Inspect outputs in a fresh interpreter after user code exits."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import socket
import stat
import sys
from tempfile import NamedTemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runner_limits import GUEST, LIBC, RUNTIME, WORK, checked, managed_unix_ipc, restrict, seccomp_lib
from runner_metadata import MetadataService

NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def capacity():
    fs = os.statvfs('/workspace')
    return fs.f_blocks * fs.f_frsize


def exports(*, inline=False):
    maximum = capacity()
    inline_budget = 32 * 1024 if inline else 0
    listing = []
    entries = total = 0

    def visit(directory, prefix):
        nonlocal entries, total, inline_budget
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                if entries > 512 or len(prefix) > 32:
                    raise ValueError('输出目录条目过多')
                # libfuse temporarily names still-open, unlinked files while archivers replace outputs.
                if re.fullmatch(r'\.fuse_hidden[0-9a-f]{16}', child.name):
                    continue
                fd = os.open(child.name, NOFOLLOW, dir_fd=directory)
                try:
                    info = os.fstat(fd)
                    parts = (*prefix, child.name)
                    if stat.S_ISDIR(info.st_mode):
                        visit(fd, parts)
                    else:
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise ValueError('只允许导出普通文件')
                        total += info.st_size
                        if total > maximum:
                            raise ValueError('生成文件超过大小限制')
                        embed = inline and info.st_size <= min(4096, inline_budget)
                        body = bytearray() if embed else None
                        with os.fdopen(os.dup(fd), 'rb') as stream:
                            digest = hashlib.sha256()
                            remaining = info.st_size
                            while remaining:
                                block = stream.read(min(remaining, 1024**2))
                                if not block:
                                    raise ValueError('输出文件在读取中改变')
                                digest.update(block)
                                if body is not None:
                                    body.extend(block)
                                remaining -= len(block)
                            if stream.read(1):
                                raise ValueError('输出文件在读取中改变')
                        row = ['/'.join(parts), info.st_size, digest.hexdigest()]
                        if body is not None:
                            inline_budget -= len(body)
                            row.append(base64.b64encode(body).decode('ascii'))
                        listing.append(row)
                finally:
                    os.close(fd)

    fd = os.open('outputs', NOFOLLOW | os.O_DIRECTORY)
    try:
        visit(fd, ())
    finally:
        os.close(fd)
    return listing


def guard(pids, expected, cpu, memory, managed_ipc):
    cgroup = Path('/sys/fs/cgroup')
    quota, period = map(int, (cgroup / 'cpu.max').read_text().split())
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    mounts = {parts[4]: (parts[parts.index('-') + 1], parts[5].split(',')) for line in Path('/proc/self/mountinfo').read_text().splitlines()
              if (parts := line.split())}
    if (os.getuid() == 0 or int(status['CapEff'], 16) or int(status['NoNewPrivs']) != 1
            or int((cgroup / 'pids.max').read_text()) > pids
            or int((cgroup / 'memory.max').read_text()) > memory or quota / period > cpu + 1e-6
            or mounts.get(str(WORK), ('', []))[0] not in ('fuse.fuse2fs','ext4','xfs','btrfs')
            or 'noexec' not in mounts.get(str(WORK), ('', []))[1]
            or Path('/workspace').resolve() != GUEST
            or GUEST.stat().st_uid != 0 or not GUEST.stat().st_mode & stat.S_ISVTX
            or any((GUEST / name).lstat().st_uid != 0 for name in ('inputs', 'https'))
            or any((GUEST / name).resolve() != WORK / name for name in ('inputs', 'https'))
            or mounts.get('/dev/shm', ('', []))[0] == 'tmpfs'
            or capacity() != expected or not (os.statvfs('/').f_flag & os.ST_RDONLY)
            or any(os.stat(path).st_dev != os.stat('/workspace').st_dev for path in ('/tmp', '/var/tmp'))):
        raise RuntimeError('容器隔离配置无效')
    # Verify both an allowed operation and a denied one inside the real notification path.
    check_metadata = """import asyncio, os, socket, sys
async def local_ipc():
    left, right = socket.socketpair()
    with left, right:
        left.setblocking(False)
        right.setblocking(False)
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(left, b'ok')
        assert await loop.sock_recv(right, 2) == b'ok'
asyncio.run(local_ipc())
os.chmod(sys.argv[1], 0o600)
try:
    os.chmod(sys.argv[2], 0o400)
except PermissionError:
    pass
else:
    raise RuntimeError('沙箱原件权限保护无效')
"""
    with NamedTemporaryFile(dir=WORK / '.tmp') as writable, NamedTemporaryFile(dir=RUNTIME) as private:
        probe = [sys.executable, '-I', '-c', check_metadata, writable.name, private.name]
        if supervise(probe, Path(__file__).resolve(), False, GUEST, {'PATH': '/usr/bin:/bin'}, managed_ipc):
            raise RuntimeError('沙箱进程过滤器未就绪')
    if {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('容器必须使用 Docker none 网络')
    targets = [('1.1.1.1', 443), ('169.254.169.254', 80)]

    def blocked(target):
        try:
            socket.create_connection(target, timeout=.5).close()
        except OSError:
            return
        raise RuntimeError('容器出网未被阻断')

    def blocked_dns():
        try:
            socket.getaddrinfo('example.com', 443)
        except socket.gaierror:
            return
        raise RuntimeError('容器 DNS 未被阻断')

    with ThreadPoolExecutor(max_workers=len(targets) + 1) as pool:
        probes = [pool.submit(blocked, target) for target in targets]
        probes.append(pool.submit(blocked_dns))
        for probe in probes:
            probe.result()


def safe_workdir(value):
    requested = Path(value)
    if not value or '..' in requested.parts or '_runtime' in requested.parts:
        raise ValueError('沙箱工作目录不合法')
    relative = requested.relative_to('/workspace') if requested.is_absolute() else requested
    directory = GUEST / relative
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError('沙箱工作目录必须为工作区内的真实目录')
    return directory


def trusted_source(value, python):
    source = Path(value)
    if (not source.is_absolute() or not source.is_relative_to(RUNTIME)
            or source.resolve(strict=True) != source or not source.is_file()
            or source.suffix != ('.py' if python else '.sh')
            or python and source.parent == RUNTIME):
        raise ValueError('沙箱步骤脚本未经授权')
    return source


def step(python, source, directory, args, managed_ipc):
    # The supervisor remains outside the child's signal domain and reaps orphaned grandchildren.
    checked(LIBC.prctl(36, 1, 0, 0, 0))  # PR_SET_CHILD_SUBREAPER
    command = ([sys.executable, str(source), *args] if python else
               ['/bin/bash', '--noprofile', '--norc', '-o', 'pipefail', str(source)])
    env = {'PATH': '/workspace/.local/bin:/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
           'HOME': '/tmp/sandbox-home', 'TMPDIR': '/tmp', 'PYTHONDONTWRITEBYTECODE': '1',
           'PYTHONUSERBASE': '/workspace/.local', 'PYTHONPATH': '/workspace', 'OPENBLAS_NUM_THREADS': '1', 'MPLBACKEND': 'Agg',
           'MPLCONFIGDIR': '/tmp/matplotlib', 'PIP_NO_INDEX': '1', 'PIP_FIND_LINKS': '/opt/wheelhouse',
           'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PIP_CACHE_DIR': '/tmp/pip-cache'}
    return supervise(command, source, python, directory, env, managed_ipc)


def supervise(command, source, python, directory, env, managed_ipc):
    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)
    termination = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    for signum in termination:
        signal.signal(signum, interrupted)
    broker = MetadataService(seccomp_lib(), (GUEST, WORK / '.tmp'))
    child = None
    try:
        # A pending cancellation must see the new child handle before it can interrupt the supervisor.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, termination)
        def prepare_child():
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
            restrict(source, python, broker, managed_ipc)
        try:
            child = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.DEVNULL, umask=0o077,
                                     start_new_session=True, close_fds=True, preexec_fn=prepare_child)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        broker.receive()
        return child.wait()
    finally:
        for signum in termination:
            signal.signal(signum, signal.SIG_IGN)
        if child:
            while True:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    os.waitpid(-1, 0)
                except ChildProcessError:
                    break
        broker.close()
        if broker.error:
            raise RuntimeError(broker.error)


def manifest(*, inline=False):
    body = json.dumps(exports(inline=inline), ensure_ascii=True, separators=(',', ':')).encode()
    if len(body) > 1024**2 - 64:
        raise ValueError('沙箱产物清单超限')
    return body


def reported(python, source, directory, args, nonce, managed_ipc):
    if not re.fullmatch('[0-9a-f]{32}', nonce):
        raise ValueError('沙箱步骤标识无效')
    # A shell may itself exit normally even when the kernel killed one of its children.
    def oom_kills():
        counters = dict(line.split() for line in Path('/sys/fs/cgroup/memory.events').read_text().splitlines())
        return int(counters['oom_kill'])

    before = oom_kills()
    code = step(python, source, directory, args, managed_ipc)
    if oom_kills() > before:
        body = b'{"error":"oom"}'
    elif code < 0:
        return 128 - code
    elif code:
        body = json.dumps({'exit_code': code}).encode('ascii')
    else:
        try:
            body = b'{"exit_code":0,"files":' + manifest(inline=True) + b'}'
        except (OSError, ValueError):
            body = b'{"error":"export"}'
    # Only the trusted supervisor writes this boundary, after collecting all descendants.
    sys.stdout.buffer.write(b'\nAVATAR-REPORT-' + nonce.encode('ascii') + b' ' + body + b'\n')
    return 0


if __name__ == '__main__':
    os.chdir('/workspace')
    requested = sys.argv[1:2] == ['--managed-unix-ipc']
    if requested:
        del sys.argv[1]
    managed_ipc = managed_unix_ipc(requested)
    action = sys.argv[1]
    if action == 'guard':
        guard(int(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4]), int(sys.argv[5]), managed_ipc)
        print(f'avatar-report-v2 {capacity()}')
    elif action == 'run-report':
        sys.exit(reported(True, trusted_source(sys.argv[2], True), GUEST, sys.argv[4:], sys.argv[3], managed_ipc))
    elif action == 'bash-report':
        sys.exit(reported(False, trusted_source(sys.argv[3], False), safe_workdir(sys.argv[2]), [], sys.argv[4], managed_ipc))
    elif action == 'input':
        target = WORK / sys.argv[2]
        if (not target.is_relative_to(WORK) or target.relative_to(WORK).parts[0] not in ('inputs', 'https', '_runtime')
                or '..' in target.parts or target.resolve() != target):
            raise ValueError('输入路径无效')
        target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as pending:
            shutil.copyfileobj(sys.stdin.buffer, pending, 1024**2)
            if pending.tell() != int(sys.argv[3]):
                raise ValueError('输入长度不符')
            os.fchmod(pending.fileno(), 0o400)
        os.replace(pending.name, target)
    elif action == 'output':
        root = GUEST / 'outputs'
        path = root / sys.argv[2]
        if not path.is_relative_to(root) or path.resolve(strict=True) != path or '..' in path.parts:
            raise ValueError('输出路径无效')
        with os.fdopen(os.open(path, NOFOLLOW), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 100 * 1024**2:
                raise ValueError('只能回传限额内的普通文件')
            shutil.copyfileobj(stream, sys.stdout.buffer, 1024**2)
    else:
        raise ValueError('未知的沙箱执行动作')
