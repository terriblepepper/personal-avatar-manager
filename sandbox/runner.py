"""Image-owned helper. Inspect outputs in a fresh interpreter after user code exits."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import stat
import sys

NOFOLLOW = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def capacity():
    fs = os.statvfs('/workspace')
    return fs.f_blocks * fs.f_frsize


def exports():
    maximum = capacity()
    listing = []
    entries = total = 0

    def visit(directory, prefix):
        nonlocal entries, total
        with os.scandir(directory) as children:
            for child in children:
                entries += 1
                if entries > 512 or len(prefix) > 32:
                    raise ValueError('输出目录条目过多')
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
                        with os.fdopen(os.dup(fd), 'rb') as stream:
                            digest = hashlib.sha256()
                            remaining = info.st_size
                            while remaining:
                                block = stream.read(min(remaining, 1024**2))
                                if not block:
                                    raise ValueError('输出文件在读取中改变')
                                digest.update(block)
                                remaining -= len(block)
                            if stream.read(1):
                                raise ValueError('输出文件在读取中改变')
                        listing.append(['/'.join(parts), info.st_size, digest.hexdigest()])
                finally:
                    os.close(fd)

    fd = os.open('outputs', NOFOLLOW | os.O_DIRECTORY)
    try:
        visit(fd, ())
    finally:
        os.close(fd)
    return listing


def guard(pids, expected):
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    mounts = {parts[4]: parts[parts.index('-') + 1] for line in Path('/proc/self/mountinfo').read_text().splitlines()
              if (parts := line.split())}
    if (os.getuid() == 0 or int(status['CapEff'], 16) or int(status['NoNewPrivs']) != 1
            or int(Path('/sys/fs/cgroup/pids.max').read_text()) > pids
            or mounts.get(str(Path('/workspace').resolve())) not in ('fuse.fuse2fs','ext4','xfs','btrfs')
            or mounts.get('/dev/shm') == 'tmpfs'
            or capacity() != expected or not (os.statvfs('/').f_flag & os.ST_RDONLY)
            or any(os.stat(path).st_dev != os.stat('/workspace').st_dev for path in ('/tmp', '/var/tmp'))):
        raise RuntimeError('容器隔离配置无效')
    gateway = next(bytes.fromhex(r.split()[2])[::-1] for r in Path('/proc/net/route').read_text().splitlines()[1:]
                   if r.split()[1] == '00000000')
    for host, port in [('1.1.1.1', 443), ('169.254.169.254', 80), (socket.inet_ntoa(gateway), 5432),
                       (socket.inet_ntoa(gateway), 6379)]:
        try:
            socket.create_connection((host, port), timeout=0.5).close()
        except OSError:
            continue
        raise RuntimeError('容器出网未被阻断')
    try:
        socket.getaddrinfo('example.com', 443)
    except socket.gaierror:
        return
    raise RuntimeError('容器 DNS 未被阻断')


if __name__ == '__main__':
    os.chdir('/workspace')
    if sys.argv[1] == 'guard':
        guard(int(sys.argv[2]), int(sys.argv[3]))
        print(capacity())
    elif sys.argv[1] == 'run':
        sys.argv = sys.argv[2:]
        sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
        runpy.run_path(sys.argv[0], run_name='__main__')
    else:
        body = json.dumps(exports(), ensure_ascii=False).encode()
        with open(sys.argv[2], 'xb') as stream:
            stream.write(body)
        print(hashlib.sha256(body).hexdigest())
