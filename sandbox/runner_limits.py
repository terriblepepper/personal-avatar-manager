"""Linux restrictions applied before dispatching guest Python or Bash."""
import ctypes
import errno
import os
from pathlib import Path
import resource
import socket

from runner_metadata import METADATA, syscall_number


WORK = Path('/mnt/avatar-disk/workspace')
RUNTIME = WORK / '_runtime'
GUEST = WORK / 'work'
READ_FILE = 1 << 2
READ = READ_FILE | 1 << 3
WRITE = (1 << 1 | 1 << 4 | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 12 | 1 << 13 | 1 << 14)
LIBC = ctypes.CDLL(None, use_errno=True)


def checked(result):
    if result == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def landlock(source, python):
    # Supported by the pinned x86_64 image; ABI 6 introduced signal-domain isolation.
    if os.uname().machine != 'x86_64' or checked(LIBC.syscall(444, 0, 0, 1)) < 6:
        raise RuntimeError('执行沙箱需要支持 Landlock ABI 6 的 x86_64 Linux')
    rules = (ctypes.c_uint64 * 3)(0xffff, 3, 3)
    rules_fd = checked(LIBC.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0))

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [('access', ctypes.c_uint64), ('directory', ctypes.c_int32)]

    def allow(path, access):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            rule = Beneath(access, fd)
            checked(LIBC.syscall(445, rules_fd, 1, ctypes.byref(rule), 0))
        finally:
            os.close(fd)

    try:
        for path in ('/usr', '/bin', '/lib', '/lib64'):
            allow(path, READ | 1)
        for path in ('/etc', '/sys/devices/system/cpu', '/opt/avatar/mpl-cache', '/opt/wheelhouse'):
            if os.path.exists(path):
                allow(path, READ)
        for path in ('/proc/cpuinfo', '/proc/meminfo', '/dev/urandom', '/dev/random'):
            allow(path, READ_FILE)
        allow('/dev/null', READ_FILE | 1 << 1)
        allow('/dev/zero', READ_FILE)
        for path in (WORK / 'inputs', WORK / 'https'):
            allow(path, READ)
        allow(source.parent if python else source, READ if python else READ_FILE)
        for path in (GUEST, WORK / '.tmp'):
            allow(path, READ | WRITE)
        checked(LIBC.prctl(38, 1, 0, 0, 0))
        checked(LIBC.syscall(446, rules_fd, 0))
    finally:
        os.close(rules_fd)


def seccomp_lib():
    lib = ctypes.CDLL('libseccomp.so.2', use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_notify_fd.argtypes = [ctypes.c_void_p]
    return lib


def seccomp(broker):
    lib = broker.lib
    context = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context:
        raise MemoryError('无法创建进程过滤器')
    try:
        # Keep all descendants in this process group. Prevent metadata changes on same-UID trusted inputs.
        blocked = ('setsid setpgid unshare setns ptrace process_vm_writev pidfd_getfd pidfd_send_signal '
                   'socket io_uring_setup io_uring_enter io_uring_register '
                   'chown fchown lchown fchownat sched_setaffinity sched_setscheduler sched_setparam '
                   'sched_setattr setpriority ioprio_set '
                   'setxattr lsetxattr fsetxattr removexattr lremovexattr fremovexattr '
                   'open_by_handle_at').split()
        for name in blocked:
            number = syscall_number(lib, name)
            if number < 0 or lib.seccomp_rule_add(context, 0x50000 | errno.EPERM, number, 0) != 0:
                raise RuntimeError('进程过滤器规则无效：' + name)
        # Filesystem-specific ioctl writes can change metadata without a write-open file descriptor.
        if lib.seccomp_rule_add(context, 0x50000 | errno.ENOTTY, syscall_number(lib, 'ioctl'), 0) != 0:
            raise RuntimeError('文件设备规则未启用')
        class Comparison(ctypes.Structure):
            _fields_ = [('index', ctypes.c_uint), ('op', ctypes.c_int),
                        ('a', ctypes.c_uint64), ('b', ctypes.c_uint64)]
        other_pid = Comparison(0, 1, 0, 0)  # prlimit64: SCMP_CMP_NE(0)
        rc = lib.seccomp_rule_add_array(ctypes.c_void_p(context), 0x50000 | errno.EPERM,
                                        syscall_number(lib, 'prlimit64'), 1, ctypes.byref(other_pid))
        if rc != 0:
            raise RuntimeError('进程资源规则未启用')
        for name in METADATA:
            if lib.seccomp_rule_add(context, 0x7fc00000, syscall_number(lib, name), 0) != 0:
                raise RuntimeError('无法隔离文件元数据：' + name)
        if lib.seccomp_load(context) != 0:
            raise RuntimeError('进程过滤器未启用')
        listener = checked(lib.seccomp_notify_fd(context))
        socket.send_fds(broker.child, [b'L'], [listener])
    finally:
        lib.seccomp_release(context)


def restrict(source, python, broker):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Load libseccomp through the trusted dynamic loader before granting guest code control.
    seccomp(broker)
    landlock(source, python)
