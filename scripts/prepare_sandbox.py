"""Prepare the local Docker sandbox and verify offline execution before marking it ready."""
import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def atomic_write(path, body):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(body)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def validate_running_environment(settings):
    root = settings.sandbox_data_dir
    pid = int((root / 'server.pid').read_text())
    entries = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    values = dict(entry.split(b'=', 1) for entry in entries if b'=' in entry)
    if os.fsdecode(values.get(b'AVATAR_SANDBOX_IMAGE', b'avatar-sandbox:1.7.1')) != settings.sandbox_image:
        raise RuntimeError('AVATAR_SANDBOX_IMAGE 已改变，请排空任务，停止并重新启动控制端')
    if int(values.get(b'AVATAR_SANDBOX_PIDS_LIMIT', b'128')) != settings.sandbox_pids_limit:
        raise RuntimeError('AVATAR_SANDBOX_PIDS_LIMIT 已改变，请排空任务后重启控制端')
    initial = int(values.get(b'AVATAR_SANDBOX_STORAGE_MIB', b'5120'))
    if initial != settings.sandbox_storage_mib:
        print(f'控制端启动时的备用盘配额为 {initial} MiB，当前配置为 {settings.sandbox_storage_mib} MiB；'
              '新初始值在重启控制端后生效。任务继续使用平台当前配额。', file=sys.stderr)


def native_tools(*names):
    return subprocess.check_output(
        ['bash', '-ec', 'source deploy/env.sh >&2; for tool do avatar_native_tool "$tool"; done',
         'prepare_sandbox', *names], cwd=ROOT, text=True).splitlines()


BASE_IMAGE = 'python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3'


def cli_packages(platform):
    # Bookworm published a binary-only rebuild of bc on amd64, not arm64.
    bc = {'linux/amd64': '1.07.1-3+b1', 'linux/arm64': '1.07.1-3'}[platform]
    return ('jq=1.6-2.1+deb12u3 gawk=1:5.2.1-2 file=1:5.44-3 sqlite3=3.40.1-2+deb12u2 '
            f'bc={bc} diffutils=1:3.8-4 zip=3.0-13+deb12u1 unzip=6.0-28+deb12u1 '
            'xz-utils=5.4.1-1+deb12u2 poppler-utils=22.12.0-2+deb12u3 libseccomp2=2.5.4-1+deb12u1')


def build_inputs(root, platform, base):
    requirements = ROOT / 'sandbox/requirements.txt'
    packages = cli_packages(platform)
    identity = sha256((platform + BASE_IMAGE + packages).encode() + requirements.read_bytes()).hexdigest()[:20]
    cache = root / 'build-cache'
    cache.mkdir(mode=0o700, exist_ok=True)
    location = cache / identity
    if location.is_dir():
        return location
    font = Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')
    if not font.is_file():
        raise RuntimeError('构建镜像需要 fonts-noto-cjk；也可用 docker load 预载完整镜像')
    with TemporaryDirectory(dir=cache, prefix='prepare-') as temporary:
        stage = Path(temporary) / 'inputs'
        for name in ('debs', 'wheels', 'cjk'):
            (stage / name).mkdir(parents=True)
        shutil.copyfile(font, stage / 'cjk' / font.name)
        # Download signed Debian packages with the exact target distribution and existing host proxy.
        proxy_env = [part for name in ('http_proxy', 'https_proxy', 'no_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY')
                     if name in os.environ for part in ('--env', name)]
        apt = ('sed -i s,http://deb.debian.org,https://deb.debian.org,g /etc/apt/sources.list.d/debian.sources; '
               'apt-get -q -o APT::Update::Error-Mode=any update; '
               'apt-get -y --no-install-recommends --download-only install ' + packages +
               '; cp /var/cache/apt/archives/*.deb /out/')
        run = ['docker', 'run', '--rm', '--pull=never', '--platform', platform, '--network=host', *proxy_env]
        subprocess.run([*run, '--mount',
                        f'type=bind,source={stage / "debs"},target=/out', base, 'sh', '-ec', apt], check=True)
        # Resolve wheel tags with the exact interpreter and libc used by the execution image.
        subprocess.run([*run, '--user', f'{os.getuid()}:{os.getgid()}', '--mount',
                        f'type=bind,source={stage / "wheels"},target=/out', '--mount',
                        f'type=bind,source={requirements},target=/requirements.txt,readonly', base,
                        'python', '-m', 'pip', 'download', '--no-cache-dir', '--only-binary=:all:',
                        '-d', '/out', '-r', '/requirements.txt'], check=True)
        stage.rename(location)
    return location


def prepare_images(settings):
    platform = {'x86_64': 'linux/amd64', 'aarch64': 'linux/arm64'}.get(os.uname().machine)
    if not platform:
        raise RuntimeError('托管沙箱仅支持 x86_64 或 aarch64 Linux')
    fuse = shutil.which('fuse2fs') or settings.sandbox_data_dir / 'disk-tools/usr/bin/fuse2fs'
    native_tools('docker', 'findmnt', 'mkfs.ext4', 'debugfs', 'fusermount3', str(fuse))
    image = settings.sandbox_image
    inspect = ['docker', 'image', 'inspect', image]
    inspected = subprocess.run(inspect, capture_output=True)
    if inspected.returncode:
        if settings.sandbox_offline:
            raise RuntimeError(f'离线模式缺少镜像 {image}，请先 docker load')
        base = subprocess.check_output(
            ['bash', '-ec', 'source deploy/env.sh >&2; avatar_docker_image "$1"', 'prepare_sandbox', BASE_IMAGE],
            cwd=ROOT, text=True).strip()
        cache = build_inputs(settings.sandbox_data_dir, platform, base)
        contexts = [arg for name in ('debs', 'wheels', 'cjk')
                    for arg in ('--build-context', f'{name}={cache/name}')]
        subprocess.run(['docker', 'build', '--platform', platform, '--network=none',
                        '--build-arg', f'BASE_IMAGE={base}', *contexts, '-t', image, str(ROOT/'sandbox')], check=True)
        inspected = subprocess.run(inspect, capture_output=True, check=True)
    metadata = json.loads(inspected.stdout)[0]
    if f"{metadata['Os']}/{metadata['Architecture']}" != platform:
        raise RuntimeError(f'镜像 {image} 与主机架构不符，请导入或重建 {platform} 镜像')


async def check(settings):
    import psycopg
    from avatar.core.resource_budget import ResourcePolicy
    from avatar.sandbox.factory import create_sandbox_backend
    backend = create_sandbox_backend(settings)
    try:
        if url := os.getenv('DATABASE_URL'):
            # The control plane can be prepared before the application database is started.
            try:
                with psycopg.connect(url, connect_timeout=3) as db:
                    db.execute('SET TRANSACTION READ ONLY')
                    if db.execute("SELECT to_regclass('settings')").fetchone()[0]:
                        row = db.execute("SELECT value FROM settings WHERE key='rag_resource_policy'").fetchone()
                        if row and (policy := ResourcePolicy.model_validate_json(row[0]).sandbox):
                            backend.configure(policy)
            except psycopg.OperationalError:
                print('平台数据库暂不可用，本次自检采用部署默认配额。', file=sys.stderr)
        print(f'自检容器存储配额 {backend.policy.storage_mib} MiB。')
        await backend.healthcheck()
    finally:
        await backend.aclose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('prepare','check','initialize','validate'), default='prepare')
    args = parser.parse_args()
    os.chdir(ROOT)
    if os.environ.pop('_AVATAR_SANDBOX_ENV_READY', None) != '1':
        os.execvp('bash', ['bash', '-ec', 'source deploy/env.sh; export _AVATAR_SANDBOX_ENV_READY=1; exec "$@"',
                           'prepare_sandbox', sys.executable, __file__, *sys.argv[1:]])
    from avatar.core.config import Settings
    settings = Settings(data_dir=Path(os.getenv('AVATAR_DATA_DIR') or ROOT/'data').resolve(),
                        **Settings.sandbox_options())
    root = settings.sandbox_data_dir
    if not settings.sandbox_enabled:
        raise SystemExit('请先设置 sandbox.enabled: true')
    if settings.sandbox_network_policy != 'deny' or not 1 <= settings.sandbox_pids_limit <= 1024:
        raise ValueError('Docker 沙箱需要有效 PID 限额及 deny 策略')
    from avatar.sandbox.limits import private_directory
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(root)
    if args.mode == 'validate':
        validate_running_environment(settings)
        return
    if args.mode == 'initialize':
        legacy = [name for name in ('api.key', 'config.toml', 'store.db', 'venv', 'metadata')
                  if (root / name).exists()]
        if legacy:
            print('发现旧 OpenSandbox 文件：' + '、'.join(legacy) + '。请按部署文档核实备份后手动清理。', file=sys.stderr)
        prepare_images(settings)
        return
    if args.mode == 'prepare':
        subprocess.run([str(ROOT/'sandbox/service.sh'), 'start'], check=True)
    marker = root/'ready'
    marker.unlink(missing_ok=True)
    asyncio.run(check(settings))
    atomic_write(marker, (settings.sandbox_image+' deny\n').encode())
    print('Docker 非 root、断网、NumPy、Matplotlib、Bash 及文件往返自检通过。')


if __name__ == '__main__':
    main()
