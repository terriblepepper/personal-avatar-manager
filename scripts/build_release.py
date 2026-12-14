"""Build a shareable release from explicit inputs; never export a running instance."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def build(project, output, *formats):
    subprocess.run([sys.executable, '-m', 'build', '--no-isolation',
                    *formats, '--outdir', str(output), str(project)], check=True, cwd=ROOT)


def copy_release_dependencies(staging):
    packages = tomllib.loads((ROOT / 'uv.lock').read_text())['package']
    wheels = []
    for name in ('opensandbox', 'httpx-sse', 'redis', 'wit', 'acps-sdk', 'wit-acps-identity', 'wit-acps-amp', 'wit-acps-task-runtime', 'aiokafka'):
        locked = [w for p in packages if p['name'] == name for w in p['wheels']]
        if len(locked) != (2 if name in ('wit', 'aiokafka') else 1):
            raise ValueError(f'{name} 缺少唯一匹配的锁定依赖')
        wheels.extend(locked)
    kafka, = [p for p in packages if p['name'] == 'confluent-kafka']
    for arch in ('x86_64', 'aarch64'):
        wheel, = [w for w in kafka['wheels'] if w['url'].endswith(f'cp314-cp314-manylinux_2_28_{arch}.whl')]
        wheels.append(wheel)
    for wheel in wheels:
        filename = wheel.get('filename') or wheel['url'].rsplit('/', 1)[1]
        source = ROOT / 'vendor' / 'wheels' / filename
        if 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest() != wheel['hash']:
            raise ValueError(f'{filename} 与 uv.lock 不符')
        shutil.copy2(source, staging / 'dependencies' / filename)
    # Only public deployment inputs belong in the ZIP, even when building on a live host.
    for folder, names in (
        ('', ('run.sh', 'service.sh')),
        ('deploy', ('env.sh', 'personal-avatar.service.in', 'town-integration.yaml.example', 'wit-identity.example.json')),
        ('redis', ('service.sh', 'redis.conf')),
        ('kafka', ('service.sh', 'broker.env')),
        ('sandbox', ('service.sh', 'config.toml.example', 'Dockerfile', 'requirements.txt', 'runner.py',
                     'runner_limits.py', 'runner_metadata.py', 'server.py', 'disk.py')),
        ('scripts', ('prepare_sandbox.py', 'install_runtime.py', 'manage_accounts.py', 'manage_entities.py',
                     'init_system_identity.py', 'wit_identity.py', 'migrate_domain_storage.py',
                     'upgrade_aip_identities.py')),
    ):
        target = staging / folder
        target.mkdir(exist_ok=True)
        for name in names:
            shutil.copy2(ROOT / folder / name, target / name)


def main():
    parser = argparse.ArgumentParser(description='构建 wheel、源码包和含依赖的离线 ZIP')
    parser.add_argument('--online-frontend', action='store_true', help='允许 npm 下载缺少的前端依赖')
    args = parser.parse_args()
    frontend = ROOT / 'frontend'
    npm = shutil.which('npm')
    if not npm:
        raise SystemExit('构建 Release 需要 Node.js >=22.12 和 npm；运行包无需 Node.js')
    npm_env = {**os.environ, 'npm_config_offline': 'false' if args.online_frontend else 'true',
               'npm_config_prefer_offline': 'true'}
    subprocess.run([npm, 'ci', '--no-audit', '--no-fund'], cwd=frontend, check=True, env=npm_env)
    subprocess.run([npm, 'run', 'build'], cwd=frontend, check=True, env=npm_env)
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    output = ROOT / 'dist'
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='avatar-release-') as directory:
        staging = Path(directory)
        # Default frontend flow rebuilds the wheel from the generated sdist.
        build(ROOT, staging)
        wheels = staging / 'dependencies'
        wheels.mkdir()
        copy_release_dependencies(staging)
        build(ROOT / 'vendor' / 'EverOS', wheels, '--wheel')
        shutil.copy2(ROOT / 'docs' / '打包与组件部署.md', staging / '安装说明.md')
        shutil.copy2(ROOT / '.env.example', staging / 'config.env.example')
        shutil.copy2(ROOT / 'config.example.yaml', staging / 'config.example.yaml')
        for guide in ('PostgreSQL运行.md', '操作手册.md'):
            shutil.copy2(ROOT / 'docs' / guide, staging / guide)
        files = sorted(path for path in staging.rglob('*') if path.is_file())
        checksums = '\n'.join(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.relative_to(staging).as_posix() for path in files)
        manifest = staging / 'SHA256SUMS'
        manifest.write_text(checksums + '\n')
        archive = output / f'personal-avatar-manager-{version}.zip'
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted([*files, manifest]):
                info = zipfile.ZipInfo.from_file(path, path.relative_to(staging))
                info.create_system = 3
                executable = path.name in ('run.sh', 'service.sh')
                info.external_attr = (0o100755 if executable else 0o100644) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open('rb') as source, bundle.open(info, 'w') as member:
                    shutil.copyfileobj(source, member)
        for path in staging.glob('personal_avatar_manager-*'):
            shutil.copy2(path, output / path.name)
        print(f'可分发包：{archive}')


if __name__ == '__main__':
    main()
