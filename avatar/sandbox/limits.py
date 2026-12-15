"""Per-account execution budgets and input validation."""
import asyncio
from dataclasses import dataclass
import re
import shutil
import stat
import os
from contextlib import asynccontextmanager
from pathlib import PurePosixPath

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


def collect_inputs(resources, remote, maximum):
    if len(resources) + len(remote) > MAX_ENTRIES:
        raise ValueError('沙箱输入超过 512 个文件')
    payload = {}
    size = 0
    for mapping, trusted_https in ((resources, False), (remote, True)):
        for name, source in mapping.items():
            virtual_path(name, remote=trusted_https)
            if isinstance(source, VerifiedInput):
                if source.size < 0:
                    raise ValueError('输入大小无效')
                body = source
                size += source.size
            else:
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


def clear_staging(root):
    # Only the retired staging implementation created these per-account run directories.
    def private(path):
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077

    users = root / 'workspaces'
    if not users.exists() or not private(users) or not shutil.rmtree.avoids_symlink_attacks:
        return
    for account in users.iterdir():
        if re.fullmatch('[0-9a-f]{64}', account.name) and private(account):
            for path in account.glob('run-*'):
                if private(path) and not path.is_mount():
                    shutil.rmtree(path)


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
