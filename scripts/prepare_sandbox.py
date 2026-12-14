"""Prepare managed OpenSandbox and verify offline execution before marking it ready."""
import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import tomllib
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SERVER_VERSION = '1.3.0'


def atomic_write(path, body):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(body)
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def managed_config(settings, *, running):
    from avatar.sandbox.limits import private_directory

    url = urlsplit(settings.sandbox_url)
    if (url.hostname != '127.0.0.1' or url.scheme != 'http' or not url.port or url.username is not None
            or url.path not in ('', '/') or url.query or url.fragment or settings.sandbox_network_policy != 'deny'
            or not 1 <= settings.sandbox_pids_limit <= 1024):
        raise ValueError('托管控制端需要回环 HTTP 地址、有效 PID 限额及 deny 策略')
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = private_directory(settings.sandbox_data_dir)
    workspace = private_directory(root / 'workspaces')
    keyfile = root / 'api.key'
    if not keyfile.exists():
        if running:
            raise RuntimeError('运行中的服务缺少 api.key')
        atomic_write(keyfile, (settings.sandbox_api_key or secrets.token_urlsafe(32)).encode())
    if keyfile.is_symlink() or not keyfile.is_file() or keyfile.stat().st_mode & 0o077:
        raise ValueError('api.key 须为 0600 普通文件')
    key = keyfile.read_text().strip()
    if not key or (settings.sandbox_api_key and settings.sandbox_api_key != key):
        raise ValueError('托管 API 密钥配置不一致')
    template = (ROOT / 'sandbox/config.toml.example').read_text()
    values = {'PORT': url.port, 'PIDS': settings.sandbox_pids_limit, 'KEY': key,
              'WORKSPACES': str(workspace), 'STORE': str(root/'store.db')}
    for name, value in values.items():
        template = template.replace('@'+name+'@', json.dumps(value, ensure_ascii=False))
    config = root / 'config.toml'
    if config.is_symlink():
        raise ValueError('config.toml 路径无效')
    if not config.exists() or config.read_text() != template:
        if running:
            raise RuntimeError('托管配置已改变，请停止控制端后重新准备')
        atomic_write(config, template.encode())
        (root / 'ready').unlink(missing_ok=True)
    config.chmod(0o600)
    return tomllib.loads(template)


def validate_running_environment(settings):
    root = settings.sandbox_data_dir
    pid = int((root / 'server.pid').read_text())
    entries = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    values = dict(entry.split(b'=', 1) for entry in entries if b'=' in entry)
    if os.fsdecode(values.get(b'AVATAR_SANDBOX_IMAGE', b'avatar-sandbox:2.0')) != settings.sandbox_image:
        raise RuntimeError('AVATAR_SANDBOX_IMAGE 已改变，请排空任务，停止并重新启动控制端')
    initial = int(values.get(b'AVATAR_SANDBOX_STORAGE_MIB', b'5120'))
    if initial != settings.sandbox_storage_mib:
        print(f'控制端启动时的备用盘配额为 {initial} MiB，当前配置为 {settings.sandbox_storage_mib} MiB；'
              '新初始值在重启控制端后生效。任务继续使用平台当前配额。', file=sys.stderr)


def native_tools(*names):
    return subprocess.check_output(
        ['bash', '-ec', 'source deploy/env.sh >&2; for tool do avatar_native_tool "$tool"; done',
         'prepare_sandbox', *names], cwd=ROOT, text=True).splitlines()


def install_server(venv, offline):
    python = str(venv / 'bin/python')
    package = 'opensandbox-server==' + SERVER_VERSION
    links = []
    if location := os.getenv('AVATAR_SANDBOX_WHEELHOUSE'):
        directory = Path(location).resolve(strict=True)
        if not directory.is_dir():
            raise ValueError('AVATAR_SANDBOX_WHEELHOUSE 必须指向 wheel 目录')
        links = ['--find-links', str(directory)]
    if offline and not links:
        raise ValueError('离线安装控制端需要 AVATAR_SANDBOX_WHEELHOUSE')
    uv, = native_tools('uv')
    flags = ['--offline', '--no-python-downloads'] if offline else []
    subprocess.run([uv, 'venv', '--allow-existing', *flags, '--python', sys.executable, str(venv)], check=True)
    command = [uv, 'pip', 'install', '--python', python]
    if offline:
        command.extend(['--offline', '--no-index'])
    subprocess.run([*command, *links, package], check=True)


BASE_IMAGE = 'python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3'
CLI_PACKAGES = 'jq gawk file sqlite3 bc diffutils zip unzip xz-utils poppler-utils libseccomp2'


def build_inputs(root, platform):
    requirements = ROOT / 'sandbox/requirements.txt'
    identity = sha256((platform + BASE_IMAGE + CLI_PACKAGES).encode() + requirements.read_bytes()).hexdigest()[:20]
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
               'apt-get -y --no-install-recommends --download-only install ' + CLI_PACKAGES +
               '; cp /var/cache/apt/archives/*.deb /out/')
        run = ['docker', 'run', '--rm', '--platform', platform, '--network=host', *proxy_env]
        subprocess.run([*run, '--mount',
                        f'type=bind,source={stage / "debs"},target=/out', BASE_IMAGE, 'sh', '-ec', apt], check=True)
        # Resolve wheel tags with the exact interpreter and libc used by the execution image.
        subprocess.run([*run, '--user', f'{os.getuid()}:{os.getgid()}', '--mount',
                        f'type=bind,source={stage / "wheels"},target=/out', '--mount',
                        f'type=bind,source={requirements},target=/requirements.txt,readonly', BASE_IMAGE,
                        'python', '-m', 'pip', 'download', '--no-cache-dir', '--only-binary=:all:',
                        '-d', '/out', '-r', '/requirements.txt'], check=True)
        stage.rename(location)
    return location


def prepare_images(settings, config, offline=False):
    platform = {'x86_64': 'linux/amd64', 'aarch64': 'linux/arm64'}.get(os.uname().machine)
    if not platform:
        raise RuntimeError('托管沙箱仅支持 x86_64 或 aarch64 Linux')
    fuse = shutil.which('fuse2fs') or settings.sandbox_data_dir / 'disk-tools/usr/bin/fuse2fs'
    native_tools('docker', 'findmnt', 'mkfs.ext4', 'debugfs', 'fusermount3', str(fuse))
    execd = config['runtime']['execd_image']
    for image in (execd, config['egress']['image'], settings.sandbox_image):
        inspected = subprocess.run(['docker', 'image', 'inspect', image], capture_output=True)
        if inspected.returncode != 0:
            if offline:
                raise RuntimeError(f'离线模式缺少镜像 {image}，请先 docker load')
            if image != settings.sandbox_image:
                subprocess.run(['docker', 'pull', '--platform', platform, image], check=True)
            else:
                cache = build_inputs(settings.sandbox_data_dir, platform)
                contexts = [arg for name in ('debs', 'wheels', 'cjk')
                            for arg in ('--build-context', f'{name}={cache/name}')]
                subprocess.run(['docker', 'build', '--platform', platform, '--network=none',
                                '--build-arg', f'SANDBOX_UID={os.getuid()}', *contexts, '-t', image,
                                str(ROOT/'sandbox')], check=True)
            inspected = subprocess.run(['docker', 'image', 'inspect', image], capture_output=True, check=True)
        metadata = json.loads(inspected.stdout)[0]
        if f"{metadata['Os']}/{metadata['Architecture']}" != platform:
            raise RuntimeError(f'镜像 {image} 与主机架构不符，请导入或重建 {platform} 镜像')
        if image == settings.sandbox_image:
            cfg = metadata['Config']
            if cfg['User'].split(':')[0] != str(os.getuid()):
                raise RuntimeError('沙箱镜像的 SANDBOX_UID 与服务账户不同，请按本机 UID 重建')
            label = (cfg.get('Labels') or {}).get('avatar.execd.baked')
            if (image == 'avatar-sandbox:2.0' or label) and label != execd:
                raise RuntimeError('镜像烘焙的 execd 版本与控制端不符')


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
        raise SystemExit('请先启用 AVATAR_SANDBOX_MANAGED=1 或配置外部 OpenSandbox')
    if args.mode in ('initialize', 'validate'):
        if not settings.sandbox_managed:
            raise SystemExit('此操作需要本地托管模式')
        config = managed_config(settings, running=args.mode == 'validate')
        if args.mode == 'validate':
            validate_running_environment(settings)
        else:
            offline = settings.sandbox_offline
            venv = root / 'venv'
            executable = venv / 'bin/opensandbox-server'
            if not executable.is_file():
                install_server(venv, offline)
            version = subprocess.check_output([str(venv/'bin/python'), '-c',
                "from importlib.metadata import version; print(version('opensandbox-server'))"], text=True).strip()
            if version != SERVER_VERSION:
                raise RuntimeError('控制端虚拟环境版本与平台要求不匹配')
            prepare_images(settings, config, offline)
        return
    if settings.sandbox_managed and args.mode == 'prepare':
        subprocess.run([str(ROOT/'sandbox/service.sh'), 'start'], check=True)
    settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = root/'ready'
    marker.unlink(missing_ok=True)
    asyncio.run(check(settings))
    atomic_write(marker, (settings.sandbox_image+' deny\n').encode())
    print('OpenSandbox 非 root、断网、NumPy 计算及文件往返自检通过。')


if __name__ == '__main__':
    main()
