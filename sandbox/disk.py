"""Private disk quotas backed by clones of read-only ext4 templates."""
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
import errno
import fcntl
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Condition, Lock, RLock, Thread
import time
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

LOG = logging.getLogger(__name__)
MIB = 1024**2
POOL_ACCOUNT = '0' * 64
SPARES = '_spares'
DELIVERY = 100 * MIB
RUN_OVERHEAD = 4 * MIB
FICLONE = 0x40049409  # Linux _IOW(0x94, 9, int)
TEMPLATE_PATTERN = re.compile(r'ext4-v[0-9]+-[0-9]+m\.img')


def clone_image(source, target, size):
    try:
        fcntl.ioctl(target, FICLONE, source)
        return
    except OSError as exc:
        if exc.errno not in (errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY, errno.EXDEV, errno.ENOSYS):
            raise
    os.ftruncate(target, size)
    offset = 0
    while offset < size:
        try:
            offset = os.lseek(source, offset, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                break
            raise
        end = min(size, os.lseek(source, offset, os.SEEK_HOLE))
        while offset < end:
            copied = os.copy_file_range(source, target, end - offset, offset, offset)
            if not copied:
                raise OSError('沙箱模板数据区复制不完整')
            offset += copied


def owned_directory(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if not owned_directory(path):
        raise ValueError('沙箱磁盘目录权限或归属无效')
    return path


def account_name(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def validate_size(size):
    if type(size) is not int or not 16 * MIB <= size <= 65536 * MIB or size % MIB:
        raise ValueError('容器磁盘配额无效')


def run_name(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def mounted(path):
    # FUSE always has a separate st_dev. A disconnected filesystem still requires unmounting.
    try:
        return path.stat().st_dev != path.parent.stat().st_dev
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno == errno.ENOTCONN:
            return True
        raise


def fuse_command(root):
    env = os.environ.copy()
    fuse = shutil.which('fuse2fs')
    if not fuse:
        tools = root / 'disk-tools'
        fuse = str(tools / 'usr/bin/fuse2fs')
        libs = [str(tools / p / f'{os.uname().machine}-linux-gnu') for p in ('usr/lib', 'lib')]
        if old := env.get('LD_LIBRARY_PATH'):
            libs.append(old)
        env['LD_LIBRARY_PATH'] = ':'.join(libs)
    if os.getuid() == 0 or not os.access(fuse, os.X_OK):
        raise RuntimeError('托管磁盘需要非 root 服务账户和 fuse2fs')
    return fuse, env


def fuse_options(version):
    match = re.search(r'FUSE library version:\s*([23])\.', version, re.I)
    if not match:
        raise RuntimeError('无法确认 fuse2fs 的 libfuse 版本')
    flags = 'no_default_opts,minixdf,rw,nodev,nosuid,noexec,max_write=131072,noatime'
    return flags + (',big_writes' if match[1] == '2' else '')


def reservation_size(size):
    return size + min(size, DELIVERY) + RUN_OVERHEAD


@dataclass
class Run:
    path: Path
    size: int
    staging: bool = False
    lock: Lock = field(default_factory=Lock)

    @property
    def charge(self):
        # Inputs now land directly on the quota disk. Reserve only one bounded artifact delivery.
        return self.size + RUN_OVERHEAD + (min(self.size, DELIVERY) if self.staging else 0)


class RunDisks:
    def __init__(self, root, spare_target=2):
        self.base = private_directory(root / 'disks')
        self.templates = private_directory(self.base / '_templates')
        fs = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '-T', str(self.base)], text=True, timeout=10).strip()
        self.spare_target = min(4, max(2, spare_target))
        self.sparse_accounting = fs in ('ext2', 'ext3', 'ext4')
        if fs not in ('ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs'):
            raise RuntimeError('沙箱镜像目录需要本地磁盘文件系统')
        self.runs = {}
        self._lock = RLock()
        self._build_locks = WeakValueDictionary()
        self._reserved = 0
        self._change = Condition(self._lock)
        self._worker = None
        self._closing = False
        self._spares = []
        self._bad_spares = set()
        self._target_size = None
        self._pool_hits = self._pool_misses = self._cold_mounts = 0
        self.fuse, self.env = fuse_command(root)
        self.options = None

    def _open_template(self, path, size):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        source = os.fdopen(fd, 'rb')
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o400 or info.st_size != size):
            source.close()
            raise ValueError('沙箱磁盘模板归属、权限或大小无效')
        os.utime(fd)
        return source

    def _template(self, size):
        path = self.templates / f'ext4-v3-{size // MIB}m.img'
        with self._lock:
            with suppress(FileNotFoundError):
                return self._open_template(path, size)
            build_lock = self._build_locks.setdefault(size, RLock())
        with build_lock:
            with self._lock, suppress(FileNotFoundError):
                return self._open_template(path, size)
            with TemporaryDirectory(dir=self.templates, prefix='build-') as tmp:
                tree = Path(tmp) / 'tree'
                tree.mkdir(mode=0o700)
                for name in ('.tmp', '.tmp/sandbox-home', '.tmp/matplotlib', 'inputs', 'https', '_runtime', 'work', 'work/outputs'):
                    (tree / name).mkdir(mode=0o700)
                for name in ('inputs', 'https'):
                    (tree / 'work' / name).symlink_to('../' + name)
                image = Path(tmp) / 'template.img'
                with image.open('xb') as dst:
                    dst.truncate(size)
                subprocess.run(['mkfs.ext4', '-q', '-b', '4096', '-m', '0', '-O', '^has_journal',
                                '-E', f'nodiscard,root_owner={os.getuid()}:{os.getgid()}', '-d', str(tree),
                                str(image)], check=True, timeout=60)
                commands = ['set_inode_field /work mode 041777']
                for entry in ('/work', '/work/inputs', '/work/https'):
                    commands.extend(f'set_inode_field {entry} {key} 0' for key in ('uid', 'gid'))
                debug = subprocess.run(['debugfs', '-w', '-f', '/dev/stdin', str(image)],
                                       input='\n'.join(commands) + '\n', capture_output=True, text=True, check=True, timeout=60)
                if any(line and not line.startswith('debugfs ') for line in debug.stderr.splitlines()):
                    raise RuntimeError('初始化沙箱工作区属性失败')
                image.chmod(0o400)
                with self._lock:
                    image.replace(path)
                    source = self._open_template(path, size)
                    candidates = [p for p in self.templates.iterdir() if TEMPLATE_PATTERN.fullmatch(p.name)]
                    for old in sorted(candidates, key=lambda p: p.lstat().st_mtime_ns, reverse=True)[8:]:
                        old.unlink()
                    return source

    def recover(self, active_ids):

        for account in self.base.iterdir():
            if account == self.templates:
                continue
            if (account.name != SPARES and not account_name(account.name)) or not owned_directory(account):
                LOG.warning('隔离异常沙箱磁盘账户条目 %r', account.name)
                continue
            for path in account.iterdir():
                try:
                    size = self._inspect_run(path)
                except (OSError, ValueError) as exc:
                    LOG.warning('隔离异常沙箱运行目录 %r: %s', path.name, exc)
                    continue
                with self._lock:
                    old = self.runs.get(path.name)
                    if old and old.path != path:
                        LOG.warning('隔离重复沙箱磁盘标识 %r', path.name)
                        continue
                    if old is None:
                        # A persisted lease can survive a crash immediately before a warm directory is renamed.
                        active = account.name not in (SPARES, POOL_ACCOUNT) or (path / 'lease').is_file()
                        run = Run(path, size, staging=active)
                        self.runs[path.name] = run
                        self._reserved += run.charge
                # A spare has never been bound into a container. Discard all after restart.
                if account.name == SPARES:
                    self.release(path.name)
                    continue
                if path.name not in active_ids:
                    self.release(path.name)

    @staticmethod
    def _inspect_run(path):
        if not run_name(path.name) or not owned_directory(path):
            raise ValueError('沙箱磁盘任务目录异常')
        size = 0
        for entry in path.iterdir():
            if entry.name == 'mount' and owned_directory(entry):
                for child in entry.iterdir():
                    if child.name != 'workspace':
                        raise ValueError('沙箱磁盘挂载路径异常')
                    try:
                        info = child.lstat()
                    except OSError as exc:
                        if exc.errno == errno.ENOTCONN:
                            continue  # A disconnected FUSE mount must still be reclaimed.
                        raise
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError('沙箱磁盘挂载路径异常')
                continue
            info = entry.lstat()
            if (entry.name not in ('volume.ext4', 'lease', '.lease.pending') or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_nlink != 1):
                raise ValueError('沙箱磁盘内部条目异常')
            if entry.name == 'volume.ext4':
                size = info.st_size
        return size

    def start(self, size=5120 * MIB):
        validate_size(size)
        with self._change:
            if self._closing:
                raise RuntimeError('沙箱磁盘池已关闭')
            if self._worker is None:
                self._target_size = size
                self._worker = Thread(target=self._refill, name='avatar-spare-disks', daemon=True)
                self._worker.start()

    def stats(self):
        with self._lock:
            ready = sum(self._usable(key, self._target_size) for key in self._spares)
            return dict(pool_hits=self._pool_hits, pool_misses=self._pool_misses,
                        ready=ready, target_size=self._target_size, target=self.spare_target,
                        reserved_bytes=self._reserved, cold_mounts=self._cold_mounts)

    def close(self):
        with self._change:
            self._closing = True
            self._change.notify_all()
            worker = self._worker
        if worker:
            worker.join()
        with self._lock:
            spares = [key for key, run in self.runs.items() if run.path.parent.name == SPARES]
            self._spares.clear()
        errors = []
        for key in spares:
            try:
                self.release(key)
            except Exception as exc:
                errors.append(exc)
        self._prune_account(self.base / SPARES)
        if errors:
            raise ExceptionGroup('未能卸载全部预备沙箱磁盘', errors)

    def _usable(self, key, size):
        return key not in self._bad_spares and self.runs[key].size == size

    def _refill(self):
        while True:
            try:
                with self._change:
                    self._change.wait_for(lambda: self._closing or (not self._cold_mounts and (
                        len(self._spares) < self.spare_target or any(not self._usable(k, self._target_size)
                                                              for k in self._spares))))
                    if self._closing:
                        return
                    size = self._target_size
                    stale = next((k for k in self._spares if not self._usable(k, size)), None)
                    if stale is None:
                        if not self._fits(reservation_size(size)):
                            # A release or size change wakes us sooner. Periodically recheck external free space.
                            self._change.wait(timeout=60)
                            continue
                        key = str(uuid4())
                        run = self._reserve(key, SPARES, size)
                    else:
                        self._spares.remove(stale)
                if stale is not None:
                    try:
                        self.release(stale)
                    except Exception:
                        with self._change:
                            if stale in self.runs:
                                self._spares.append(stale)
                                self._bad_spares.add(stale)
                        raise
                    continue
                try:
                    self._mount(key, run)
                except Exception:
                    with self._change:
                        if key in self.runs:
                            self._spares.append(key)
                            self._bad_spares.add(key)
                    raise
                with self._change:
                    self._spares.append(key)
                    self._change.notify_all()
            except Exception:
                LOG.exception('后台准备空白工作盘失败，稍后重试')
                with self._change:
                    self._change.wait_for(lambda: self._closing, timeout=5)

    def _fits(self, extra):
        # Reflink extents may be shared. Credit only private allocated blocks on non-CoW hosts.
        allocated = 0
        if self.sparse_accounting:
            for run in self.runs.values():
                with suppress(FileNotFoundError):
                    info = (run.path / 'volume.ext4').lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        allocated += min(run.size, info.st_blocks * 512)
        fs = os.statvfs(self.base)
        floor = max(5 * 1024**3, fs.f_blocks * fs.f_frsize // 20)
        return fs.f_bavail * fs.f_frsize - (self._reserved - allocated) - extra >= floor

    def _headroom(self, extra):
        if not self._fits(extra):
            raise OSError(errno.ENOSPC, '宿主磁盘空间不足，暂时无法分配沙箱磁盘')

    def _reserve(self, identifier, account, size):
        # Called under _lock. Every cold, preparing and ready disk counts toward this same ceiling.
        directory = self.base / account
        run = Run(directory / identifier, size, staging=account not in (SPARES, POOL_ACCOUNT))
        # Blanks do not book staging, but must leave room to promote one disk when users arrive.
        self._headroom(reservation_size(size))
        private_directory(directory)
        run.path.mkdir(mode=0o700)
        run.lock.acquire()
        self.runs[identifier] = run
        self._reserved += run.charge
        return run

    def create(self, identifier, account, size):
        parent, _ = self.allocate(identifier, account, size)
        return parent

    def allocate(self, identifier, account, size):
        if not account_name(account) or not run_name(identifier):
            raise ValueError('容器磁盘归属无效')
        validate_size(size)
        with self._change:
            if self._closing:
                raise RuntimeError('沙箱磁盘池已关闭')
            if identifier in self.runs:
                raise FileExistsError('容器磁盘标识重复')
            if self._worker:
                self._target_size = size
                self._change.notify()
            key = next((k for k in self._spares if self._usable(k, size)), None)
            if key is not None:
                run = self.runs[key]
                staging = min(run.size, DELIVERY) if account != POOL_ACCOUNT and not run.staging else 0
                self._headroom(staging)
                target = private_directory(self.base / account) / identifier
                if target.exists():
                    raise FileExistsError('沙箱磁盘标识重复')
                disk = run.path / 'mount/workspace'
                try:
                    fs = os.statvfs(disk)
                    valid = mounted(disk) and fs.f_blocks * fs.f_frsize == size and fs.f_flag & os.ST_NOEXEC
                except OSError:
                    valid = False
                if valid:
                    run.path.rename(target)
                    run.path = target
                    if staging:
                        run.staging = True
                        self._reserved += staging
                    self._spares.remove(key)
                    del self.runs[key]
                    self.runs[identifier] = run
                    self._pool_hits += 1
                    return target / 'mount', True
                self._bad_spares.add(key)
                self._change.notify()
            self._pool_misses += 1
            run = self._reserve(identifier, account, size)
            self._cold_mounts += 1
        try:
            return self._mount(identifier, run), False
        finally:
            with self._change:
                self._cold_mounts -= 1
                self._change.notify()

    def _mount(self, identifier, run):
        size = run.size
        try:
            image = run.path / 'volume.ext4'
            parent = run.path / 'mount'
            disk = parent / 'workspace'
            parent.mkdir(mode=0o700)
            disk.mkdir(mode=0o700)
            with self._template(size) as source, image.open('xb') as target:
                clone_image(source.fileno(), target.fileno(), size)
            if self.options is None:
                version = subprocess.run([self.fuse, '-V'], env=self.env, text=True,
                                         capture_output=True, timeout=10, check=True)
                self.options = fuse_options(version.stdout + version.stderr)
            subprocess.run([self.fuse, '-o', self.options,
                            str(image), str(disk)], env=self.env, check=True, timeout=15,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            fs = os.statvfs(disk)
            if not mounted(disk) or fs.f_blocks * fs.f_frsize != size:
                raise RuntimeError('容器磁盘尚未按配额挂载')
        except BaseException:
            run.lock.release()
            self.release(identifier)
            raise
        run.lock.release()
        return parent

    def claim(self, identifier, account, run_hash):
        if (not account_name(account) or account == POOL_ACCOUNT or not isinstance(run_hash, str)
                or not re.fullmatch('[0-9a-f]{48}', run_hash)):
            raise ValueError('沙箱磁盘租约无效')
        expected = f'{account} {run_hash}\n'
        with self._lock:
            run = self.runs[identifier]
        with run.lock, self._lock:
            if self.runs.get(identifier) is not run:
                raise KeyError(identifier)
            previous = run.path.parent
            if previous.name not in (POOL_ACCOUNT, account):
                raise ValueError('沙箱磁盘已归属另一个账户')
            marker = run.path / 'lease'
            try:
                recorded = marker.read_text(encoding='ascii')
            except FileNotFoundError:
                recorded = None
            if recorded is not None and recorded != expected:
                raise ValueError('沙箱磁盘已归属另一个任务')
            if not run.staging:
                self._headroom(min(run.size, DELIVERY))
            if recorded is None:
                # Publish before renaming so a retry after a crash can only finish the same claim.
                pending = run.path / '.lease.pending'
                pending.write_text(expected, encoding='ascii')
                pending.replace(marker)
            if not run.staging:
                run.staging = True
                self._reserved += min(run.size, DELIVERY)
            if previous.name != account:
                target = private_directory(self.base / account) / identifier
                if target.exists():
                    raise FileExistsError('目标账户下的沙箱磁盘标识重复')
                run.path.rename(target)
                run.path = target
                self._prune_account(previous)

    @contextmanager
    def _workspace(self, identifier, account, run_hash):
        if (not run_name(identifier) or not account_name(account) or account == POOL_ACCOUNT
                or not isinstance(run_hash, str) or not re.fullmatch('[0-9a-f]{48}', run_hash)):
            raise ValueError('沙箱磁盘租约无效')
        with self._lock:
            run = self.runs[identifier]
        with run.lock, ExitStack() as handles:
            with self._lock:
                if self.runs.get(identifier) is not run:
                    raise KeyError(identifier)
            if run.path.parent.name != account:
                raise ValueError('沙箱传输与磁盘账户不匹配')

            def directory(name, parent=None, *, private=True):
                fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                handles.callback(os.close, fd)
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
                    raise ValueError('沙箱传输目录权限不符')
                return fd

            try:
                base = directory(self.base)
                owner = directory(account, base)
                lease = directory(identifier, owner)
                marker = os.open('lease', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=lease)
                with os.fdopen(marker, 'rb') as record:
                    info = os.fstat(marker)
                    expected = f'{account} {run_hash}\n'.encode('ascii')
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                            or info.st_size != len(expected) or record.read(len(expected) + 1) != expected):
                        raise ValueError('沙箱传输与磁盘任务不匹配')
                mount = directory('mount', lease)
                host_device = os.fstat(base).st_dev
                if any(os.fstat(fd).st_dev != host_device for fd in (owner, lease, mount)):
                    raise ValueError('沙箱宿主目录挂载不符')
                workspace = directory('workspace', mount, private=False)
                device = os.fstat(workspace).st_dev
                flags = os.ST_NODEV | os.ST_NOSUID | os.ST_NOEXEC
                fs = os.fstatvfs(workspace)
                if (device == os.fstat(mount).st_dev or fs.f_flag & flags != flags
                        or fs.f_frsize * fs.f_blocks != run.size):
                    raise ValueError('沙箱传输目录缺少私有配额挂载')
                yield workspace, device
            except OSError as exc:
                if exc.errno in (errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM, errno.ENAMETOOLONG):
                    raise ValueError('沙箱租约或私有目录无效') from exc
                raise

    @staticmethod
    def _parent(stack, workspace, device, path, *, upload):
        parts = path.split('/')
        if (len(os.fsencode(path)) > 4096 or len(parts) > 64 or '\\' in path
                or any(ord(c) < 32 for c in path)
                or any(p in ('', '.', '..') or len(os.fsencode(p)) > 255 for p in parts)):
            raise ValueError('无效沙箱路径')
        if upload:
            if len(parts) < 2 or parts[0] not in ('inputs', 'https', '_runtime'):
                raise ValueError('输入路径无效')
        else:
            parts = ['work', 'outputs', *parts]
        parent = workspace
        for level, part in enumerate(parts[:-1]):
            if upload and level:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=parent)
            parent = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if info.st_dev != device or (upload and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
                raise ValueError('沙箱传输目录挂载或权限异常')
        return parent, parts[-1]

    @contextmanager
    def write_input_stream(self, identifier, account, run_hash, path, length):
        with self._workspace(identifier, account, run_hash) as (root, dev), ExitStack() as stack:
            parent, name = self._parent(stack, root, dev, path, upload=True)
            tmp = '.pending-' + uuid4().hex
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as output:
                    info = os.fstat(fd)
                    if (info.st_dev != dev or not stat.S_ISREG(info.st_mode)
                            or info.st_nlink != 1 or info.st_uid != os.getuid()):
                        raise ValueError('沙箱输入文件归属异常')
                    yield output
                    if output.tell() != length:
                        raise ValueError('输入长度不符')
                    output.flush()
                    os.fchmod(fd, 0o400)
                if path.startswith('_runtime/'):
                    # A second submission must not replace code already authorized for this step.
                    os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                else:
                    os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(tmp, dir_fd=parent)

    @contextmanager
    def open_output_fd(self, identifier, account, run_hash, path):
        with self._workspace(identifier, account, run_hash) as (root, dev), ExitStack() as stack:
            parent, name = self._parent(stack, root, dev, path, upload=False)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_dev != dev or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('只能回传私有普通文件')
            if info.st_size > DELIVERY:
                raise OSError(errno.EFBIG, '产物超限')
            yield fd, info.st_size

    def _prune_account(self, account):
        try:
            account.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                raise

    def release(self, identifier):
        with self._lock:
            run = self.runs.get(identifier)
        if run is None:
            return
        with run.lock:
            with self._lock:
                if self.runs.get(identifier) is not run:
                    return
            disk = run.path / 'mount/workspace'
            if mounted(disk):
                for attempt in range(5):
                    try:
                        result = subprocess.run(['fusermount3', '-u', str(disk)], capture_output=True, timeout=10)
                    except subprocess.TimeoutExpired:
                        if mounted(disk):
                            subprocess.run(['fusermount3', '-uz', str(disk)], check=True, timeout=10)
                        break
                    if result.returncode == 0:
                        break
                    if not mounted(disk):
                        break
                    if attempt < 4:
                        time.sleep(.1)
                else:
                    LOG.warning('沙箱磁盘仍占用，延迟卸载 %s', identifier)
                    subprocess.run(['fusermount3', '-uz', str(disk)], check=True, timeout=10)
                if mounted(disk):
                    raise RuntimeError('沙箱磁盘未成功卸载')
            # Only remove controller-owned entries after detach. Never walk guest contents.
            for directory in (disk, disk.parent):
                with suppress(FileNotFoundError):
                    directory.rmdir()
            for name in ('volume.ext4', 'lease', '.lease.pending'):
                (run.path / name).unlink(missing_ok=True)
            run.path.rmdir()
            with self._lock:
                del self.runs[identifier]
                self._reserved -= run.charge
                self._change.notify_all()
                self._bad_spares.discard(identifier)
                self._prune_account(run.path.parent)
