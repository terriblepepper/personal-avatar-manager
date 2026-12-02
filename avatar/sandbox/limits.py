"""Per-account execution budgets and private, short-lived host staging."""
import asyncio
from collections import Counter
import hashlib
import os
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from avatar.files.conversation.resources import validate_output
from avatar.sandbox.backend import SandboxExecutionError, VerifiedInput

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


def collect_inputs(resources, remote, maximum, work=None):
    if len(resources) + len(remote) > MAX_ENTRIES:
        raise ValueError('沙箱输入超过 512 个文件')
    payload = {}
    size = 0
    for mapping, trusted_https in ((resources, False), (remote, True)):
        for name, source in mapping.items():
            virtual_path(name, remote=trusted_https)
            if isinstance(source, VerifiedInput) and source.size > maximum - size:
                raise ValueError('输入文件超出单容器存储上限')
            if work is not None and isinstance(source, VerifiedInput):
                path = work / f'input-{len(payload)}'
                with path.open('xb') as stream:
                    source.read(stream)
                    if stream.tell() != source.size:
                        raise ValueError('沙箱输入大小已改变')
                payload[name] = path
                size += source.size
                continue
            body = source() if callable(source) else source
            if not isinstance(body, bytes):
                raise ValueError('沙箱输入必须为字节')
            size += len(body)
            if size > maximum:
                raise ValueError('输入文件超出单容器存储上限')
            payload[name] = body
    return payload


def validate_exported_files(files, maximum):
    if len(files) > MAX_ENTRIES or sum(len(data) for _, data in files) > maximum:
        raise SandboxExecutionError('生成文件总量超限')
    result = []
    for name, data in files:
        validate_output(name, data, maximum)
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
    def __init__(self, policy):
        self.policy = policy
        self.active = Counter()
        self.users = Counter()
        self.waiting = {}
        self.changed = asyncio.Event()

    def notify(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def configure(self, policy):
        self.policy = policy
        self.notify()

    @asynccontextmanager
    async def acquire(self, user):
        if self.users[user] >= self.policy.per_user + 1 or self.users.total() >= 32:
            raise SandboxExecutionError('沙箱任务排队已满，请稍后再试')
        ticket = object()
        self.waiting[ticket] = user
        self.users[user] += 1
        started = False
        try:
            while True:
                first = next((key for key, owner in self.waiting.items()
                              if self.active[owner] < self.policy.per_user), None)
                if first is ticket and self.active.total() < self.policy.concurrency:
                    break
                await self.changed.wait()
            self.waiting.pop(ticket)
            self.active[user] += 1
            started = True
            self.notify()
            yield self.policy
        finally:
            self.waiting.pop(ticket, None)
            if started:
                self.active[user] -= 1
                if not self.active[user]:
                    del self.active[user]
            self.users[user] -= 1
            if not self.users[user]:
                del self.users[user]
            self.notify()
