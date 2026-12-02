"""Private fixed-size ext4 images for the managed Docker controller."""
import os
from pathlib import Path
import re
import shutil
import subprocess
from uuid import UUID

from docker.errors import NotFound


def mounted(path):
    result = subprocess.run(['findmnt', '--noheadings', '--mountpoint', str(path)],
                            stdout=subprocess.DEVNULL)
    if result.returncode == 1:
        return False
    result.check_returncode()
    return True


class RunDisks:
    def __init__(self, root):
        self.base = root / 'disks'
        self.base.mkdir(mode=0o700, exist_ok=True)
        if self.base.is_symlink() or self.base.stat().st_uid != os.getuid():
            raise RuntimeError('沙箱磁盘目录归属无效')
        fs = subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '-T', str(self.base)], text=True).strip()
        if fs not in ('ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs'):
            raise RuntimeError('沙箱镜像目录需要本地磁盘文件系统')
        self.paths = {}
        self.env = os.environ.copy()
        self.fuse = shutil.which('fuse2fs')
        if not self.fuse:
            tools = root / 'disk-tools'
            self.fuse = str(tools / 'usr/bin/fuse2fs')
            self.env['LD_LIBRARY_PATH'] = ':'.join(str(p) for p in (
                tools/'usr/lib/x86_64-linux-gnu', tools/'lib/x86_64-linux-gnu'))
        if os.getuid() == 0 or not os.access(self.fuse, os.X_OK):
            raise RuntimeError('托管磁盘需要非 root 服务账户和 fuse2fs')

    def recover(self, client):
        for account in self.base.iterdir():
            if account.is_symlink() or account.stat().st_uid != os.getuid() or not re.fullmatch('[0-9a-f]{64}', account.name):
                raise RuntimeError('沙箱磁盘账户目录异常')
            for run in account.iterdir():
                if run.is_symlink() or run.stat().st_uid != os.getuid() or str(UUID(run.name)) != run.name:
                    raise RuntimeError('沙箱磁盘任务目录异常')
                self.paths[run.name] = run
                try:
                    client.containers.get('sandbox-' + run.name)
                except NotFound:
                    self.release(run.name)

    def create(self, identifier, account, size):
        if not re.fullmatch('[0-9a-f]{64}', account) or str(UUID(identifier)) != identifier:
            raise ValueError('容器磁盘归属无效')
        if type(size) is not int or not 16*1024**2 <= size <= 64*1024**3 or size % 1024**2:
            raise ValueError('容器磁盘配额无效')
        directory = self.base / account
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError('无效的沙箱磁盘账户目录')
        run = directory / identifier
        run.mkdir(mode=0o700)
        self.paths[identifier] = run
        image = run / 'volume.ext4'
        parent = run / 'mount'
        disk = parent / 'workspace'
        try:
            parent.mkdir(mode=0o700)
            disk.mkdir(mode=0o700)
            with image.open('xb') as stream:
                os.posix_fallocate(stream.fileno(), 0, size)
            subprocess.run(['mkfs.ext4', '-q', '-b', '4096', '-m', '0', '-O', '^has_journal',
                            '-E', f'nodiscard,root_owner={os.getuid()}:{os.getgid()}', str(image)], check=True)
            subprocess.run([self.fuse, '-o', 'no_default_opts,minixdf,rw,nodev,nosuid,noexec',
                            str(image), str(disk)], env=self.env, check=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            fs = os.statvfs(disk)
            if not mounted(disk) or fs.f_blocks * fs.f_frsize != size:
                raise RuntimeError('容器磁盘尚未按配额挂载')
            (disk / '.tmp').mkdir(mode=0o700)
            return parent
        except BaseException:
            self.release(identifier)
            raise

    def release(self, identifier):
        run = self.paths.get(identifier)
        if run is None:
            return
        disk = run / 'mount/workspace'
        if mounted(disk):
            subprocess.run(['fusermount3', '-u', str(disk)], check=True)
        # Never traverse guest-controlled contents, including on an unmount failure.
        for directory in (disk, disk.parent):
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
        (run / 'volume.ext4').unlink(missing_ok=True)
        run.rmdir()
        self.paths.pop(identifier, None)
