"""Handle guest chmod and timestamp requests on already-open private-workspace inodes."""
import ctypes as c
import errno
import os
from pathlib import Path
import select
import socket
import stat
import struct
import threading
from contextlib import suppress
import time

METADATA = ('fchmod', 'fchmodat', 'fchmodat2', 'utimensat')
if os.uname().machine == 'x86_64':
    METADATA += ('chmod', 'utime', 'utimes', 'futimesat')
FDCWD = -100
EMPTY_PATH = 0x1000
NOFOLLOW = 0x100


class Syscall(c.Structure):
    _fields_ = [('number', c.c_int32), ('arch', c.c_uint32), ('ip', c.c_uint64), ('args', c.c_uint64 * 6)]


class Notification(c.Structure):
    _fields_ = [('id', c.c_uint64), ('pid', c.c_uint32), ('flags', c.c_uint32), ('call', Syscall)]


class Response(c.Structure):
    _fields_ = [('id', c.c_uint64), ('value', c.c_int64), ('error', c.c_int32), ('flags', c.c_uint32)]


class MetadataService:
    def __init__(self, lib, roots):
        self.lib = lib
        self.roots = roots
        self.device = roots[0].stat().st_dev
        self.names = {syscall_number(lib, name): name for name in METADATA}
        self.parent, self.child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.stop_r, self.stop_w = os.pipe2(os.O_CLOEXEC)
        self.error = None
        self.thread = None
        self.fd = None

    def receive(self):
        self.child.close()
        msg, fds, _, _ = socket.recv_fds(self.parent, 1, 1)
        self.parent.close()
        if msg != b'L' or len(fds) != 1:
            for fd in fds:
                os.close(fd)
            raise RuntimeError('没有收到内核文件权限监听器')
        self.fd = fds[0]
        thread = threading.Thread(target=self.serve, name='sandbox-file-metadata', daemon=True)
        thread.start()
        self.thread = thread

    def close(self):
        self.child.close()
        self.parent.close()
        try:
            if self.thread:
                with suppress(OSError):
                    os.write(self.stop_w, b'x')
                self.thread.join()
        finally:
            for fd in (self.fd, self.stop_r, self.stop_w):
                if fd is not None:
                    with suppress(OSError):
                        os.close(fd)

    def serve(self):
        req, reply = c.POINTER(Notification)(), c.POINTER(Response)()
        # libseccomp allocates the sizes negotiated with the running kernel.
        if self.lib.seccomp_notify_alloc(c.byref(req), c.byref(reply)) != 0:
            self.error = '文件权限监听器内存不足'
            os.close(self.fd)
            self.fd = None
            return
        poll = select.poll()
        poll.register(self.fd, select.POLLIN)
        poll.register(self.stop_r, select.POLLIN)
        try:
            while True:
                events = dict(poll.poll())
                if self.stop_r in events or events.get(self.fd, 0) & select.POLLHUP:
                    return
                c.memset(req, 0, c.sizeof(Notification))
                rc = self.lib.seccomp_notify_receive(self.fd, req)
                if rc in (-errno.ENOENT, -errno.EINTR):
                    continue
                if rc < 0:
                    self.error = f'内核权限监听失败 {rc}'
                    return
                ident = req.contents.id
                try:
                    self.apply(req.contents)
                    error = 0
                except (OSError, ValueError, OverflowError, struct.error) as exc:
                    error = -(getattr(exc, 'errno', 0) or errno.EINVAL)
                reply.contents.id, reply.contents.value = ident, 0
                reply.contents.error, reply.contents.flags = error, 0
                self.lib.seccomp_notify_respond(self.fd, reply)
        except Exception as exc:
            self.error = f'文件权限监听器已停止：{type(exc).__name__}'
        finally:
            self.lib.seccomp_notify_free(req, reply)
            os.close(self.fd)
            self.fd = None

    def apply(self, request):
        name = self.names[request.call.number]
        args = request.call.args
        proc = os.open('/proc/' + str(request.pid), os.O_PATH | os.O_DIRECTORY)
        try:
            # Pin the original /proc directory before checking liveness to prevent PID reuse.
            if self.lib.seccomp_notify_id_valid(self.fd, c.c_uint64(request.id)) != 0:
                raise OSError(errno.ESRCH, '步骤已结束')
            mem = os.open('mem', os.O_RDONLY, dir_fd=proc)
            try:
                self.apply_at(proc, mem, name, args, request.id)
            finally:
                os.close(mem)
        finally:
            os.close(proc)

    def apply_at(self, proc, mem, name, args, ident):
        at = name in ('fchmodat', 'fchmodat2', 'futimesat', 'utimensat')
        directory = c.c_int32(args[0]).value if at or name == 'fchmod' else FDCWD
        flags = args[3] if name in ('fchmodat2', 'utimensat') else 0
        if flags & ~(EMPTY_PATH | NOFOLLOW):
            raise OSError(errno.EINVAL, '无效标志')
        ptr = args[1 if at else 0]
        if name == 'fchmod' or name == 'utimensat' and not ptr:
            path = b''
        else:
            raw = os.pread(mem, 4096, ptr)
            path, end, _ = raw.partition(b'\0')
            if not end or not path and not flags & EMPTY_PATH:
                raise OSError(errno.ENOENT, '路径无效')
        anchor = 'root' if path.startswith(b'/') else ('cwd' if directory == FDCWD else 'fd/' + str(directory))
        base = os.open(anchor, os.O_PATH, dir_fd=proc)
        try:
            options = os.O_PATH | (os.O_NOFOLLOW if flags & NOFOLLOW else 0)
            target = os.open(path.lstrip(b'/') or b'.', options, dir_fd=base) if path else os.dup(base)
        finally:
            os.close(base)
        try:
            fdpath = '/proc/self/fd/' + str(target)
            info = os.fstat(target)
            actual = Path(os.readlink(fdpath))
            if (info.st_dev != self.device or info.st_uid != os.getuid() or not info.st_nlink
                    or stat.S_ISREG(info.st_mode) and info.st_nlink != 1
                    or str(actual).endswith(' (deleted)')
                    or not any(actual != root and actual.is_relative_to(root) for root in self.roots)
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
                raise OSError(errno.EPERM, '受保护的沙箱资源')
            if self.lib.seccomp_notify_id_valid(self.fd, c.c_uint64(ident)) != 0:
                raise OSError(errno.ESRCH, '步骤已结束')
            # Never CONTINUE the original syscall: its pathname or fd could change after inspection.
            if 'chmod' in name:
                os.chmod(fdpath, args[2 if at else 1] & 0o777)
            else:
                times = args[2 if at else 1]
                if times:
                    os.utime(fdpath, ns=self.times(mem, times, name, info))
                else:
                    os.utime(fdpath)
        finally:
            os.close(target)

    @staticmethod
    def times(mem, ptr, name, info):
        raw = os.pread(mem, 16 if name == 'utime' else 32, ptr)
        if name == 'utime':
            return tuple(t * 10**9 for t in struct.unpack('=qq', raw))
        a, b, d, e = struct.unpack('=qqqq', raw)
        def stamp(sec, part, old):
            if name == 'utimensat':
                if part == (1 << 30) - 1:
                    return time.time_ns()
                if part == (1 << 30) - 2:
                    return old
            scale = 1 if name == 'utimensat' else 1000
            if not 0 <= part * scale < 10**9:
                raise OSError(errno.EINVAL, '时间戳无效')
            return sec * 10**9 + part * scale
        return stamp(a, b, info.st_atime_ns), stamp(d, e, info.st_mtime_ns)


def syscall_number(lib, name):
    nr = lib.seccomp_syscall_resolve_name(name.encode())
    # Debian bookworm's libseccomp may predate fchmodat2 (452 on both supported architectures).
    return 452 if name == 'fchmodat2' and nr < 0 else nr
