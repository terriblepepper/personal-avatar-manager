"""Per-account execution budgets and private, short-lived host staging."""
import asyncio
from dataclasses import dataclass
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


@dataclass
class AccountQueue:
    active: int = 0
    waiting: int = 0


class SandboxConcurrencyLimiter:
    def __init__(self, policy):
        self.policy = policy
        self.accounts = {}
        self.waiting = {}
        self.active = 0

    def _grant(self):
        if self.active >= self.policy.concurrency:
            return
        # Keep FIFO among eligible accounts without letting a saturated account block another.
        for ticket, queue in list(self.waiting.items()):
            if ticket.cancelled() or queue.active >= self.policy.per_user:
                continue
            del self.waiting[ticket]
            queue.waiting -= 1
            queue.active += 1
            self.active += 1
            ticket.set_result(self.policy)
            if self.active >= self.policy.concurrency:
                break

    def configure(self, policy):
        self.policy = policy
        self._grant()

    @asynccontextmanager
    async def acquire(self, user):
        queue = self.accounts.setdefault(user, AccountQueue())
        if queue.waiting >= max(2, self.policy.per_user * 2):
            raise SandboxExecutionError('本账户沙箱任务排队已满，请稍后再试')
        ticket = asyncio.get_running_loop().create_future()
        self.waiting[ticket] = queue
        queue.waiting += 1
        self._grant()
        try:
            yield await ticket
        finally:
            if ticket in self.waiting:
                del self.waiting[ticket]
                queue.waiting -= 1
            else:
                queue.active -= 1
                self.active -= 1
            if not queue.waiting and not queue.active:
                self.accounts.pop(user, None)
            self._grant()
