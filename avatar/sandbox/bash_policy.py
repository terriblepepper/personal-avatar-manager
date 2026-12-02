"""Reject unsupported command requests early. The image enforces access for every child."""
import re
from pathlib import PurePosixPath

SENSITIVE = re.compile(r'/(?:opt/opensandbox|workspace/_runtime|mnt/avatar-disk/workspace/_runtime|proc/1|etc/shadow|dev/mem)(?=/|[\s\x27\x22;|&<>)]|$)')
NETWORK = re.compile(r'(?:^|[;&|($\n])\s*(?:command\s+|exec\s+|/usr/(?:local/)?bin/)?(?:curl|wget|nc|ncat|netcat|ssh|scp|sftp)(?=\s|$)')
PIP = re.compile(r'\b(?:pip(?:3(?:\.\d+)?)?|python(?:3(?:\.\d+)?)?\s+-m\s+pip)\s+install\b([^\n;&|]*)')


def validate_bash(command, workdir='.'):
    if not isinstance(command, str) or not command.strip() or len(command.encode()) > 16000 or '\x00' in command:
        raise ValueError('沙箱命令须为 1 至 16000 字节有效文本')
    if not isinstance(workdir, str) or not workdir or '\x00' in workdir or len(workdir.encode()) > 4096:
        raise ValueError('沙箱工作目录无效')
    path = PurePosixPath(workdir)
    if '..' in path.parts or '_runtime' in path.parts or (path.is_absolute() and not path.is_relative_to('/workspace')):
        raise ValueError('沙箱工作目录须位于 /workspace 内')
    if SENSITIVE.search(command):
        raise ValueError('命令包含受保护的运行时路径')
    if NETWORK.search(command) or any('--no-index' not in item[1] for item in PIP.finditer(command)):
        raise ValueError('沙箱离线运行；请使用预装工具、/opt/wheelhouse 离线包或已授权 HTTPS 输入')
    if re.search(r'\bnohup\b', command) or re.search(r':\s*\(\s*\)\s*\{\s*:\s*\|', command):
        raise ValueError('沙箱禁止常驻任务或失控的进程派生，步骤结束即回收子进程')
