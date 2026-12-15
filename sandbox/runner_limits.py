"""Linux restrictions applied before dispatching guest Python or Bash."""
import ctypes
import errno
import os
from pathlib import Path
import re
import resource
import socket
import stat
import termios

from runner_metadata import METADATA, syscall_number


WORK = Path('/mnt/avatar-disk/workspace')
RUNTIME = WORK / '_runtime'
GUEST = WORK / 'work'
READ_FILE = 1 << 2
READ = READ_FILE | 1 << 3
WRITE = (1 << 1 | 1 << 4 | 1 << 5 | 1 << 7 | 1 << 8 | 1 << 12 | 1 << 13 | 1 << 14)
LIBC = ctypes.CDLL(None, use_errno=True)


IPC_MARKER = Path('/run/avatar-managed-ipc-v1')
MOUNTINFO = Path('/proc/self/mountinfo')
DOCKER_FILES = frozenset(('/etc/resolv.conf', '/etc/hosts', '/etc/hostname'))


def managed_unix_ipc(requested):
    if not requested:
        return False
    # On ABI 6–8 a pathname connect cannot be mediated by Landlock. Require the controller's
    # read-only attestation and the entire private mount topology before accepting such names.
    try:
        mounts = {}
        for line in MOUNTINFO.read_text().splitlines():
            fields, filesystem = line.split(' - ', 1)
            root, target, options = fields.split()[3:6]
            kind = filesystem.split()[0]
            flags = set(options.split(','))
            if target in mounts:
                return False
            mounts[target] = (kind, root, flags)
        required = {'/': ('overlay', 'ro'), '/dev': ('tmpfs', 'rw'), '/proc': ('proc', 'rw'),
                    '/dev/pts': ('devpts', 'rw'), '/sys': ('sysfs', 'ro'), '/sys/fs/cgroup': ('cgroup2', 'ro'),
                    str(WORK): ('fuse.fuse2fs', 'rw')}
        if any(target not in mounts or mounts[target][:2] != (kind, '/') or mode not in mounts[target][2]
               for target, (kind, mode) in required.items()):
            return False
        if not {'nosuid', 'nodev', 'noexec'} <= mounts[str(WORK)][2]:
            return False
        files = DOCKER_FILES | {str(IPC_MARKER)}
        host_binds = files | {str(WORK.parent)}
        if not host_binds <= mounts.keys():
            return False
        for target, (kind, root, flags) in mounts.items():
            if target in required:
                continue
            if target in host_binds:
                if kind not in ('ext2', 'ext3', 'ext4', 'xfs', 'btrfs', 'zfs') or root == '/' or 'ro' not in flags:
                    return False
                if target in files and not stat.S_ISREG(os.lstat(target).st_mode):
                    return False
            elif target == '/dev/mqueue':
                if (kind, root) != ('mqueue', '/'):
                    return False
            elif re.fullmatch(r'/proc/(bus|fs|irq|sys|sysrq-trigger)', target):
                if (kind, root) != ('proc', target[5:]) or 'ro' not in flags:
                    return False
            elif re.fullmatch(r'/proc/(interrupts|kcore|keys|latency_stats|timer_list)', target):
                if (kind, root) != ('tmpfs', '/null'):
                    return False
            elif re.fullmatch(r'/proc/(acpi|asound|scsi)|/sys/(firmware|devices/virtual/powercap|'
                              r'devices/system/cpu/cpu[0-9]+/thermal_throttle)', target):
                if (kind, root) != ('tmpfs', '/') or 'ro' not in flags:
                    return False
            else:
                return False
        fd = os.open(IPC_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            mode = os.fstat(fd).st_mode
            token = b'avatar-managed-unix-ipc-v1\n'
            return stat.S_ISREG(mode) and not mode & 0o022 and os.read(fd, len(token) + 1) == token
        finally:
            os.close(fd)
    except (OSError, ValueError, IndexError):
        return False


def checked(result):
    if result == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def landlock_abi():
    if os.uname().machine not in ('x86_64', 'aarch64'):
        raise RuntimeError('执行沙箱仅支持 x86_64 或 aarch64 Linux')
    abi = checked(LIBC.syscall(444, 0, 0, 1))
    if abi < 1:
        raise RuntimeError(f'执行沙箱需要 Landlock ABI >= 1，当前为 {abi}；请升级本地 Docker 宿主内核')
    return abi


def landlock(source, python, abi, managed_ipc=False):
    # ABI 9 added resolution control for filesystem Unix sockets, distinct from abstract names.
    resolve_unix = 1 << 16 if abi >= 9 else 0
    # REFER, TRUNCATE, IOCTL_DEV, network and scopes were added in different ABIs.
    bits = 16 if abi >= 5 else 15 if abi >= 3 else 14 if abi == 2 else 13
    mask = (1 << bits) - 1 | resolve_unix
    fields = [mask]
    if abi >= 4:
        fields.append(3)
    if abi >= 6:
        fields.append(3)
    rules = (ctypes.c_uint64 * len(fields))(*fields)
    rules_fd = checked(LIBC.syscall(444, ctypes.byref(rules), ctypes.sizeof(rules), 0))

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [('access', ctypes.c_uint64), ('directory', ctypes.c_int32)]

    def allow(path, access):
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            rule = Beneath(access & mask, fd)
            checked(LIBC.syscall(445, rules_fd, 1, ctypes.byref(rule), 0))
        finally:
            os.close(fd)

    try:
        for path in ('/usr', '/bin', '/lib', '/lib64'):
            if os.path.exists(path):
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
            # Same-domain pathname peers are reachable without granting RESOLVE_UNIX across domains.
            allow(path, READ | WRITE | (1 << 9 if resolve_unix or managed_ipc else 0))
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


class Comparison(ctypes.Structure):
    _fields_ = [('index', ctypes.c_uint), ('op', ctypes.c_int),
                ('a', ctypes.c_uint64), ('b', ctypes.c_uint64)]


def deny(lib, context, name, error, condition=None):
    number = syscall_number(lib, name)
    action = 0x50000 | error
    if condition is None:
        result = lib.seccomp_rule_add(context, action, number, 0)
    else:
        result = lib.seccomp_rule_add_array(ctypes.c_void_p(context), action, number, 1, ctypes.byref(condition))
    if number < 0 or result != 0:
        raise RuntimeError('进程过滤器规则无效：' + name)


def ipc_rules(lib, context, abi, managed_ipc=False):
    ne, lt, eq, gt, masked_eq = 1, 2, 4, 6, 7
    unix_only = Comparison(0, ne, socket.AF_UNIX, 0)
    for name in ('socket', 'socketpair'):
        deny(lib, context, name, errno.EPERM, unix_only)
    if abi < 9:
        # Before ABI 9, read-only bind mounts do not prevent connects to pathname sockets.
        if abi < 6 or not managed_ipc:
            for name in ('connect', 'bind', 'listen'):
                deny(lib, context, name, errno.EPERM)
        # Allow creation of local streams and connected stream pairs. Datagram endpoints can
        # address another peer without connect(); ignore NONBLOCK/CLOEXEC in the type test.
        for kind in range(16):
            if kind != socket.SOCK_STREAM:
                for name in ('socket', 'socketpair'):
                    deny(lib, context, name, errno.EPERM, Comparison(1, masked_eq, 15, kind))
    # Permit only these Linux tty/descriptor queries and nonblocking mode. libseccomp permits
    # one comparison per argument per rule, so express the small complement between the endpoints.
    allowed = {termios.TCGETS, termios.TIOCGWINSZ, termios.FIONREAD, termios.FIONBIO,
               termios.FIOCLEX, termios.FIONCLEX}
    low, high = min(allowed), max(allowed)
    deny(lib, context, 'ioctl', errno.ENOTTY, Comparison(1, lt, low, 0))
    deny(lib, context, 'ioctl', errno.ENOTTY, Comparison(1, gt, high, 0))
    for request in range(low + 1, high):
        if request not in allowed:
            deny(lib, context, 'ioctl', errno.ENOTTY, Comparison(1, eq, request, 0))


def seccomp(broker, abi, managed_ipc):
    lib = broker.lib
    context = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context:
        raise MemoryError('无法创建进程过滤器')
    try:
        # Keep all descendants in this process group. Prevent metadata changes on same-UID trusted inputs.
        blocked = ('setsid setpgid unshare setns ptrace process_vm_writev pidfd_getfd pidfd_send_signal '
                   'io_uring_setup io_uring_enter io_uring_register '
                   'fchown fchownat sched_setaffinity sched_setscheduler sched_setparam '
                   'sched_setattr setpriority ioprio_set '
                   'setxattr lsetxattr fsetxattr removexattr lremovexattr fremovexattr '
                   'open_by_handle_at').split()
        if os.uname().machine == 'x86_64':
            blocked.extend(('chown', 'lchown'))
        if abi < 6:
            # No signal scope yet: never let the guest signal the supervisor or container init.
            blocked.extend(('kill', 'tkill', 'tgkill', 'rt_sigqueueinfo', 'rt_tgsigqueueinfo'))
        if abi < 3:
            # All staged files are 0400. Do not allow path truncation on old kernels.
            blocked.append('truncate')
        for name in blocked:
            deny(lib, context, name, errno.EPERM)
        ipc_rules(lib, context, abi, managed_ipc)
        deny(lib, context, 'prlimit64', errno.EPERM, Comparison(0, 1, 0, 0))
        for name in METADATA:
            if lib.seccomp_rule_add(context, 0x7fc00000, syscall_number(lib, name), 0) != 0:
                raise RuntimeError('无法隔离文件元数据：' + name)
        if lib.seccomp_load(context) != 0:
            raise RuntimeError('进程过滤器未启用')
        listener = checked(lib.seccomp_notify_fd(context))
        socket.send_fds(broker.child, [b'L'], [listener])
    finally:
        lib.seccomp_release(context)


def restrict(source, python, broker, managed_ipc):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Load libseccomp through the trusted dynamic loader before granting guest code control.
    abi = landlock_abi()
    seccomp(broker, abi, managed_ipc)
    landlock(source, python, abi, managed_ipc)
