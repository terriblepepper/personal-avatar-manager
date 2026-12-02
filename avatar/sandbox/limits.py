"""Per-account execution budgets and private, short-lived host staging."""
import asyncio
import hashlib
import os
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from avatar.files.conversation.resources import validate_output
from avatar.sandbox.backend import SandboxExecutionError

MIB = 1024 * 1024
MAX_ENTRIES = 512


def virtual_path(name, *, remote=False):
    if not isinstance(name, str) or not name or len(name.encode()) > 4096:
        raise ValueError('沙箱资源路径无效')
    path = PurePosixPath(name)
    if (not path.parts or str(path) != name or path.is_absolute() or '..' in path.parts
            or '\\' in name or any(ord(c) < 32 for c in name)
            or path.parts[0] in ('_runtime', 'outputs') or (path.parts[0] == 'https') != remote):
        raise ValueError('沙箱资源路径无效')
    return name


def collect_inputs(resources, remote):
    if len(resources) + len(remote) > MAX_ENTRIES:
        raise ValueError('沙箱输入超过 512 个文件')
    payload = {}
    size = 0
    for mapping, trusted_https in ((resources, False), (remote, True)):
        for name, source in mapping.items():
            virtual_path(name, remote=trusted_https)
            body = source() if callable(source) else source
            if not isinstance(body, bytes):
                raise ValueError('沙箱输入必须为字节')
            size += len(body)
            if size > 8 * MIB:
                raise ValueError('沙箱输入超过 8 MiB')
            payload[name] = body
    return payload


def validate_exported_files(files):
    if len(files) > MAX_ENTRIES or sum(len(data) for _, data in files) > 20 * MIB:
        raise SandboxExecutionError('生成文件总量超限')
    result = []
    for name, data in files:
        if len(data) > 10 * MIB:
            raise SandboxExecutionError('生成文件超过 10 MiB')
        validate_output(name, data)
        result.append({'filename': name, 'data': data})
    return result


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError('沙箱数据目录归属或路径无效')
    path.chmod(0o700)
    return path


@contextmanager
def user_workspace(root: Path, user_id: str):
    if not isinstance(user_id, str) or not user_id:
        raise ValueError('沙箱需要已认证的账户')
    root = private_directory(root)
    users = private_directory(root / 'workspaces')
    account = private_directory(users / hashlib.sha256(user_id.encode()).hexdigest())
    with TemporaryDirectory(prefix='run-', dir=account) as directory:
        yield Path(directory)


class SandboxConcurrencyLimiter:
    def __init__(self, maximum):
        self.slots = asyncio.Semaphore(maximum)
        self.users = {}

    @asynccontextmanager
    async def acquire(self, user):
        lock, count = self.users.get(user, (None, 0))
        if count >= 2 or sum(n for _, n in self.users.values()) >= 32:
            raise SandboxExecutionError('沙箱任务排队已满，请稍后再试')
        lock = lock or asyncio.Semaphore(1)
        self.users[user] = (lock, count + 1)
        try:
            async with lock, self.slots:
                yield
        finally:
            count = self.users[user][1] - 1
            if count:
                self.users[user] = (lock, count)
            else:
                del self.users[user]
