"""Prepare managed OpenSandbox and verify offline execution before marking it ready."""
import argparse
import asyncio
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


def prepare_images(settings, config):
    root = settings.sandbox_data_dir
    for image in (config['runtime']['execd_image'], config['egress']['image'], settings.sandbox_image):
        present = subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL).returncode == 0
        if present:
            if image == settings.sandbox_image:
                user = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Config.User}}',
                                                image], text=True).strip()
                if user.split(':')[0] != str(os.getuid()):
                    raise RuntimeError('沙箱镜像的 SANDBOX_UID 与服务账户不同，请按本机 UID 重建')
            continue
        if image != settings.sandbox_image:
            subprocess.run(['docker', 'pull', image], check=True)
            continue
        font = Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')
        if not font.is_file():
            raise RuntimeError('构建镜像需要 fonts-noto-cjk；也可用 docker load 预载完整镜像')
        with TemporaryDirectory(dir=root, prefix='build-') as location:
            build = Path(location)
            wheels = build / 'wheels'
            fonts = build / 'fonts'
            fonts.mkdir()
            shutil.copyfile(font, fonts / font.name)
            subprocess.run([sys.executable, '-m', 'pip', 'download', '--only-binary=:all:', '--python-version',
                            '3.13', '--implementation', 'cp', '--abi', 'cp313', '--platform', 'manylinux_2_28_x86_64',
                            '--platform', 'manylinux_2_27_x86_64', '--platform', 'manylinux2014_x86_64',
                            '--platform', 'manylinux_2_17_x86_64', '-d', str(wheels),
                            '-r', str(ROOT / 'sandbox/requirements.txt')], check=True)
            subprocess.run(['docker', 'build', '--network=none', '--build-arg', f'SANDBOX_UID={os.getuid()}', '--build-context', f'wheels={wheels}',
                            '--build-context', f'cjk={fonts}', '-t', image, str(ROOT/'sandbox')], check=True)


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
    from dotenv import load_dotenv
    from avatar.core.config import Settings
    os.chdir(ROOT)
    load_dotenv(ROOT / '.env', override=False)
    settings = Settings(data_dir=Path(os.getenv('AVATAR_DATA_DIR') or ROOT/'data').resolve(),
                        **Settings.sandbox_options())
    root = settings.sandbox_data_dir
    if not settings.sandbox_enabled:
        raise SystemExit('请先启用 AVATAR_SANDBOX_MANAGED=1 或配置外部 OpenSandbox')
    if args.mode in ('initialize', 'validate'):
        if not settings.sandbox_managed:
            raise SystemExit('此操作需要本地托管模式')
        config = managed_config(settings, running=args.mode == 'validate')
        if args.mode == 'initialize':
            venv = root / 'venv'
            executable = venv / 'bin/opensandbox-server'
            if not executable.is_file():
                subprocess.run(['uv', 'venv', '--allow-existing', '--python', sys.executable, str(venv)], check=True)
                subprocess.run(['uv','pip','install','--python',str(venv/'bin/python'),
                                'opensandbox-server=='+SERVER_VERSION], check=True)
            version = subprocess.check_output([str(venv/'bin/python'), '-c',
                "from importlib.metadata import version; print(version('opensandbox-server'))"], text=True).strip()
            if version != SERVER_VERSION:
                raise RuntimeError('控制端虚拟环境版本与平台要求不匹配')
            prepare_images(settings, config)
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
