"""运维命令、服务生命周期、构建资源与模块边界。"""
import ast
import fcntl
import importlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from avatar.runtime.ops_repository import SystemManagementRepository
from tests.support import current_user_id, login, upload_profile, word_document


# 运维入口的离线帮助、隔离安装与发行版本一致性

ROOT = Path(__file__).resolve().parents[1]


def test_workspace_cleanup_preserves_live_run_across_pid_namespaces(monkeypatch, tmp_path):
    from scripts import run_tests as workspace
    monkeypatch.setattr(workspace, 'TEST_ROOT', tmp_path / 'runs')
    with workspace.TestRun('active') as active:
        # Another namespace can observe a different process under the same PID.
        monkeypatch.setattr(workspace, 'process_start', lambda pid: 'different-namespace')
        workspace.clean_stale_runs()
        assert active.is_dir(), 'An active run must be protected independently of PID visibility'
    assert not active.exists()


@pytest.mark.parametrize(('mode', 'adapter'), [
    ('demo', 'DemoRegistrationProvider'),
    ('acps-direct', 'DirectRegistrationProvider'),
])
def test_environment_provider_controls_runtime_and_admin_mode(monkeypatch, tmp_path, mode, adapter, postgres_url):
    from fastapi.testclient import TestClient
    from avatar.api.app import create_app

    monkeypatch.setenv('DATABASE_URL', postgres_url)
    monkeypatch.setenv('AVATAR_DATA_DIR', str(tmp_path))
    monkeypatch.setenv('AVATAR_PROVIDER', mode)
    monkeypatch.setenv('AVATAR_WEB_APP_BASE_DOMAIN', 'id.example.test')
    app = create_app(run_worker=False)
    client = TestClient(app)
    try:
        assert type(app.state.service.provider).__name__ == adapter, 'Environment must select the active adapter'
        assert client.get('/api/health').json()['mode'] == mode, 'Health must report the configured mode'
        password = (tmp_path / 'initial-admin.txt').read_text().split('password: ')[1].strip()
        login(client, 'admin', password)
        result = client.get('/api/admin/settings')
        assert result.status_code == 200, result.text
        environment = result.json()['environment']
        assert environment['registration_adapter'] == adapter
        assert environment['registration_mode'] == mode
        monkeypatch.setenv('AVATAR_PROVIDER', 'different-after-startup')
        assert client.get('/api/admin/settings').json()['environment'] == environment, 'Startup information must stay consistent until the next start'
    finally:
        client.close()
        app.state.chat.rag.store.close()
        app.state.database.close()


def test_runtime_environment_reads_package_versions_and_manual_resources(monkeypatch, tmp_path):
    from importlib import metadata
    from avatar.core import config

    manual = tmp_path / 'docs/操作手册.md'
    manual.parent.mkdir()
    manual.write_text('operator manual')
    monkeypatch.setattr(config, 'ROOT', tmp_path)
    versions = {'wit': '8.7.6', 'acps-sdk': '5.4.3'}
    monkeypatch.setattr(metadata, 'version', lambda name: versions[name])
    settings = config.Settings(provider='acps-direct', web_app_base_domain='id.example.test', oidc_public_url='https://platform.test',
                               system_aip_enabled=True, system_aip_public_url='https://system.test:10000/aip/rpc',
                               entity_aip_enabled=True, entity_aip_port=12001, entity_aip_port_end=12010)
    environment = config.runtime_environment(settings, SimpleNamespace(mode='acps-direct'))
    assert environment == {
        'registration_adapter': 'SimpleNamespace', 'registration_mode': 'acps-direct',
        'communication': [{'name': 'Web', 'value': 'https://platform.test'},
                          {'name': '系统 mTLS AIP', 'value': 'https://system.test:10000/aip/rpc'},
                          {'name': '个人分身 mTLS AIP', 'value': '12001-12010',
                           'entity_aip_port': 12001, 'entity_aip_port_end': 12010}],
        'sandbox': {'backend': 'Docker', 'enabled': False},
        'framework_versions': versions, 'manual_path': str(manual.resolve()),
    }, 'Every environment field must describe the supplied deployment'
    manual.unlink()
    def missing(name):
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(metadata, 'version', missing)
    environment = config.runtime_environment(config.Settings(), SimpleNamespace())
    assert environment['manual_path'] is None, 'Absent resources must not produce an invented path'
    assert environment['framework_versions'] == {'wit': None, 'acps-sdk': None}
    assert [item['value'] for item in environment['communication'][1:]] == [None, None]


def test_runtime_environment_uses_actual_injected_adapter_mode():
    from avatar.core.config import Settings, runtime_environment
    from avatar.protocols.registration.base import DemoRegistrationProvider

    environment = runtime_environment(Settings(provider='acps-direct', web_app_base_domain='id.example.test'), DemoRegistrationProvider())
    assert environment['registration_adapter'] == 'DemoRegistrationProvider'
    assert environment['registration_mode'] == 'demo', 'An injected adapter must not be labelled with a different configured mode'


@pytest.mark.parametrize('name', ['build_release', 'prepare_sandbox'])
def test_preparation_help_exits_before_any_subprocess(name, monkeypatch, tmp_path):
    module = importlib.import_module('scripts.' + name)
    monkeypatch.setattr('sys.argv', [name, '--help'])
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    if hasattr(module, 'RUNTIME'):
        monkeypatch.setattr(module, 'RUNTIME', tmp_path / 'runtime')
    def forbidden(*args, **kwargs):
        pytest.fail('帮助命令不得构建、下载或执行外部程序')
    monkeypatch.setattr(module.subprocess, 'run', forbidden)
    with pytest.raises(SystemExit) as result:
        module.main()
    assert result.value.code == 0, '帮助命令应正常退出'
    assert not list(tmp_path.iterdir()), '帮助命令不得写运行目录'


def test_controller_rejects_missing_offline_image(tmp_path, monkeypatch):
    from avatar.core.config import Settings
    from scripts import prepare_sandbox

    assert 'bc=1.07.1-3+b1' in prepare_sandbox.cli_packages('linux/amd64').split()
    assert 'bc=1.07.1-3' in prepare_sandbox.cli_packages('linux/arm64').split()
    settings = Settings(data_dir=tmp_path, sandbox_offline=True)
    monkeypatch.setattr(prepare_sandbox, 'native_tools', lambda *names: None)
    def missing(args, **kwargs):
        assert args == ['docker', 'image', 'inspect', settings.sandbox_image]
        return subprocess.CompletedProcess(args, 1)
    monkeypatch.setattr(prepare_sandbox.subprocess, 'run', missing)
    with pytest.raises(RuntimeError, match='docker load'):
        prepare_sandbox.prepare_images(settings)


def test_running_controller_detects_image_and_initial_storage_changes(tmp_path, capsys):
    from avatar.core.config import Settings
    from scripts.prepare_sandbox import validate_running_environment

    options = Settings.sandbox_options({'AVATAR_SANDBOX_IMAGE': '', 'AVATAR_SANDBOX_STORAGE_MIB': '',
                                        'AVATAR_SANDBOX_PIDS_LIMIT': ''})
    assert (options['sandbox_image'], options['sandbox_storage_mib'], options['sandbox_pids_limit']) == (
        'avatar-sandbox:1.7.1', 5120, 128)
    initial = Settings(data_dir=tmp_path, sandbox_image='sandbox:test', sandbox_storage_mib=1024)
    initial.sandbox_data_dir.mkdir()
    process = subprocess.Popen(
        [sys.executable, '-c', 'import time\nprint("ready", flush=True)\ntime.sleep(30)'],
        env={**os.environ, 'AVATAR_SANDBOX_IMAGE': 'sandbox:test', 'AVATAR_SANDBOX_STORAGE_MIB': '1024'},
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert process.stdout.readline() == 'ready\n'
        (initial.sandbox_data_dir / 'server.pid').write_text(str(process.pid))
        validate_running_environment(initial)
        with pytest.raises(RuntimeError, match='AVATAR_SANDBOX_PIDS_LIMIT'):
            validate_running_environment(Settings(data_dir=tmp_path, sandbox_image='sandbox:test',
                                                  sandbox_pids_limit=256))
        assert not capsys.readouterr().err
        larger = Settings(data_dir=tmp_path, sandbox_image='sandbox:test', sandbox_storage_mib=2048)
        validate_running_environment(larger)
        warning = capsys.readouterr().err
        assert '1024' in warning and '2048' in warning
        with pytest.raises(RuntimeError, match='AVATAR_SANDBOX_IMAGE'):
            validate_running_environment(Settings(data_dir=tmp_path, sandbox_image='sandbox:other'))
    finally:
        process.terminate()
        process.wait(timeout=3)
        process.stdout.close()


def test_office_uses_existing_system_runtime_without_downloading(monkeypatch):
    from scripts import install_runtime
    calls = []
    monkeypatch.setattr(install_runtime.shutil, 'which', lambda name: '/usr/bin/libreoffice')
    monkeypatch.setattr(install_runtime.subprocess, 'run', lambda command, **options: calls.append(command))
    install_runtime.install_office()
    assert calls == [['/usr/bin/libreoffice', '--headless', '--version']]


def test_ocr_extracts_packages_inside_current_environment(monkeypatch, tmp_path):
    from scripts import install_runtime
    calls = []
    monkeypatch.setattr('sys.prefix', str(tmp_path))
    monkeypatch.setattr(install_runtime.shutil, 'which', lambda name: '/usr/bin/' + name)
    def run(command, **options):
        calls.append((command, options))
        if command[0] == 'apt-get':
            Path(options['cwd'], 'ocr.deb').touch()
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(install_runtime.subprocess, 'run', run)
    install_runtime.install_ocr()
    target = tmp_path / 'share/avatar-ocr'
    extraction = next(command for command, _ in calls if command[0] == 'dpkg-deb')
    assert extraction[-1] == str(target), 'deb 只解压到当前环境'
    command, options = calls[-1]
    assert command == [str(target / 'usr/bin/tesseract'), '--list-langs']
    assert options['env']['TESSDATA_PREFIX'] == str(target / 'usr/share/tesseract-ocr/5/tessdata')


def test_package_lock_and_runtime_versions_match(monkeypatch):
    from avatar.core.config import application_version

    monkeypatch.delenv('AVATAR_VERSION', raising=False)
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    packages = tomllib.loads((ROOT / 'uv.lock').read_text())['package']
    locked = next(package['version'] for package in packages if package['name'] == 'personal-avatar-manager')
    assert application_version() == project == locked


def test_environment_version_applies_to_platform_but_preserves_user_acs(monkeypatch, tmp_path, postgres_url):
    from avatar.api.app import create_app
    from avatar.core.config import Settings
    from avatar.protocols.identity.system import build_system_acs
    from avatar.protocols.identity.ontology import build_avatar_ontology_acs
    from avatar.protocols.identity.acs import AcsInput, build_acs

    monkeypatch.setenv('AVATAR_VERSION', ' 0.1.3+deployment.2 ')
    app = create_app(Settings(data_dir=tmp_path, database_url=postgres_url), run_worker=False)
    try:
        assert app.version == '0.1.3+deployment.2'
        assert build_system_acs()['version'] == app.version
        assert build_avatar_ontology_acs()['version'] == '1.0.0'
        personal = build_acs(AcsInput(name='用户的分身', version='2.5.7'), 'owner', 'https://example.com')
        assert personal['version'] == '2.5.7', '个人分身 ACS 使用用户填写的版本'
    finally:
        app.state.chat.rag.store.close()
        app.state.database.close()


@pytest.mark.parametrize('configured', ['', '  '])
def test_empty_version_uses_source_metadata_when_not_installed(monkeypatch, tmp_path, configured):
    from importlib import metadata
    from avatar.core import config

    (tmp_path / 'pyproject.toml').write_text('[project]\nversion = "0.1.3"\n')
    monkeypatch.setenv('AVATAR_VERSION', configured)
    monkeypatch.setattr(config, 'SOURCE_ROOT', tmp_path)
    def not_installed(name):
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(metadata, 'version', not_installed)
    assert config.application_version() == '0.1.3'


# Run service scripts against private files and owned processes, never a real service

@pytest.fixture
def service_workspace(tmp_path):
    root = tmp_path / 'platform & | path'
    root.mkdir()
    for name in ['run.sh', 'service.sh']:
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, root / name)
    for service in ('redis', 'kafka'):
        (root / service).mkdir()
        shutil.copy2(ROOT / service / 'service.sh', root / service / 'service.sh')
    shutil.copytree(ROOT / 'deploy', root / 'deploy')
    (root / '.venv/bin').mkdir(parents=True)
    (root / '.venv/bin/python').symlink_to(sys.executable)
    (root / 'data').mkdir()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    (root / '.env').write_text(f'AVATAR_PORT={port}\n')
    (root / 'uvicorn.py').write_text(f"""from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == '/api/health' else 404)
        self.end_headers()

server = HTTPServer(('127.0.0.1', {port}), Health)
Path('data/uvicorn.ready').touch()
server.serve_forever()
""")
    commands = root / 'commands.jsonl'
    binaries = root / 'bin'
    binaries.mkdir()
    systemctl = binaries / 'systemctl'
    systemctl.write_text(f'#!{sys.executable}\n' + """import json, os, signal, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ['AVATAR_TEST_COMMANDS'], 'a') as out:
    print(json.dumps(args), file=out)
pid_file = Path('data/manager.pid')
if 'show-environment' in args:
    sys.exit(0 if os.getenv('AVATAR_TEST_USER_MANAGER') else 1)
if 'start' in args:
    subprocess.run(['./run.sh', '--prepare'], check=True)
    with open('data/manager.log', 'a') as log:
        process = subprocess.Popen(['./run.sh', '--serve'], stdout=log, stderr=log,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    pid_file.write_text(str(process.pid))
elif 'show' in args and pid_file.exists():
    print(pid_file.read_text())
elif 'stop' in args and pid_file.exists():
    os.kill(int(pid_file.read_text()), signal.SIGTERM)
    pid_file.unlink()
""")
    systemctl.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith('AVATAR_') and k not in ('DATABASE_URL', 'PGDATA')}
    env.update(PATH=str(binaries) + os.pathsep + env['PATH'],
               XDG_CONFIG_HOME=str(root / 'config'), AVATAR_TEST_COMMANDS=str(commands),
               AVATAR_SANDBOX_ENABLED='0', AVATAR_KAFKA_MANAGED='0', AVATAR_REDIS_SOCKET='',
               AVATAR_PYTHON=sys.executable)
    def call(*args):
        return subprocess.run(['bash', str(root / 'service.sh'), *args], cwd=root,
                              env=env, capture_output=True, text=True, timeout=10)
    def calls():
        return [json.loads(line) for line in commands.read_text().splitlines()] if commands.exists() else []
    try:
        yield SimpleNamespace(root=root, env=env, call=call, calls=calls)
    finally:
        for name in ('avatar.pid', 'manager.pid'):
            pid_file = root / 'data' / name
            if pid_file.exists() and (pid := pid_file.read_text().strip()).isdigit():
                if Path(f'/proc/{pid}/cwd').resolve() == root:
                    os.kill(int(pid), 15)


def test_project_paths_and_reloading_an_exported_environment(service_workspace):
    ws = service_workspace
    env = dict(ws.env, AVATAR_KAFKA_MANAGED='0')
    env.pop('AVATAR_PYTHON')
    first = "AVATAR_PORT=18081\nAVATAR_HOST=old\nAVATAR_PYTHON=.venv/bin/python\nAVATAR_UV=bin/uv\n"
    (ws.root / '.env').write_text(first)
    (ws.root / 'bin/uv').symlink_to(sys.executable)
    script = r'''source deploy/env.sh
        (cd redis && test "$(avatar_native_tool "$AVATAR_PYTHON")" = "$AVATAR_ENV_ROOT/.venv/bin/python")
        (cd redis && export AVATAR_PYTHON=.venv/bin/python && test "$(avatar_native_tool "$AVATAR_PYTHON")" = "$AVATAR_ENV_ROOT/.venv/bin/python")
        (cd kafka && test "$(avatar_native_tool uv)" = "$AVATAR_ENV_ROOT/bin/uv")
        printf '%s\n' AVATAR_PORT=18082 AVATAR_KAFKA_MANAGED=1 AVATAR_REDIS_SOCKET=redis/redis.sock >.env
        bash -ec 'source deploy/env.sh; test "$AVATAR_PORT" = 18082 && test -z "${AVATAR_HOST+x}" &&
            test "$AVATAR_KAFKA_MANAGED" = 0 && test -z "$AVATAR_REDIS_SOCKET"'
        AVATAR_PORT=18083 bash -ec 'source deploy/env.sh; test "$AVATAR_PORT" = 18083'
        rm .env
        bash -ec 'source deploy/env.sh; test -z "${AVATAR_PORT+x}"'
    '''
    result = subprocess.run(['bash', '-ec', script], cwd=ws.root, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('initial', ['failed', 'deactivating', 'active'])
def test_transient_unit_recovery_respects_live_services(service_workspace, initial):
    ws = service_workspace
    manager = ws.root / 'bin/systemctl'
    manager.write_text("""#!/bin/bash
case "$2" in
  show) echo "$UNIT_STATE" ;;
  stop|reset-failed) echo "$2" >>calls ;;
  *) exit 2 ;;
esac
""")
    result = subprocess.run(['bash', '-ec', 'source deploy/env.sh; avatar_prepare_unit test.service'],
                            cwd=ws.root, env={**ws.env, 'UNIT_STATE': initial}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    log = ws.root / 'calls'
    if initial == 'active':
        assert result.stdout.strip() == 'active' and not log.exists()
    else:
        assert result.stdout.strip() == 'inactive' and log.read_text().splitlines() == ['stop', 'reset-failed']


def test_systemd_start_reports_failed_unit(service_workspace):
    ws = service_workspace
    unit = ws.root / 'config/systemd/user/personal-avatar.service'
    unit.parent.mkdir(parents=True)
    unit.write_text(f'WorkingDirectory={ws.root}\n')
    (ws.root / 'bin/systemctl').write_text('#!/bin/bash\nif [[ "$*" == *ActiveState* ]]; then echo failed; fi\n')
    result = ws.call('start')
    assert result.returncode != 0 and 'journalctl' in result.stderr


def test_local_start_reports_a_crashed_process(service_workspace):
    ws = service_workspace
    (ws.root / 'uvicorn.py').write_text('raise SystemExit(3)\n')
    result = ws.call('start')
    assert result.returncode != 0 and 'server.log' in result.stderr
    assert not (ws.root / 'data/avatar.pid').exists()


def test_service_help_and_invalid_command_have_no_side_effects(service_workspace):
    workspace = service_workspace
    marker = workspace.root / 'data/env-loaded'
    (workspace.root / '.env').write_text(f'touch "{marker}"\n')
    result = workspace.call('--help')
    assert result.returncode == 0, result.stderr
    assert all(command in result.stdout for command in ['start', 'stop', 'install'])
    assert workspace.call('invalid').returncode != 0, 'Unknown commands must fail'
    assert workspace.call('start', 'unexpected').returncode != 0, 'Unexpected arguments must fail'
    assert not marker.exists(), 'Help and invalid arguments must not source private configuration'
    assert not workspace.calls(), 'Help must not install dependencies or operate services'


def test_current_application_process_is_reused_and_stopped(service_workspace):
    workspace = service_workspace
    process = subprocess.Popen([str(workspace.root / '.venv/bin/python'), '-m', 'uvicorn',
                                'avatar.api.app:create_app'], cwd=workspace.root)
    pid_file = workspace.root / 'data/avatar.pid'
    pid_file.write_text(str(process.pid) + '\n')
    stale = workspace.root / 'data/sandbox/ready'
    stale.parent.mkdir()
    stale.touch()
    workspace.env['AVATAR_DATA_DIR'] = str(workspace.root / 'data')
    workspace.env.pop('AVATAR_SANDBOX_ENABLED', None)
    try:
        prepared = subprocess.run(['./run.sh', '--prepare'], cwd=workspace.root,
                                  env=workspace.env, capture_output=True, text=True, timeout=5)
        assert prepared.returncode == 0, prepared.stderr
        result = workspace.call('start')
        assert result.returncode == 0, result.stderr
        assert int(pid_file.read_text()) == process.pid, 'Starting twice must reuse the owned process'
        assert process.poll() is None, 'Start must leave the existing process alive'
        result = workspace.call('stop')
        assert result.returncode == 0, result.stderr
        assert process.wait(timeout=3) == -15, 'Stop must terminate the current app entry point'
        assert not pid_file.exists(), 'Successful stop must remove the stale PID file'
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=3)


@pytest.mark.parametrize('process_kind', ['unrelated', 'argument-bait', 'other-project'])
def test_stop_refuses_an_unrelated_or_other_project_process(service_workspace, tmp_path, process_kind):
    workspace = service_workspace
    other_project = process_kind == 'other-project'
    command = [str(workspace.root / '.venv/bin/python')]
    command += ['-m', 'uvicorn', 'avatar.api.app:create_app'] if other_project else ['-c', 'import signal;signal.pause()']
    if process_kind == 'argument-bait':
        command.append(' -m uvicorn avatar.api.app:create_app ')
    if other_project:
        (tmp_path / 'uvicorn.py').write_text('import signal\nsignal.pause()\n')
    process = subprocess.Popen(command, cwd=tmp_path if other_project else workspace.root)
    (workspace.root / 'data/avatar.pid').write_text(str(process.pid) + '\n')
    try:
        assert workspace.call('stop').returncode != 0, 'A PID alone does not prove process ownership'
        assert process.poll() is None, 'Unrelated processes must remain alive'
    finally:
        process.terminate()
        process.wait(timeout=3)


def test_stop_succeeds_if_another_stop_removed_pid_while_waiting_for_lock(service_workspace):
    workspace = service_workspace
    pid_file = workspace.root / 'data/avatar.pid'
    pid_file.write_text('99999999\n')
    ready = workspace.root / 'data/lock-waiting'
    flock = workspace.root / 'bin/flock'
    flock.write_text('#!/usr/bin/env bash\n: > "$AVATAR_TEST_LOCK_READY"\nexec /usr/bin/flock "$@"\n')
    flock.chmod(0o755)
    with (workspace.root / 'data/process.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        process = subprocess.Popen(['bash', str(workspace.root / 'service.sh'), 'stop'],
                                   cwd=workspace.root,
                                   env={**workspace.env, 'AVATAR_TEST_LOCK_READY': str(ready)},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), 'The second stop must reach the locked critical section'
            pid_file.unlink()
            fcntl.flock(lock, fcntl.LOCK_UN)
            stdout, stderr = process.communicate(timeout=3)
            assert process.returncode == 0, stdout + stderr
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=3)


@pytest.mark.parametrize('pid', ['', 'not-a-pid', '-1', '0'])
def test_stop_rejects_invalid_pid_files(service_workspace, pid):
    workspace = service_workspace
    (workspace.root / 'data/avatar.pid').write_text(pid + '\n')
    assert workspace.call('stop').returncode != 0, 'Invalid PIDs must never reach kill'
    assert not workspace.calls(), 'PID validation must stay local'


def test_service_install_preserves_path_and_starts_systemd_once(service_workspace):
    workspace = service_workspace
    workspace.env['AVATAR_TEST_USER_MANAGER'] = '1'
    old = subprocess.Popen([str(workspace.root / '.venv/bin/python'), '-m', 'uvicorn',
                            'avatar.api.app:create_app'], cwd=workspace.root)
    pid_file = workspace.root / 'data/avatar.pid'
    pid_file.write_text(str(old.pid))
    try:
        result = workspace.call('install')
        assert old.poll() is not None, 'Systemd install must drain the existing owned process'
        assert not pid_file.exists()
    finally:
        if old.poll() is None:
            old.terminate()
        old.wait(timeout=3)
    assert result.returncode == 0, result.stderr
    unit = workspace.root / 'config/systemd/user/personal-avatar.service'
    text = unit.read_text()
    assert 'ExecStopPost=' not in text
    assert f'WorkingDirectory={workspace.root}\n' in text, 'Template substitution must preserve & and |'
    assert f'ExecStartPre="{workspace.root}/run.sh" --prepare\n' in text
    assert f'ExecStart="{workspace.root}/run.sh" --serve\n' in text
    assert 'NoNewPrivileges=true' in text
    assert workspace.calls().count(['--user', 'start', 'personal-avatar.service']) == 1
    assert (workspace.root / 'data/uvicorn.ready').exists()
    manager_pid = (workspace.root / 'data/manager.pid').read_text()
    result = workspace.call('install')
    assert result.returncode == 0 and './service.sh restart' in result.stdout
    assert (workspace.root / 'data/manager.pid').read_text() == manager_pid
    assert workspace.call('stop').returncode == 0
    assert ['--user', 'stop', 'personal-avatar.service'] in workspace.calls()


def test_application_stop_leaves_postgres_running(service_workspace):
    workspace = service_workspace
    pg_home = workspace.root / 'pg-home'
    binaries = pg_home / 'usr/lib/postgresql/16/bin'
    binaries.mkdir(parents=True)
    executable = binaries / 'pg_ctl'
    executable.write_text(f'#!{sys.executable}\n' +
        'import json,os,sys\nfrom pathlib import Path\n' +
        'args=sys.argv[1:]\n' +
        'with open(os.environ["AVATAR_TEST_COMMANDS"],"a") as out:\n' +
        ' out.write(json.dumps(["pg_ctl",*args])+"\\n")\n' +
        'state=Path(os.environ["AVATAR_TEST_PG_STATE"])\n' +
        'if "status" in args:\n' +
        ' sys.exit(0 if state.exists() else 3)\n' +
        'if "start" in args:\n' +
        ' state.write_text("up")\n' +
        'if "stop" in args:\n' +
        ' state.unlink(missing_ok=True)\n')
    executable.chmod(0o755)
    (workspace.root / 'data/pgsql').mkdir()
    workspace.env['AVATAR_PG_HOME'] = str(pg_home)
    workspace.env['AVATAR_TEST_PG_STATE'] = str(workspace.root / 'data/pg-state')
    data = workspace.root / 'data'
    # The same preparation command runs in the foreground script and at systemd boot.
    direct = subprocess.run(['./run.sh', '--prepare'], cwd=workspace.root,
                            env=workspace.env, capture_output=True, text=True, timeout=5)
    assert direct.returncode == 0, direct.stderr
    assert (data / 'pg-state').exists()
    result = workspace.call('start')
    assert result.returncode == 0, result.stderr
    assert (data / 'uvicorn.ready').exists()
    assert workspace.call('stop').returncode == 0
    pg_calls = [call for call in workspace.calls() if call[0] == 'pg_ctl']
    assert sum('start' in call for call in pg_calls) == 1
    assert all('stop' not in call for call in pg_calls)
    assert (data / 'pg-state').exists(), 'PostgreSQL stays available to other clients'


# Exercise Redis provisioning independently of the application

def test_configured_cache_requires_a_server(tmp_path):
    cache = tmp_path / 'redis'
    shutil.copytree(ROOT / 'redis', cache, ignore=shutil.ignore_patterns('*.sock', '*.lock', '*.pid', '*.log', 'bin', 'lib'))
    shutil.copytree(ROOT / 'deploy', tmp_path / 'deploy')
    commands = tmp_path / 'commands'
    commands.mkdir()
    for name in ('bash', 'dirname', 'readlink', 'flock'):
        (commands / name).symlink_to(shutil.which(name))
    (tmp_path / '.env').write_text('AVATAR_REDIS_SOCKET=\n')
    env = {'PATH': str(commands)}
    command = [str(cache / 'service.sh'), 'start']
    disabled = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert disabled.returncode == 0 and not disabled.stderr
    env['AVATAR_REDIS_SOCKET'] = 'redis/redis.sock'
    missing = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert missing.returncode != 0 and 'Redis' in missing.stderr
    assert not (cache / 'redis.sock').exists()

def test_standalone_kafka_reads_env_and_honors_override(service_workspace):
    workspace = service_workspace
    env = workspace.env.copy()
    env.pop('AVATAR_KAFKA_MANAGED')
    (workspace.root / '.env').write_text("AVATAR_KAFKA_MANAGED=1\nAVATAR_KAFKA_PORT=invalid\n")
    docker = workspace.root / 'bin/docker'
    docker.write_text('#!/bin/sh\nexit 1\n')
    docker.chmod(0o755)
    command = [str(workspace.root / 'kafka/service.sh'), 'start']
    loaded = subprocess.run(command, env=env, capture_output=True, text=True)
    assert loaded.returncode != 0 and 'Kafka' in loaded.stderr
    overridden = subprocess.run(command, env={**env, 'AVATAR_KAFKA_MANAGED': '0'},
                                capture_output=True, text=True)
    assert overridden.returncode == 0, overridden.stderr

    from scripts.prepare_sandbox import BASE_IMAGE
    assert (ROOT / 'sandbox/Dockerfile').read_text().startswith(f'ARG BASE_IMAGE={BASE_IMAGE}\n')
    mirror = 'm.daocloud.io/docker.io/library/python@' + BASE_IMAGE.split('@')[1]
    script = """source deploy/env.sh
docker() {
    if [[ $1 == image ]]; then
        [[ -f pulled && $(cat pulled) == "${@: -1}" ]] || return 1
        printf '%s\n' "$platform"
    else
        [[ $1 == pull && $2 == --platform ]] || exit 2
        echo "$4" >> attempts
        [[ "$4" != "$FAIL" ]] || return 1
        echo "$4" > pulled
    fi
}
avatar_docker_image "$1"
"""
    def resolve(fail):
        return subprocess.check_output(['bash', '-ec', script, 'test', BASE_IMAGE], cwd=workspace.root,
                                       env={**env, 'FAIL': fail}, text=True).strip()

    attempts = workspace.root / 'attempts'
    assert resolve('') == mirror
    assert resolve('') == mirror
    assert attempts.read_text().splitlines() == [mirror]
    (workspace.root / 'pulled').unlink()
    assert resolve(mirror) == BASE_IMAGE
    assert attempts.read_text().splitlines() == [mirror, mirror, BASE_IMAGE]


@pytest.mark.quick
def test_release_contains_locked_cache_client_and_only_public_files(tmp_path):
    import tomllib
    import hashlib
    from scripts.build_release import copy_release_dependencies

    (tmp_path / 'dependencies').mkdir()
    copy_release_dependencies(tmp_path)
    assert {f.name for f in (tmp_path / 'kafka').iterdir()} == {'broker.env', 'service.sh'}
    sandbox_files = {f.name for f in (tmp_path / 'sandbox').iterdir()}
    manifest = (ROOT / 'MANIFEST.in').read_text().splitlines()
    assert {f'sandbox/{name}' for name in sandbox_files} == {
        name for line in manifest if line.startswith('include ')
        for name in line.split()[1:] if name.startswith('sandbox/')}
    assert sandbox_files == {
        'Dockerfile', 'service.sh', 'runner.py', 'runner_limits.py', 'runner_metadata.py', 'server.py', 'disk.py', 'docker_api.py', 'requirements.txt'}
    for name in ('run.sh', 'service.sh', 'deploy/personal-avatar.service.in', 'deploy/env.sh',
                 'scripts/prepare_sandbox.py', 'scripts/install_runtime.py', 'scripts/manage_accounts.py',
                 'scripts/manage_entities.py', 'scripts/init_system_identity.py', 'scripts/wit_identity.py',
                 'scripts/migrate_domain_storage.py', 'deploy/town-integration.yaml.example'):
        assert (tmp_path / name).is_file(), f'Release 缺少 {name}'
    assert not (tmp_path / 'deploy/town-integration.env.example').exists()
    wheels = {f.name for f in (tmp_path / 'dependencies').iterdir()}
    assert wheels == {f.name for f in (ROOT / 'vendor/wheels').glob('*.whl')}
    for distribution in ("wit_acps_identity", "wit_acps_amp", "wit_acps_task_runtime"):
        assert f"{distribution}-1.2.0-py3-none-any.whl" in wheels
    for arch in ('x86_64', 'aarch64'):
        for package in ('wit-', 'aiokafka-', 'confluent_kafka-'):
            assert any(name.startswith(package) and name.endswith(f'_{arch}.whl') for name in wheels), (package, arch)
    assert {f.name for f in (tmp_path / 'redis').iterdir()} == {'redis.conf', 'service.sh'}
    assert os.access(tmp_path / 'redis' / 'service.sh', os.X_OK)
    package = next(p for p in tomllib.loads((ROOT / 'uv.lock').read_text())['package'] if p['name'] == 'redis')
    wheel, = (tmp_path / 'dependencies').glob('redis-*.whl')
    assert f'redis-{package["version"]}-' in wheel.name
    assert 'sha256:' + hashlib.sha256(wheel.read_bytes()).hexdigest() == package['wheels'][0]['hash']


def test_amp_configuration_uses_platform_kafka_or_override(monkeypatch):
    from avatar.core.config import Settings

    monkeypatch.setenv('DATABASE_URL', 'postgresql:///avatar_test')
    monkeypatch.setenv('AVATAR_KAFKA_BOOTSTRAP', 'dispatch.test:9092')
    monkeypatch.delenv('AVATAR_AMP_KAFKA_BROKERS', raising=False)
    monkeypatch.delenv('AVATAR_AMP_HEARTBEAT_KAFKA_BROKERS', raising=False)
    monkeypatch.delenv('AVATAR_AMP_SAMPLE_INTERVAL', raising=False)
    monkeypatch.delenv('AVATAR_AMP_HEARTBEAT_INTERVAL', raising=False)
    monkeypatch.setenv('AVATAR_AMP_HEARTBEAT_INTERVAL', '  ')
    monkeypatch.setenv('AVATAR_AMP_SAMPLE_INTERVAL', '')
    defaults = Settings.from_env()
    assert defaults.amp_heartbeat_interval == 30 and defaults.amp_kafka_brokers == ('dispatch.test:9092',)
    assert defaults.amp_heartbeat_kafka_brokers == ()
    monkeypatch.delenv('AVATAR_KAFKA_BOOTSTRAP')
    monkeypatch.setenv('AVATAR_AMP_KAFKA_BROKERS', '')
    assert Settings.from_env().amp_kafka_brokers == ('127.0.0.1:19092',)

    monkeypatch.setenv('AVATAR_KAFKA_BOOTSTRAP', '')
    assert Settings.from_env().amp_kafka_brokers == ()

    monkeypatch.setenv('AVATAR_AMP_KAFKA_BROKERS', ' logs.test:9092, , archive.test:9093 ')
    monkeypatch.setenv('AVATAR_AMP_HEARTBEAT_KAFKA_BROKERS', ' monitor.test:9092, backup.test:9093 ')
    monkeypatch.setenv('AVATAR_AMP_SAMPLE_INTERVAL', '15')
    configured = Settings.from_env()
    assert configured.amp_heartbeat_interval == 15
    monkeypatch.setenv('AVATAR_AMP_HEARTBEAT_INTERVAL', '0')
    assert Settings.from_env().amp_heartbeat_interval == 0
    monkeypatch.setenv('AVATAR_AMP_HEARTBEAT_INTERVAL', 'nan')
    with pytest.raises(ValueError):
        Settings.from_env()
    assert configured.amp_kafka_brokers == ('logs.test:9092', 'archive.test:9093')
    assert configured.amp_heartbeat_kafka_brokers == ('monitor.test:9092', 'backup.test:9093')


def test_aip_requires_explicit_dedicated_ports(monkeypatch):
    from avatar.protocols.identity.system import system_aip_endpoint
    from avatar.core.config import Settings

    monkeypatch.setenv('DATABASE_URL', 'postgresql:///avatar_test')
    monkeypatch.setenv('AVATAR_PROVIDER', 'acps-direct')
    monkeypatch.setenv('AVATAR_WEB_APP_BASE_DOMAIN', 'Identity.Example.Test')
    monkeypatch.setenv('AVATAR_ENTITY_AIP_PORT_END', '10442')
    monkeypatch.setenv('AVATAR_PORT', '18080')
    monkeypatch.setenv('AVATAR_SYSTEM_AIP_PUBLIC_URL', 'https://rpc.example.test:10000/aip/rpc')
    fixed = Settings.from_env()
    assert fixed.web_app_base_domain == 'identity.example.test'
    with monkeypatch.context() as env:
        env.setenv('AVATAR_SYSTEM_AIP_PORT', '12000')
        env.setenv('AVATAR_SYSTEM_AIP_PUBLIC_URL', 'https://rpc.example.test:12000/aip/rpc')
        env.setenv('AVATAR_ENTITY_AIP_PORT', '12001')
        env.setenv('AVATAR_ENTITY_AIP_PORT_END', '12010')
        sandbox = Settings(**Settings.sandbox_options())
        assert (sandbox.system_aip_port, sandbox.entity_aip_port, sandbox.entity_aip_port_end) == (12000, 12001, 12010)

    with pytest.raises(ValueError, match='端口'):
        system_aip_endpoint('https://rpc.example.test/aip/rpc')
    for name, value in (
        ('AVATAR_WEB_APP_BASE_DOMAIN', ''),
        ('AVATAR_SYSTEM_AIP_PORT', '10001'),
        ('AVATAR_SYSTEM_AIP_PORT', '18080'),
        ('AVATAR_ENTITY_AIP_PORT_END', '18080'),
        ('AVATAR_SYSTEM_AIP_PUBLIC_URL', 'https://rpc.example.test:10003/aip/rpc'),
    ):
        with monkeypatch.context() as env, pytest.raises(ValueError, match='AVATAR_'):
            env.setenv(name, value)
            if name == 'AVATAR_SYSTEM_AIP_PORT':
                env.setenv('AVATAR_SYSTEM_AIP_PUBLIC_URL', f'https://rpc.example.test:{value}/aip/rpc')
            Settings.from_env()


def test_cli_port_sets_default_public_origin(monkeypatch, tmp_path):
    import uvicorn
    from avatar import cli
    from avatar.core.config import public_url

    monkeypatch.setenv('AVATAR_PORT', '18080')
    monkeypatch.delenv('AVATAR_PUBLIC_URL', raising=False)
    config = tmp_path / 'custom.yaml'
    config.write_text('app: {iconify_host: icons.example.test}\n')
    monkeypatch.setenv('AVATAR_CONFIG_FILE', '')
    monkeypatch.setattr(sys, 'argv', ['avatar-platform', '--port', '19000', '--config', str(config)])
    listen = {}
    monkeypatch.setattr(uvicorn, 'run', lambda app, **options: listen.update(options))
    cli.main()
    assert listen['port'] == 19000
    assert public_url() == 'http://127.0.0.1:19000'
    assert os.environ['AVATAR_CONFIG_FILE'] == str(config)


def test_amp_kafka_shared_connection_and_strict_ack(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from aiokafka.errors import KafkaConnectionError
    from avatar.protocols.transport import amp_kafka

    producer = Mock(start=AsyncMock(), stop=AsyncMock(), send_and_wait=AsyncMock())
    offline = Mock(start=AsyncMock(side_effect=KafkaConnectionError()), stop=AsyncMock())
    factory = Mock(side_effect=[offline, producer])
    clock = Mock(return_value=1.)
    monkeypatch.setattr(amp_kafka, 'monotonic', clock)
    monkeypatch.setattr(amp_kafka, 'AIOKafkaProducer', factory)
    kafka = amp_kafka.AmpKafka(('broker.test:9092',))
    local = Mock(open=AsyncMock(), append=AsyncMock(), close=AsyncMock())
    store = amp_kafka.PublishedAmpStore(local, kafka)
    record = Mock(aic='system', to_document=lambda: {'signed': True})
    record.log_type.value = 'audit'

    async def check():
        with pytest.raises(KafkaConnectionError):
            await kafka.publish('amp.heartbeat', 'system', b'{}')
        offline.stop.assert_awaited_once()
        with pytest.raises(ConnectionError):
            await kafka.publish('amp.heartbeat', 'system', b'{}')
        clock.return_value += 2
        await asyncio.gather(*(kafka.publish('amp.heartbeat', str(i), b'{}') for i in range(8)))
        producer.send_and_wait.side_effect = KafkaConnectionError()
        with pytest.raises(KafkaConnectionError):
            await store.append(record)
        local.append.assert_awaited_once_with(record)
        producer.send_and_wait.assert_awaited_with('amp.audit', b'{"signed":true}', key=b'system')
        assert not kafka.connected
        producer.send_and_wait.side_effect = None
        await store.append(record)
        assert kafka.connected
        await store.close()
        producer.stop.assert_not_awaited()
        await kafka.close()
    asyncio.run(check())
    assert factory.call_count == 2
    factory.assert_called_with(bootstrap_servers=['broker.test:9092'], enable_idempotence=True, request_timeout_ms=10000)
    producer.stop.assert_awaited_once()


def test_amp_close_and_fatal_error_drain_inflight_audit(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from avatar.protocols.transport import amp_kafka

    async def check(fatal):
        starting, ready, sending, ack = (asyncio.Event() for _ in range(4))

        async def start():
            starting.set()
            await ready.wait()

        async def send(topic, payload, *, key):
            if topic == 'amp.heartbeat':
                raise RuntimeError('failed heartbeat')
            sending.set()
            await ack.wait()

        producer = Mock(start=start, send_and_wait=send, stop=AsyncMock(side_effect=OSError('stop failed')))
        factory = Mock(return_value=producer)
        monkeypatch.setattr(amp_kafka, 'AIOKafkaProducer', factory)
        kafka = amp_kafka.AmpKafka(('broker.test',))
        audit = asyncio.create_task(kafka.publish('amp.audit', 'owner', b'audit'))
        await starting.wait()
        if fatal:
            ready.set()
            await sending.wait()
            with pytest.raises(RuntimeError, match='failed heartbeat'):
                await kafka.publish('amp.heartbeat', 'owner', b'alive')
        close = asyncio.create_task(kafka.close())
        await asyncio.sleep(0)
        assert not close.done()
        ready.set()
        await sending.wait()
        producer.stop.assert_not_awaited()
        ack.set()
        await asyncio.gather(audit, close)
        await kafka.close()
        producer.stop.assert_awaited_once()
        with pytest.raises(RuntimeError, match='closed'):
            await kafka.publish('amp.audit', 'owner', b'after close')
        factory.assert_called_once()
    for fatal in (False, True):
        asyncio.run(check(fatal))


# frontend serving

@pytest.mark.parametrize('failure',['cancel','cancel_stop_error','listener_lookup'])
def test_system_aip_partial_start_releases_agent(tmp_path,monkeypatch,failure):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from avatar.core.config import Settings
    from avatar.runtime import system_aip as module
    from avatar.runtime.system_registration import SystemRegistrationRuntime

    url='https://system.test:10000/aip/rpc'
    settings=Settings(data_dir=tmp_path,system_aip_enabled=True,system_aip_public_url=url,system_aip_aic='system')
    acs=tmp_path/'candidate.json'
    acs.write_text(json.dumps({'entityUserId':module.SYSTEM_ENTITY_ID,'endPoints':[module.system_aip_endpoint(url)]}))
    config=SimpleNamespace(mode='integrated',paths=SimpleNamespace(acs_path=acs))
    monkeypatch.setattr(module,'system_registration_config',lambda _:config)
    monkeypatch.setattr(module,'LocalEntityDirectory',Mock())
    from wit.acps.identity import IdentityMaterial, LocalEntity, current_local_entity
    entity = LocalEntity('system', IdentityMaterial('system', 'leaf', 'key', 'trust', 'fingerprint'))
    select = AsyncMock(side_effect=[BlockingIOError('ATR 正在写入'), entity, entity])
    monkeypatch.setattr(module, 'CachedEntityDirectory', Mock(return_value=SimpleNamespace(select=select)))
    monkeypatch.setattr(module,'PassiveTlsListener',Mock())
    monkeypatch.setattr(module,'SystemPartnerHandler',Mock())

    async def check():
        started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stop_error=RuntimeError('stop failed')
        async def start():
            started.set()
            if failure!='listener_lookup':
                await asyncio.Event().wait()
        async def stop():
            stopping.set()
            assert current_local_entity() is entity
            await release.wait()
            if failure=='cancel_stop_error':
                raise stop_error
        agent=SimpleNamespace(install=Mock(),start=start,stop=AsyncMock(side_effect=stop),
                              context=SimpleNamespace(get=Mock(side_effect=RuntimeError('missing listener'))))
        monkeypatch.setattr(module,'WitAgent',Mock(return_value=agent))
        runtime=module.SystemAipRuntime(settings,None)
        registration=SystemRegistrationRuntime(settings,runtime)
        registration.aic='system'
        task=asyncio.create_task(runtime.start() if failure=='listener_lookup' else registration.activate(None))
        registration.task=task
        await asyncio.wait_for(started.wait(), timeout=2)
        assert select.await_count == 2
        signal=asyncio.create_task(stopping.wait())
        closing=None
        try:
            if failure=='cancel':
                closing=asyncio.create_task(registration.stop())
            elif failure=='cancel_stop_error':
                task.cancel()
            await asyncio.wait({task,signal},return_when=asyncio.FIRST_COMPLETED)
            assert stopping.is_set() and not task.done()
            assert runtime.agent is None and runtime.listener is None
            if failure=='cancel':
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            release.set()
            if failure=='listener_lookup':
                await task
                assert runtime.reason=='identity_or_configuration_not_ready'
            else:
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await task
                if failure=='cancel_stop_error':
                    assert cancelled.value.__cause__ is stop_error
                if closing:
                    await closing
                    assert registration.task is None
            agent.stop.assert_awaited_once()
        finally:
            release.set()
            signal.cancel()
            await asyncio.gather(task,signal,return_exceptions=True)
            if closing:
                await closing
    asyncio.run(check())


def test_database_is_closed_when_runtime_start_fails(context, monkeypatch):
    app, _, _ = context
    closed = []
    async def failed_start():
        raise RuntimeError('startup failed')
    monkeypatch.setattr(app.state.runtime, 'start', failed_start)
    monkeypatch.setattr(app.state.database, 'close', lambda: closed.append(True))
    with pytest.raises(RuntimeError, match='startup failed'):
        with TestClient(app):
            pass
    assert closed == [True]


def test_spa_refresh_keeps_api_static_and_unknown_paths_distinct(tmp_path):
    from avatar.api.frontend import mount_frontend
    dist = tmp_path / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('<div id="app">Vue</div>')
    (dist / 'assets' / 'app-123.js').write_text('export const app = 1')
    (dist / 'static').mkdir()
    (dist / 'static' / 'system-avatar.svg').write_text('<svg/>')
    from avatar.api.middleware import SecurityMiddleware
    app = FastAPI()
    app.add_middleware(SecurityMiddleware, public_url='https://app.example')

    @app.get('/api/me')
    def me():
        return {'user': 'current'}

    mount_frontend(app, dist)
    client = TestClient(app)
    for path in ('/', '/chat', '/admin'):
        assert "worker-src 'self' blob:" in client.get(path).headers['content-security-policy']
    assert "worker-src 'none'" in client.get('/static/preview/html.html').headers['content-security-policy']
    assert client.get('/static/preview/mermaid.html').headers['x-frame-options'] == 'SAMEORIGIN'
    removed = client.get('/static/preview/animation.html')
    assert removed.status_code == 404 and removed.headers['x-frame-options'] == 'DENY'
    assert 'Vue' in client.get('/chat').text
    assert 'Vue' in client.get('/admin/reviews').text
    assert 'Vue' in client.get('/admin/custom-section').text
    assert client.get('/api/me').json() == {'user': 'current'}
    for path in ('/api/missing', '/assets/missing.js', '/static/core/app.js', '/static/index.html',
                 '/admin/missing.css', '/admin/nested/section', '/missing.css', '/overview', '/unknown'):
        assert client.get(path).status_code == 404, path
    assert client.get('/static/system-avatar.svg').headers['content-type'] == 'image/svg+xml'
    assert client.get('/assets/app-123.js').headers['content-type'].startswith('text/javascript')
    assert 'immutable' in client.get('/assets/app-123.js').headers['cache-control']
    assert client.get('/chat').headers['cache-control'] == 'no-cache'


def test_source_checkout_without_build_keeps_api_available(tmp_path):
    from avatar.api.frontend import mount_frontend
    app = FastAPI()

    @app.get('/api/health')
    def health():
        return {'ok': True}

    mount_frontend(app, tmp_path / 'dist')
    client = TestClient(app)
    assert client.get('/api/health').json() == {'ok': True}
    response = client.get('/')
    assert response.status_code == 503
    assert 'npm run build' in response.json()['detail']
    assert client.get('/static/core/app.js').status_code == 404


# 模块边界和隔离解析入口

def internal_dependencies(path):
    package = path.relative_to(ROOT).parts[:-1]
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names if alias.name.startswith('avatar.'))
        elif isinstance(node, ast.ImportFrom):
            parts = package[:len(package) - node.level + 1] if node.level else ()
            module = '.'.join(filter(None, (*parts, node.module)))
            if module.startswith('avatar.'):
                yield module
            if module == 'avatar' or module.startswith('avatar.'):
                for alias in node.names:
                    target = ROOT.joinpath(*module.split('.'), alias.name)
                    if target.with_suffix('.py').is_file() or target.is_dir():
                        yield module + '.' + alias.name


def test_postgres_unit_of_work_checks_scope_and_prepares_named_queries(pg_database):
    from avatar.contracts.db import AccountScope, PublicReadScope, ServiceScope, StatementSpec
    from avatar.core.database_access import account_database_access

    prepared = StatementSpec('plus_one', 'SELECT %s::integer + 1 AS answer')
    check = StatementSpec('prepared_count', """SELECT count(*) AS count FROM pg_prepared_statements
        WHERE statement='SELECT $1::integer + 1 AS answer'""", prepare=False)
    with pg_database.read(ServiceScope('Verify prepared queries'), repeatable_read=True) as db:
        assert db.query_one(prepared, (41,)) == {'answer': 42}
        assert db.query_one(check) == {'count': 1}
    with pytest.raises(ValueError), pg_database.write(PublicReadScope()):
        pytest.fail('Public scope started a write transaction')
    with account_database_access('authenticated-account'):
        with pytest.raises(PermissionError), pg_database.write(AccountScope('different-account')):
            pytest.fail('Untrusted account scope started a write transaction')


def test_application_packages_follow_one_way_dependencies():
    import re
    from graphlib import CycleError, TopologicalSorter

    edges = set()
    violations = []
    root = ROOT / 'avatar'
    forbidden = re.compile(
        r"\b(?:avatar_user_data|avatar_system_records|avatar_user_record_keys|record_kind|"
        r"force_generic_plan|xmin|row_version)\b|"
        r"\b(?:avatar_system_write_|account_record_|chat_messages_u_)|"
        r"\bsys\._getframe\b|\bINSERT\s+OR\s+(?:IGNORE|REPLACE)\b|"
        r"\b(?:json_each|json_extract|json_valid)\s*\(|\bdatetime\(\s*'now'",
        re.IGNORECASE,
    )
    relation_owners = {
        table: owner for owner, tables in {
            'accounts': """users account_sessions account_oidc_identities account_oidc_links account_platform_bindings
                account_platform_entry_tokens account_provision_jobs account_auth_rate_limits
                account_oidc_login_states account_login_devices account_identity_migration_previews""",
            'profiles': """profiles avatars profile_submissions account_reviews avatar_identity_jobs
                avatar_identity_changes avatar_entity_ports audit_events record_dismissals""",
            'models': 'account_model_settings platform_model_defaults model_artifact_cache model_calls',
            'skills': 'agent_skills agent_skill_collections',
            'files': """material_folders attachments attachment_collections chat_files
                chat_file_links chat_file_usages chat_message_materials conversation_diagrams""",
            'rag': """file_rag_documents file_rag_publications file_rag_nodes file_rag_vectors
                file_rag_epochs file_rag_gc rag_schedule_users""",
            'knowledge': """knowledge_folders knowledge_collections knowledge_assets knowledge_asset_updates
                soul_builds active_souls style_learning_settings style_learning_runs style_learning_memory
                soul_question_categories soul_questions everos_queue everos_vectors everos_vector_stage
                everos_archive_rows everos_archive_blobs""",
            'conversation': """chat_conversations chat_messages chat_generation_jobs chat_agent_pauses
                chat_session_skills agent_loop_runs agent_loop_chunks agent_peer_sessions agent_session_members
                agent_dialogues agent_dialogue_messages agent_dialogue_preferences agent_dialogue_controls
                agent_protocol_controls agent_peer_auto_accept agent_shared_workspaces agent_task_members
                agent_task_files agent_task_memories agent_intents agent_request_receipts agent_pending_inputs
                agent_notifications agent_activity_cursors""",
            'protocols': """avatar_aip_tasks avatar_aip_task_commands avatar_direct_receipts agent_wire_results
                agent_wire_receipts agent_wire_audits agent_wire_command_times agent_wire_delegated_results
                protocol_message_versions town_visitor_requests town_access_limits""",
            'runtime': """system_settings ops_metric_minutes system_management_tasks
                system_management_continuations system_management_receipts avatar_dispatch_events""",
        }.items() for table in tables.split()
    }
    query = re.compile(r'\b(?:SELECT|INSERT|UPDATE|DELETE|MERGE)\b', re.IGNORECASE)
    relation = re.compile(r'\b(?:FROM|JOIN|INTO|UPDATE)\s+(?:ONLY\s+)?(?:"?\w+"?\.)?"?(\w+)"?',
                          re.IGNORECASE)
    for path in sorted(root.rglob('*.py')):
        relative = path.relative_to(root)
        package = relative.parts[0].removesuffix('.py')
        sql_allowed = (package == 'core' or 'stores' in relative.parts[:-1]
                       or re.fullmatch(r'(?:\w+_)?repository\.py', path.name))
        for dependency in internal_dependencies(path):
            target = dependency.split('.')[1]
            if package == 'api' and dependency == 'avatar.core.database_access':
                violations.append(f'{relative} -> {dependency}')
            if target == package:
                continue
            edges.add((package, target))
            if (package == 'contracts' or package == 'core' and target != 'contracts'
                    or package == 'models' and target not in ('core', 'contracts')
                    or package == 'files' and target in ('conversation', 'rag', 'knowledge')
                    or package == 'rag' and target == 'conversation'
                    or package == 'profiles' and target == 'protocols'
                    or package == 'protocols' and target == 'conversation'):
                violations.append(f'{relative} -> {dependency}')
        for node in ast.walk(ast.parse(path.read_text())):
            found = None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                receiver = node.func.value
                # These ports run commands or work items without submitting SQL.
                command_execution = (
                    name == 'execute' and isinstance(receiver, ast.Attribute)
                    and (package, receiver.attr) in {
                        ('sandbox', 'sandbox'),
                        ('runtime', 'tasks'),
                        ('runtime', 'direct'),
                        ('rag', 'work'),
                    }
                )
                if name in ('execute', 'executemany', 'query_one', 'query_all') and not (sql_allowed or command_execution):
                    found = f'.{name}() outside persistence layer'
                if package == 'api' and name in ('connect', 'service_database_access'):
                    found = f'.{name}() at API boundary'
                if name == '_getframe' and isinstance(node.func.value, ast.Name) and node.func.value.id == 'sys':
                    found = 'sys._getframe'
            elif isinstance(node, ast.ImportFrom) and package == 'api':
                if any(alias.name in ('database_access', 'service_database_access') for alias in node.names):
                    found = 'database access import at API boundary'
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = forbidden.search(node.value)
                if match:
                    found = match.group()
                if query.search(node.value) and path.name != 'schema.py':
                    for match in relation.finditer(node.value):
                        table = match.group(1).lower()
                        owner = relation_owners.get(table)
                        if owner and owner != package:
                            violations.append(f'{relative}:{node.lineno}: {table} belongs to {owner}')
            if found:
                violations.append(f'{relative}:{node.lineno}: {found}')
    cycles = sorted((left, right) for left, right in edges if left < right and (right, left) in edges)
    sorter = TopologicalSorter()
    for source, target in sorted(edges):
        sorter.add(source, target)
    try:
        tuple(sorter.static_order())
    except CycleError as exc:
        violations.append('Package cycle: ' + ' -> '.join(exc.args[1]))
    assert not violations, '\n'.join(violations)
    assert not cycles, cycles


def test_all_internal_imports_and_subprocess_modules_resolve():
    missing = []
    for path in (ROOT / 'avatar').rglob('*.py'):
        dependencies = set(internal_dependencies(path))
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.List, ast.Tuple)):
                for previous, target in zip(node.elts, node.elts[1:]):
                    if isinstance(previous, ast.Constant) and previous.value == '-m':
                        if isinstance(target, ast.Constant) and isinstance(target.value, str) and target.value.startswith('avatar.'):
                            dependencies.add(target.value)
        for dependency in dependencies:
            if importlib.util.find_spec(dependency) is None:
                missing.append(f'{path.relative_to(ROOT)} -> {dependency}')
    assert not missing, '\n'.join(missing)


def test_original_reader_runs_as_an_isolated_module(tmp_path):
    original = tmp_path / 'sample.txt'
    original.write_text('授权原件正文\nsecond line')
    result = subprocess.run(
        [sys.executable, '-m', 'avatar.files.parsing.reader', str(original), '.txt'],
        input='{}', text=True, capture_output=True, check=True, cwd=ROOT, timeout=15,
    )
    parsed = json.loads(result.stdout)
    assert parsed['pages'][0]['text'] == original.read_text(), parsed
    assert parsed['complete'], parsed


def test_word_pdf_is_read_by_the_isolated_reader_and_upload_rejects_macros(tmp_path):
    from avatar.files.word_pdfs import prepare_word_pdf
    import zipfile

    original = tmp_path / 'sample.docx'
    original.write_bytes(word_document('Word 原件正文'))
    pdf, _ = prepare_word_pdf(original, '.docx')
    result = subprocess.run(
        [sys.executable, '-m', 'avatar.files.parsing.reader', str(pdf), '.pdf'],
        input='{}', text=True, capture_output=True, check=True, cwd=ROOT, timeout=30,
    )
    assert 'Word原件正文' in json.loads(result.stdout)['pages'][0]['text'].replace(' ', ''), result.stdout

    rejected = tmp_path / 'macro.docx'
    rejected.write_bytes(original.read_bytes())
    with zipfile.ZipFile(rejected, 'a') as archive:
        archive.writestr('word/vbaProject.bin', b'macro')
    with pytest.raises(ValueError, match='DOCX 不接受宏'):
        prepare_word_pdf(rejected, '.docx')


def test_generation_and_rag_share_the_execution_authorization_context():
    from avatar.core.execution import authorization, current_generation
    from avatar.conversation.jobs.pipeline import generation_scope

    scope = {'materials': ['authorized-file'], 'files': [], 'skills': {}}
    assert current_generation.get() is None
    with generation_scope({'authorization': json.dumps(scope)}):
        assert authorization() == scope
    assert authorization() is None


def test_asgi_guard_checks_chunked_body_before_dispatch_and_static_origin():
    import asyncio
    import httpx
    from avatar.api.middleware import SecurityMiddleware

    writes = []
    async def write(scope, receive, send):
        writes.append(scope['path'])
        await send({'type':'http.response.start','status':204,'headers':[]})
        await send({'type':'http.response.body','body':b''})

    async def chunks(size):
        yield b'x' * 65535
        yield b'x' * (size - 65535)

    async def check():
        app = SecurityMiddleware(write, public_url='https://APP.example:443/platform')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://host.example') as client:
            assert (await client.post('/api/write', content=chunks(65537))).status_code == 413
            assert (await client.post('/api/write', headers={'origin':'https://host.example'})).status_code == 403
            assert (await client.post('/api/write', content=chunks(65536), headers={'origin':'https://app.example'})).status_code == 204
        assert writes == ['/api/write']
    asyncio.run(check())


def test_pool_pressure_preserves_busy_leases():
    import asyncio
    import httpx
    from avatar.core.http_pool import HttpTransportPool

    async def check():
        pool = HttpTransportPool()
        pool.capacity = 1
        created = []
        async def connect(url):
            created.append(url.host)
            return (url.host,), httpx.MockTransport(lambda req: httpx.Response(200))
        first, other = httpx.URL('https://a.example'), httpx.URL('https://b.example')
        async with pool.lifespan():
            async with pool.session(first, connect, 1):
                async with pool.session(other, connect, 1):
                    pass
                async with pool.session(first, connect, 1) as (_, client):
                    assert (await client.get(first)).status_code == 200
            assert created == ['a.example', 'b.example']
    asyncio.run(check())


def test_rate_limit_client_uses_only_trusted_proxy_chain(monkeypatch):
    from starlette.requests import Request
    from avatar.api.middleware import client_address
    from avatar.core.config import Settings
    monkeypatch.setenv('AVATAR_TRUSTED_PROXIES','192.168.80.0/24')
    app = SimpleNamespace(state=SimpleNamespace(settings=Settings()))
    def request(peer, forwarded):
        return Request({'type':'http','app':app,'client':(peer,1) if peer else None,
                        'headers':[(b'x-forwarded-for',forwarded.encode())]})
    assert client_address(request(None, '8.8.8.8')) == 'unknown'
    assert client_address(request('192.168.81.1','8.8.8.8')) == '192.168.81.1'
    assert client_address(request('192.168.80.1','1.1.1.1, 8.8.8.8, 192.168.80.2')) == '8.8.8.8'
    assert client_address(request('192.168.80.1','8.8.8.8, invalid')) == '192.168.80.1'


def test_sandbox_input_refuses_nonpublic_dns_before_fetch(monkeypatch):
    import asyncio
    import socket
    from avatar.sandbox.https_inputs import fetch_inputs
    monkeypatch.setenv('AVATAR_SANDBOX_HTTPS_RESOURCES','{"sample":"https://fixture.example/data"}')
    monkeypatch.setattr(socket,'getaddrinfo',lambda *args,**kwargs: [
        (socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in ('8.8.8.8','127.0.0.1')])
    import httpx
    def reject_network(*args,**kwargs):
        pytest.fail('client opened before validating DNS')
    monkeypatch.setattr(httpx,'AsyncClient',reject_network)
    with pytest.raises(ValueError):
        asyncio.run(fetch_inputs(['sample']))


def test_list_query_bounds_are_checked_before_service_calls():
    from avatar.accounts.auth import current_user
    from avatar.api.collaboration_routes import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[current_user] = lambda: {'id':'owner'}
    client = TestClient(app, raise_server_exceptions=False)
    for query in ({'offset':'-1'}, {'offset':str(2**31)}, {'search':'a'*201}):
        assert client.get('/api/agent-sessions',params=query).status_code == 422


def test_background_capability_probes_drain_errors_and_cancellation(caplog):
    import asyncio
    from avatar.models.probes import CapabilityProbes

    async def run():
        probes = CapabilityProbes()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def long_probe():
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async def broken_probe():
            raise RuntimeError('probe failure')

        probes.start(broken_probe(), name='failing-probe')
        probes.start(long_probe(), name='pending-probe')
        await started.wait()
        await probes.close()
        assert stopped.is_set()

    asyncio.run(run())
    assert 'failing-probe' in caplog.text and 'probe failure' in caplog.text


def test_sandbox_resource_uses_pinned_tls_and_ignores_proxies(monkeypatch):
    import asyncio
    import socket
    import httpx
    from avatar.sandbox import https_inputs
    monkeypatch.setenv('AVATAR_SANDBOX_HTTPS_RESOURCES','{"sample":"https://fixture.example/data"}')
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))])
    original = httpx.AsyncClient
    class RawFixture(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'resource'
    def local_client(*, transport, trust_env, follow_redirects):
        backend = transport._pool._network_backend
        assert backend.ips == ['8.8.8.8'] and backend.hostname == 'fixture.example'
        assert trust_env is False and follow_redirects is False
        def respond(request):
            assert request.url.host == 'fixture.example'
            return httpx.Response(200, stream=RawFixture())
        return original(transport=httpx.MockTransport(respond), trust_env=False)
    monkeypatch.setattr(httpx,'AsyncClient',local_client)
    assert asyncio.run(https_inputs.fetch_inputs(['sample'])) == {'https/sample':b'resource'}


def test_streaming_upload_stops_at_limit_before_store(monkeypatch):
    import asyncio
    import httpx
    from starlette.requests import Request
    from avatar.api import middleware
    monkeypatch.setattr(middleware, 'MAX_STORED_SIZE', 16)
    stored = []
    async def store(scope, receive, send):
        stored.append(await Request(scope, receive).body())
        await send({'type':'http.response.start','status':201,'headers':[]})
        await send({'type':'http.response.body','body':b''})
    async def pieces(last):
        yield b'a' * 15
        yield last
    async def check():
        app = middleware.SecurityMiddleware(store, public_url='https://app.example')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://app.example') as client:
            assert (await client.post('/api/me/attachments',content=pieces(b'bc'))).status_code == 413
            assert (await client.post('/api/me/attachments',content=pieces(b'b'))).status_code == 201
        assert stored == [b'a' * 15 + b'b']
    asyncio.run(check())


def test_api_docs_require_explicit_setting(monkeypatch):
    from avatar.api import app as entry
    from avatar.core.config import Settings
    from avatar.core.http_metrics import HttpMetrics
    def configure(state, *_):
        state.monitor = SimpleNamespace(http=HttpMetrics())
    monkeypatch.setattr(entry, 'configure', configure)
    for value, status in [('0', 404), ('1', 200)]:
        monkeypatch.setenv('AVATAR_ENABLE_API_DOCS', value)
        client = TestClient(entry.create_app(Settings()))
        assert client.get('/api/docs').status_code == status
        assert client.get('/api/openapi.json').status_code == status


def test_route_metrics_measure_completed_responses_and_first_sse_events(tmp_path, monkeypatch):
    from fastapi import APIRouter, HTTPException
    from starlette.background import BackgroundTask
    from starlette.responses import JSONResponse, StreamingResponse
    from starlette.staticfiles import StaticFiles
    from avatar.core import http_metrics
    from avatar.core.performance import record_duration

    clock = [100.]
    monkeypatch.setattr(http_metrics, 'perf_counter', lambda: clock[0])
    metrics = http_metrics.HttpMetrics()
    app = FastAPI()
    router = APIRouter()

    @router.get('/items/{item}')
    async def item_response(item: str):
        if item == 'forbidden':
            raise HTTPException(403)
        record_duration('auth', .012)
        record_duration('db_sql', .008)
        record_duration('db_sql', .009)
        clock[0] += .04

        def after_response():
            record_duration('db_sql', .5)
            clock[0] += 5

        return JSONResponse({'ok': True}, background=BackgroundTask(after_response))

    @router.get('/events')
    async def event_response():
        async def chunks():
            clock[0] += .02
            yield b': comment\r'
            yield b'\n\r\n'
            clock[0] += .01
            yield b'event: ready\r\nda'
            clock[0] += .011
            yield b'ta: {}\r\n\r\n'
            clock[0] += 25
        return StreamingResponse(chunks(), media_type='text/event-stream')

    @router.get('/broken')
    async def broken_response():
        async def chunks():
            yield b': comment\n\n'
            raise RuntimeError('fixture disconnect')
        return StreamingResponse(chunks(), media_type='text/event-stream')

    app.include_router(router, prefix='/api')
    app.mount('/ops/assets', StaticFiles(directory=tmp_path))
    (tmp_path / 'fixture.txt').write_text('ok')
    app.add_middleware(http_metrics.ObserveHTTP, metrics=metrics)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get('/api/items/tenant-fragment').status_code == 200
    assert client.get('/api/items/forbidden').status_code == 403
    assert client.get('/api/events').status_code == 200
    assert client.get('/api/broken').status_code == 200
    assert client.get('/ops/assets/fixture.txt').status_code == 200
    recent = metrics.recent()
    assert set(recent['routes'][0]) == {'route', 'count', 'p95_ms'}
    rows = {row['route']: row for row in recent['route_metrics']}
    item = rows['GET /api/items/{item}']
    assert item['status_codes'] == {'200': 1, '403': 1}
    assert item['sample_count'] == 1 and item['max_ms'] == 40
    assert item['stages']['auth']['max_ms'] == 12
    assert item['stages']['db_sql']['max_ms'] == 17
    stream = rows['GET /api/events']
    assert stream['sample_count'] == 0
    assert stream['first_event']['max_ms'] == 41
    assert stream['stream_duration']['max_ms'] == 25041
    assert rows['GET /api/broken']['first_event'] is None
    assert rows['GET /api/broken']['interrupted'] == 1
    assert 'GET /ops/assets/{path:path}' in rows
    assert not any('tenant-fragment' in key or 'fixture.txt' in key for key in rows)


def test_private_model_discovery_pins_socket_and_redacts_http_log(monkeypatch, caplog):
    import asyncio
    import logging
    import httpx
    from avatar.models.client import ModelClient
    from avatar.models.discovery import discover

    ip = '192.168.82.19'
    monkeypatch.setenv('AVATAR_MODEL_HTTP_ALLOWLIST', ip + ':8001')
    url = httpx.URL('http://' + ip + ':8001/v1')
    async def check():
        addresses, transport = await ModelClient()._connection(url)
        try:
            assert addresses == (ip,) and transport._pool._network_backend.ips == [ip]
        finally:
            await transport.aclose()
        def respond(request):
            assert request.headers['host'] == ip + ':8001'
            return httpx.Response(200, json={'data':[]})
        client = ModelClient(transport=httpx.MockTransport(respond))
        await discover(client, {'provider':'custom','api_format':'openai','base_url':str(url)}, 'test')
    with caplog.at_level(logging.INFO, logger='httpx'):
        asyncio.run(check())
    assert 'HTTP Request' in caplog.text and ip not in caplog.text


def test_town_guest_cookie_uses_deployment_tls_setting(monkeypatch):
    from avatar.api import town_routes
    app = FastAPI()
    async def handle(*args):
        return {}
    app.state.personal_aip = SimpleNamespace(tasks=SimpleNamespace(handle=handle))
    app.state.settings = SimpleNamespace(public_visitor_enabled=True, secure_cookie=True)
    monkeypatch.setattr(town_routes, 'target_row', lambda *_: {'aic':'sample', 'user_id':'guest'})
    app.include_router(town_routes.router)
    client = TestClient(app, base_url='http://proxy.example')
    result = client.post('/api/town/avatars/sample/tasks', json={'command_id':'c', 'task_id':'t'})
    assert result.status_code == 200
    cookie = result.headers['set-cookie']
    assert 'avatar_visitor=' in cookie and 'Secure' in cookie and 'HttpOnly' in cookie


def test_conversation_upload_limits_declared_and_streamed_wire_bytes(monkeypatch):
    import asyncio
    import httpx
    from starlette.requests import Request
    from avatar.api.middleware import SecurityMiddleware
    from avatar.files.uploads import validation
    monkeypatch.setattr(validation, 'MAX_CHAT_UPLOAD', 32)
    wire_limit = 32 + 65536
    stored = []
    calls = []

    async def upload(scope, receive, send):
        calls.append(scope['path'])
        size = sum([len(chunk) async for chunk in Request(scope, receive).stream()])
        stored.append(size)
        await send({'type':'http.response.start','status':201,'headers':[]})
        await send({'type':'http.response.body','body':b''})
    async def pieces(extra, expected_calls):
        assert len(calls) == expected_calls  # The upload handler authorizes before reading the first chunk.
        yield b'x' * (wire_limit - 1)
        yield extra
    async def check():
        app = SecurityMiddleware(upload, public_url='http://unit.invalid')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://unit.invalid') as client:
            path = '/api/conversations/chat/files'
            assert (await client.post(path, content=b'x'*(wire_limit+1))).status_code == 413
            assert calls == []
            assert (await client.post(path, content=pieces(b'xx', 1))).status_code == 413
            assert (await client.post(path, content=pieces(b'x', 2))).status_code == 201
            assert stored == [wire_limit]
    asyncio.run(check())


def test_word_preview_repairs_legacy_and_reuses_verified_copies(context):

    app, user, admin = context
    owner = current_user_id(user)
    cid = user.post('/api/conversations', json={'channel':'assistant'}).json()['id']
    files = '/api/conversations/' + cid + '/files'
    profile = upload_profile(user, 'legacy.docx', word_document('legacy body')).json()
    folder = app.state.service.attachments.directory.folder(owner)
    original = folder / (profile['id'] + '.blob')
    pdf = next(folder.glob(profile['id'] + '.word-*.pdf'))
    pdf.unlink()
    url = profile['download_url'] + '?preview_pdf=true'
    assert admin.get(url).status_code == 404
    assert user.get(url).status_code == 200 and pdf.is_file()
    reference = user.post(files + '/reference', json={'source':'profile','id':profile['id']})
    assert reference.status_code == 201, reference.text
    chat_path = app.state.chat.chat_files.directory.path(owner, cid, reference.json()['file_id'] + '.blob')
    assert pdf.samefile(next(chat_path.parent.glob(chat_path.stem + '.word-*.pdf')))
    soul = user.post('/api/me/knowledge/assets/import', json={'attachment_id':profile['id']})
    assert soul.status_code == 201, soul.text
    assert pdf.samefile(next((folder.parent/'knowledge').glob(soul.json()['id'] + '.word-*.pdf')))
    second = user.post(files, files={'file':('other.docx',word_document('another original'))})
    file_id = second.json()['file_id']
    promoted = user.post(files + '/' + file_id + '/promote', json={})
    assert promoted.status_code == 200, promoted.text
    assert next(folder.glob(promoted.json()['attachment_id'] + '.word-*.pdf')).samefile(
        next(chat_path.parent.glob(file_id + '.word-*.pdf')))
    contents = original.read_bytes()
    assert b'legacy body' in contents
    original.write_bytes(contents.replace(b'legacy body',b'edited body'))
    refused = user.post(files + '/reference', json={'source':'profile','id':profile['id']})
    assert refused.status_code == 409 and '源文件校验失败' in refused.json()['detail']
    original.unlink()
    assert user.get(url).status_code == 404


def test_orphan_cleanup_respects_owner_age_and_file_type(context, tmp_path):
    import uuid

    app, user, _ = context
    uid = current_user_id(user)
    saved = upload_profile(user,'saved.txt',b'keep').json()
    library = app.state.service.attachments.directory.folder(uid)
    original = library / (saved['id'] + '.blob')
    other = library.parent.parent / 'other-owner' / 'attachments'
    other.mkdir(parents=True)
    staged = other / ('.removed-' + saved['id'] + '-interrupted')
    staged.write_bytes(b'wrong owner')
    deleted_id = str(uuid.uuid4())
    committed = [library / ('.removed-' + deleted_id + '-interrupted'),
                 library / (deleted_id + '.word-vector.pdf'),
                 library / ('.word-pdf-' + deleted_id + '-interrupted')]
    for path in committed:
        path.write_bytes(b'deleted')
    from avatar.files.library.attachments import AttachmentService
    AttachmentService(app.state.database)
    assert original.read_bytes() == b'keep'
    assert all(not path.exists() for path in committed)

    knowledge = library.parent/'knowledge'
    chat = library.parent/'chat_attachments'/'old-workspace'
    for folder in (knowledge,chat):
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    identifier = str(uuid.uuid4())
    expired = [folder/name for folder in (library,knowledge,chat) for name in
               (identifier + '.blob', identifier + '.word-vector.pdf', '.word-pdf-' + saved['id'] + '-staged')]
    recent = library / (str(uuid.uuid4()) + '.blob')
    recent_pdf = recent.with_suffix('.word-vector.pdf')
    unrelated = library / 'my.file.blob'
    live_pdf = original.with_suffix('.word-vector.pdf')
    for path in [recent, recent_pdf, unrelated, live_pdf, *expired]:
        path.write_bytes(b'fixture')
    past = time.time() - 8*86400
    for path in [original, live_pdf, recent_pdf, unrelated, *expired]:
        os.utime(path,(past,past))
    outside = tmp_path/'outside'
    outside.mkdir()
    untouched = outside / (str(uuid.uuid4()) + '.blob')
    untouched.write_bytes(b'outside')
    os.utime(untouched,(past,past))
    (other.parent/'knowledge').symlink_to(outside, target_is_directory=True)
    app.state.dialogues.resources.cleanup_orphans()
    assert all(not path.exists() for path in expired)
    assert all(path.is_file() for path in (original, live_pdf, recent, recent_pdf, unrelated, untouched))


def test_small_upload_chunks_are_batched_and_word_errors_keep_the_reason(tmp_path, monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from avatar.api import attachment_routes
    from avatar.files.uploads import buffer

    class Sink(list):
        def write(self, data):
            self.append(bytes(data))
    async def chunks():
        for _ in range(300):
            yield b'x' * 8192
    output = Sink()
    asyncio.run(attachment_routes.spool_upload(chunks(), output, 3*1024**2, 'quota'))
    assert b''.join(output) == b'x' * (300*8192) and len(output) <= 3
    with pytest.raises(HTTPException) as overflow:
        asyncio.run(attachment_routes.spool_upload(chunks(), Sink(), 10000, 'quota'))
    assert overflow.value.status_code == 413
    monkeypatch.setattr('avatar.files.parsing.document_images.office_runtime',
                        lambda: (_ for _ in ()).throw(ValueError('Word 转换需要 LibreOffice')))
    path = tmp_path/'upload.blob'
    with pytest.raises(HTTPException) as rejected:
        buffer.write_original(path, b'content', extension='.doc')
    assert rejected.value.detail == 'Word 转换需要 LibreOffice' and not path.exists()


def test_legacy_shared_word_keeps_download_when_conversion_will_retry(context, monkeypatch):
    import uuid

    app, user, _ = context
    owner = current_user_id(user)
    old, new = [user.post('/api/conversations', json={'channel':'assistant'}).json()['id'] for _ in range(2)]
    content = word_document('legacy source')
    old_id = user.post(f'/api/conversations/{old}/files', files={'file':('legacy.docx',content)}).json()['file_id']
    files = app.state.chat.chat_files
    folder = files.directory.workspace(owner,old)
    next(folder.glob(old_id + '.word-*.pdf')).unlink()
    new_id = str(uuid.uuid4())
    url = f'/api/conversations/{new}/files/{new_id}'
    def unavailable():
        raise ValueError('Word 转换需要 LibreOffice')
    with monkeypatch.context() as offline:
        offline.setattr('avatar.files.parsing.document_images.office_runtime', unavailable)
        with app.state.database.connect(write=True) as db:
            row = files.owned(db, owner, old, old_id)
            app.state.dialogues.resources.copy_in(db,row,owner,new,new_id,'reference',True,link=True)
        assert user.get(url).content == content
        assert user.get(url+'?preview_pdf=true').status_code == 422
    assert user.get(url+'?preview_pdf=true').status_code == 200


@pytest.mark.parametrize(('question', 'path'), [
    ('怎么知道我的分身审核过了没有？', '/history'),
    ('怎么绑定小镇账号？', '/account'),
    ('怎么选择平台的嵌入模型？', '/models'),
])
def test_system_management_web_guidance_without_model(question, path):
    from avatar.protocols.tasks.management import SystemManagementService

    service = SystemManagementService(None, 'https://platform.test')
    data = service.execute(service.parse([{'type': 'text', 'text': question}]))
    assert 'https://platform.test' + path in data['links'].values()
    assert len(data['text']) > 25
    assert data['text'] != data['webAppUrl']


def test_system_management_routing_distinguishes_public_lookup_from_personal_guidance():
    from avatar.protocols.tasks.management import DISCOVERY, PROFILE, SETTINGS, SystemManagementService

    service = SystemManagementService(None, 'https://platform.test')
    directory = service.parse([{'type': 'text', 'text': '查找大模型实验室的公开分身'}])
    assert (directory.skillId, directory.query) == (DISCOVERY, '大模型实验室')
    models = service.parse([{'type': 'text', 'text': '分身可以使用哪些模型？'}])
    assert models.skillId == SETTINGS
    review = service.parse([{'type': 'text', 'text': '查询我的分身申请进度和 AIC'}])
    assert review.skillId == PROFILE
    assert service.execute(review)['webAppUrl'] == 'https://platform.test/history'


@pytest.mark.parametrize(('skill', 'path'), [
    ('avatar.manager.profile', '/profile'),
    ('avatar.manager.account-link', '/account'),
    ('avatar.manager.settings', '/models'),
])
def test_system_management_explicit_guidance_bypasses_model_routing(skill, path):
    import asyncio
    from avatar.protocols.tasks import management

    async def generate(config, key, system, history, message):
        assert system.startswith(management.ANSWER_PROMPT)
        assert message == '请说明办理入口'
        return SimpleNamespace(text='请按下面的入口办理。')

    service = management.SystemManagementService(None, 'https://platform.test',
        SimpleNamespace(generate=generate), SimpleNamespace(decrypt=lambda value: value))
    prompt = service.prompt([{'type': 'data', 'data': {'skillId': skill, 'query': '请说明办理入口'}}])
    config = {'provider': 'custom', 'api_format': 'openai', 'model': 'test-model', 'encrypted_key': 'sealed', 'max_tokens': 1024}
    data = asyncio.run(service.answer(prompt, config, []))
    assert data['text'] == '请按下面的入口办理。'
    assert 'https://platform.test' + path in data['links'].values()


@pytest.mark.parametrize('model_text', [
    '点击 https://third-party.test/bind 登录。',
    '点击 [账户绑定](//third-party.test/bind) 登录。',
    '使用 /platform-entry#token=generated-test-token 登录。',
])
def test_system_management_binding_rejects_generated_credentials_and_links(model_text):
    import asyncio
    from avatar.protocols.tasks import management

    async def generate(*_):
        return SimpleNamespace(text=model_text)

    service = management.SystemManagementService(None, 'https://platform.test',
        SimpleNamespace(generate=generate), SimpleNamespace(decrypt=lambda value: value))
    prompt = management.ManagementInput(skillId=management.ACCOUNT, query='给我小镇账号的登录链接')
    config = {'provider': 'custom', 'api_format': 'openai', 'model': 'test-model', 'encrypted_key': 'sealed', 'max_tokens': 1024}
    data = asyncio.run(service.answer(prompt, config, []))
    assert data['text'] == management.GUIDANCE[management.ACCOUNT][0]
    assert data['webAppUrl'] == 'https://platform.test/account'


def test_system_management_model_turns_preserve_scope_and_public_data(pg_database, tmp_path, monkeypatch):
    import asyncio
    from wit.acps.aip.direct.protocol import validate_result
    from avatar.core.db import now
    from avatar.protocols.tasks import management
    from wit.acps.aip import AipContext
    from unittest.mock import AsyncMock
    from avatar.protocols.tasks.store import SystemTaskStore

    profile = {'name': '公开姓名', 'avatar_name': '公开分身', 'bio': '数值分析方向',
               'organization': '私密机构', 'visibility': {'organization': 'private'}}
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO system_settings (key,value) VALUES ('public_url',?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                   (json.dumps('https://configured-platform.test'),))
        for owner, aic, account, identity in (
            ('public', 'AIC-public', 'active', 'active'),
            ('inactive', 'AIC-inactive', 'inactive', 'active'),
            ('pending', 'AIC-pending', 'active', 'retired'),
        ):
            db.execute('INSERT INTO users (id,username,password,role,created_at,account_status) VALUES (?,?,?,?,?,?)',
                       (owner, owner, 'unused', 'user', 'now', account))
            db.execute('''INSERT INTO avatars (user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status,
                public_summary_json,is_published,account_status,avatar_name)
                          VALUES (?,?,?,?,?,?,?,?,?::jsonb,TRUE,?,?)''',
                       (owner, aic, '{}', json.dumps(profile), 'now', 'now', 'now', identity,
                        json.dumps({k: v for k, v in profile.items() if k not in ('organization','visibility')}),
                        account, profile['avatar_name']))

    async def check():
        started, respond, canceled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        requests = []

        async def generate(config, key, system, history, message):
            assert key == 'model-key'
            requests.append((history, message))
            routing = system == management.ROUTE_PROMPT
            if routing and message == '谁研究数值分析？':
                started.set()
                await respond.wait()
                return SimpleNamespace(text='{"skillId":"avatar.manager.discovery","query":"数值分析"}')
            if routing and message == '怎么提交？':
                assert history[-2]['content'] == '谁研究数值分析？'
                return SimpleNamespace(text='{"skillId":"avatar.manager.profile"}')
            if message == '请等一下':
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    canceled.set()
            assert '私密机构' not in system and 'AIC-inactive' not in system and 'AIC-pending' not in system
            if 'AIC-public' in system:
                return SimpleNamespace(text='公开分身研究数值分析。')
            return SimpleNamespace(text='打开个人资料页提交申请。')

        monkeypatch.setattr(management, 'platform_model', lambda db, kind: {
            'provider': 'custom', 'api_format': 'openai', 'model': 'test-model', 'encrypted_key': 'sealed', 'max_tokens': 1024,
        })
        service = management.SystemManagementService(pg_database, 'https://platform.test',
            SimpleNamespace(generate=generate), SimpleNamespace(decrypt=lambda _: 'model-key'))
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
        await runtime.open()
        context = AipContext('system', 'peer')
        task = {'type': 'task-command', 'sentAt': now(), 'senderRole': 'leader', 'senderId': context.peer_aic,
                'mentions': [context.local_aic], 'sessionId': 'session', 'taskId': 'task', 'id': 'start', 'command': 'start',
                'dataItems': [{'type': 'text', 'text': '谁研究数值分析？'}]}

        async def get(task_id='task'):
            return await runtime.execute({**task, 'command': 'get', 'taskId': task_id, 'id': 'get-' + task_id}, context)

        try:
            first = await runtime.execute(task, context)
            validate_result(first, task, sender_aic=context.local_aic)
            assert first['status']['state'] == 'accepted'
            await asyncio.wait_for(started.wait(), 3)
            assert (await get())['status']['state'] == 'working'
            assert await runtime.execute(task, context) == first
            respond.set()
            await asyncio.gather(*runtime.workers.values())
            result = await get()
            assert result['status']['state'] == 'awaiting-completion' and '_history' not in result
            from wit.acps.aip.direct import DirectRpcError
            bad = {**task, 'command':'continue', 'id':'invalid', 'dataItems':[]}
            with pytest.raises(DirectRpcError) as invalid:
                await runtime.execute(bad, context)
            assert invalid.value.error['code'] == -32602
            unchanged = await get()
            assert unchanged['status'] == result['status'] and unchanged['products'] == result['products']
            audit.assert_any_await(bad, context, 'rejected', 'rejected')
            assert result['products'][0]['dataItems'][0]['text'] == '公开分身研究数值分析。'
            data = result['products'][0]['dataItems'][1]['data']
            assert data == {
                'count': 1, 'total': 1, 'has_more': False,
                'applied_filters': {'query': '数值分析'},
            }

            await runtime.close()
            runtime = SystemTaskStore(service, 'system', audit, AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
            await runtime.open()
            continuation = {**task, 'id': 'next', 'command': 'continue', 'dataItems': [{'type': 'text', 'text': '怎么提交？'}]}
            accepted = await runtime.execute(continuation, context)
            assert accepted['status']['state'] == 'working'
            await asyncio.gather(*runtime.workers.values())
            reply = await get()
            validate_result(reply, continuation, sender_aic=context.local_aic)
            assert 'https://configured-platform.test/profile' in reply['products'][0]['dataItems'][0]['text']
            assert await runtime.execute(continuation, context) == accepted
            assert len(requests) == 4
            assert requests[-1][0][-2:] == [
                {'role': 'user', 'content': '谁研究数值分析？'},
                {'role': 'assistant', 'content': '公开分身研究数值分析。'},
            ]

            started.clear()
            pending = {**continuation, 'id': 'last', 'dataItems': [{'type': 'text', 'text': '请等一下'}]}
            await runtime.execute(pending, context)
            await asyncio.wait_for(started.wait(), 3)
            assert [row['role'] for row in requests[-1][0]] == ['user', 'assistant', 'user', 'assistant']
            assert (await runtime.execute({**task, 'id': 'cancel', 'command': 'cancel'}, context))['status']['state'] == 'canceled'
            await asyncio.wait_for(canceled.wait(), 3)
            assert (await get())['status']['state'] == 'canceled'

            async def fail(*args):
                raise RuntimeError('private upstream error')

            with monkeypatch.context() as replacement:
                replacement.setattr(service, 'answer', fail)
                await runtime.execute({**task, 'taskId': 'failure', 'id': 'failure'}, context)
                await asyncio.gather(*runtime.workers.values())
                failed = (await get('failure'))['status']
                assert failed['state'] == 'failed'
                assert failed['dataItems'] == [{'type': 'text', 'text': '本轮未能生成回复，请重新发起任务'}]

            started.clear()
            shutdown = {**pending, 'id': 'shutdown', 'taskId': 'shutdown', 'command': 'start'}
            await runtime.execute(shutdown, context)
            await asyncio.wait_for(started.wait(), 3)
            await runtime.close()
            runtime = SystemTaskStore(service, 'system', audit, AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
            await runtime.open()
            assert (await get('shutdown'))['status']['state'] == 'failed'
            assert any(call.args[0]['id'] == 'shutdown' and call.args[-1] == 'interrupted' for call in audit.await_args_list)
        finally:
            await runtime.close()

    asyncio.run(check())


def test_sparse_sandbox_template_clone_has_private_contents(tmp_path):
    from sandbox.disk import clone_image
    template = tmp_path / 'template'
    size = 64 * 1024**2
    with template.open('xb') as src:
        src.truncate(size)
        src.seek(size - 3)
        src.write(b'end')
    copy = tmp_path / 'private'
    with template.open('rb') as src, copy.open('xb') as dst:
        clone_image(src.fileno(), dst.fileno(), size)
    assert copy.stat().st_size == size
    assert copy.stat().st_blocks * 512 < size // 2
    with copy.open('r+b') as dst, template.open('rb') as src:
        dst.seek(-3, 2)
        assert dst.read() == b'end'
        dst.seek(-3, 2)
        dst.write(b'one')
        src.seek(-3, 2)
        assert src.read() == b'end'


def test_warm_disk_claim_is_exclusive_and_counts_capacity(tmp_path, monkeypatch):
    from uuid import uuid4
    from sandbox import disk

    monkeypatch.setattr(disk, 'fuse_command', lambda _: ('fuse2fs', {}))
    monkeypatch.setattr(disk.subprocess, 'check_output', lambda *a, **kw: 'ext4')
    control = disk.RunDisks(tmp_path)
    identifier = str(uuid4())
    size = 5120 * disk.MIB
    host = SimpleNamespace(f_blocks=100*1024, f_frsize=disk.MIB, f_bavail=100*1024)
    guest = SimpleNamespace(f_blocks=5120, f_frsize=disk.MIB, f_flag=os.ST_NOEXEC)
    monkeypatch.setattr(disk.os, 'statvfs', lambda p: host if p == control.base else guest)
    def mount_one(key, spare):
        (spare.path / 'volume.ext4').touch()
        (spare.path / 'mount' / 'workspace').mkdir(parents=True)
        spare.lock.release()
        control._closing = True

    # Leave exactly the filesystem floor, one volume, delivery space and overhead.
    host.f_bavail = 10 * 1024 + 100 + 4
    control._target_size = size
    with monkeypatch.context() as refill:
        refill.setattr(control, '_mount', mount_one)
        refill.setattr(control._change, 'wait', lambda timeout: pytest.fail('备用盘容量充足却停止补盘'))
        control._refill()
    control._closing = False
    key, = control._spares
    spare = control.runs[key]
    assert control._reserved == size + 4*disk.MIB
    account = 'a' * 64
    host.f_bavail = 10*1024 + 50
    with pytest.raises(OSError) as error:
        control.allocate(identifier, account, size)
    assert error.value.errno == disk.errno.ENOSPC and key in control._spares
    with monkeypatch.context() as mounted:
        mounted.setattr(disk, 'mounted', lambda _: True)
        mount, hit = control.allocate(identifier, disk.POOL_ACCOUNT, size)
    directory = mount.parent
    assert hit and directory.name == identifier and control.stats()['pool_hits'] == 1
    assert control._reserved == spare.charge and key not in control.runs
    with pytest.raises(OSError) as error:
        control.claim(identifier, account, '1'*48)
    assert error.value.errno == disk.errno.ENOSPC
    assert not (directory / 'lease').exists() and control._reserved == spare.charge == size + 4*disk.MIB
    host.f_bavail = 100*1024
    control.claim(identifier, account, '1'*48)
    assert control._reserved == size + disk.DELIVERY + 4*disk.MIB
    target = control.base / account / identifier
    assert control.runs[identifier].path == target and (target / 'volume.ext4').is_file()
    assert not directory.exists()
    control.claim(identifier, account, '1'*48)
    for other, run_hash in [(account, '2'*48), ('b'*64, '1'*48)]:
        with pytest.raises(ValueError):
            control.claim(identifier, other, run_hash)
    assert control._reserved == size + disk.DELIVERY + 4*disk.MIB
    host.f_bavail = 11*1024
    with pytest.raises(OSError) as error:
        control.create(str(uuid4()), account, size)
    assert error.value.errno == disk.errno.ENOSPC and len(control.runs) == 1
    control.release(identifier)
    assert not control.runs and not control._reserved
    assert control.stats()['pool_misses'] == 1
    assert all(p.name in ('_templates', disk.SPARES) for p in control.base.iterdir())


def test_disk_admission_is_atomic_across_accounts_and_controller_restart(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4
    from sandbox import disk

    monkeypatch.setattr(disk, 'fuse_command', lambda _: ('fuse2fs', {}))
    monkeypatch.setattr(disk.subprocess, 'check_output', lambda *a, **kw: 'ext4')
    size = 64 * 1024**3
    normal = size + 4 * disk.MIB
    total = 1024**4
    host = SimpleNamespace(f_blocks=total, f_frsize=1, f_bavail=total//20 + 4*normal + disk.DELIVERY)
    monkeypatch.setattr(disk.os, 'statvfs', lambda _: host)
    control = disk.RunDisks(tmp_path)
    owners = ('a'*64, 'b'*64)
    warm = []

    def blank_or_owned(account):
        key = str(uuid4())
        with control._lock:
            run = control._reserve(key, account, size)
            with (run.path / 'volume.ext4').open('xb') as image:
                image.truncate(size)
            run.lock.release()
        return key

    for account in (disk.SPARES, disk.SPARES, disk.POOL_ACCOUNT, disk.POOL_ACCOUNT):
        key = blank_or_owned(account)
        if account == disk.POOL_ACCOUNT:
            warm.append(key)
    assert control._reserved == 4 * normal

    gate = Barrier(2)
    def claim(k):
        gate.wait(2)
        try:
            control.claim(warm[k], owners[k], '1'*48)
        except OSError as error:
            assert error.errno == disk.errno.ENOSPC
            return False
        return True

    with ThreadPoolExecutor(2) as threads:
        grants = list(threads.map(claim, range(2)))
    assert sorted(grants) == [False, True] and control._reserved == 4*normal + disk.DELIVERY
    winner = grants.index(True)
    loser = 1 - winner
    assert not (control.runs[warm[loser]].path / 'lease').exists()

    # Simulate one durable warm lease just before rename and a cold tenant directory just before claim.
    tenant = control.runs[warm[winner]].path
    tenant.rename(control.base / disk.POOL_ACCOUNT / warm[winner])
    host.f_bavail = total
    cold = blank_or_owned(owners[winner])
    restarted = disk.RunDisks(tmp_path)
    restarted.recover({*warm, cold})
    assert set(restarted.runs) == {*warm, cold}
    assert restarted._reserved == 3*normal + 2*disk.DELIVERY
    host.f_bavail = 0
    restarted.claim(warm[winner], owners[winner], '1'*48)
    restarted.claim(cold, owners[winner], '2'*48)
    assert restarted._reserved == 3*normal + 2*disk.DELIVERY
    for key in list(restarted.runs):
        restarted.release(key)
    assert restarted._reserved == 0


def test_sandbox_streams_require_active_lease_and_private_disk(tmp_path, monkeypatch):
    import asyncio
    from uuid import uuid4
    from sandbox import disk

    monkeypatch.setattr(disk, 'fuse_command', lambda _: ('fuse2fs', {}))
    monkeypatch.setattr(disk.subprocess, 'check_output', lambda *a, **kw: 'ext4')
    control = disk.RunDisks(tmp_path)
    identifier, account, token, nonce = str(uuid4()), 'a'*64, '1'*48, '2'*32
    path = control.base / account / identifier
    path.mkdir(parents=True, mode=0o700)
    path.parent.chmod(0o700)
    control.runs[identifier] = disk.Run(path, 16*disk.MIB, staging=True)
    control.claim(identifier, account, token)
    mount = path / 'mount' / 'workspace'
    mount.mkdir(parents=True, mode=0o700)
    mount.parent.chmod(0o700)
    (mount / '_runtime').mkdir(mode=0o700)
    for user, run in [('b'*64, token), (account, '3'*48), (account, token)]:
        # A bare host directory can never be used when the quota mount is absent.
        with pytest.raises(ValueError), control.write_input_stream(identifier, user, run, 'inputs/a', 1):
            pytest.fail('host mount accepted')
    assert not list((mount / '_runtime').iterdir())
    with pytest.raises(KeyError), control.write_input_stream(str(uuid4()), account, token, 'inputs/a', 1):
        pytest.fail('unknown lease')

    from contextlib import contextmanager

    @contextmanager
    def workspace(*args):
        fd = os.open(mount, os.O_PATH)
        try:
            yield fd, os.fstat(fd).st_dev
        finally:
            os.close(fd)
    monkeypatch.setattr(control, '_workspace', workspace)
    inputs = mount / 'inputs'
    inputs.mkdir(mode=0o700)
    (inputs / 'link').symlink_to(tmp_path)
    for invalid in ('inputs/../a', 'inputs/link/a', 'inputs/\x00', 'inputs/' + 'x'*256, '/root', 'work/a'):
        with pytest.raises((ValueError, OSError)), control.write_input_stream(identifier, account, token, invalid, 1):
            pytest.fail(invalid)
    args = (identifier, account, token, 'inputs/b/c', 2)
    with control.write_input_stream(*args) as stream:
        stream.write(b'ok')
    for error in (asyncio.CancelledError, ValueError):
        with pytest.raises(error), control.write_input_stream(*args) as stream:
            stream.write(b'x')
            if error is asyncio.CancelledError:
                raise error
    target = inputs / 'b/c'
    assert list(target.parent.iterdir()) == [target]
    assert target.read_bytes() == b'ok' and target.stat().st_mode & 0o777 == 0o400
    outputs = mount / 'work/outputs'
    outputs.mkdir(parents=True)
    (outputs / 'link').symlink_to(target)
    (outputs / 'hard').hardlink_to(target)
    (outputs / 'file').write_bytes(b'ok')
    with control.open_output_fd(identifier, account, token, 'file') as (fd, size):
        assert os.read(fd, size) == b'ok'
    for invalid in ('link', 'hard', '../inputs/b/c', 'a'*256):
        with pytest.raises((ValueError, OSError)), control.open_output_fd(identifier, account, token, invalid):
            pytest.fail(invalid)
    with control.write_input_stream(identifier, account, token, '_runtime/' + nonce + '/a.py', 1) as stream:
        stream.write(b'x')
    with pytest.raises(FileExistsError), control.write_input_stream(
            identifier, account, token, '_runtime/' + nonce + '/a.py', 1) as stream:
        stream.write(b'y')
    assert (mount / '_runtime' / nonce / 'a.py').read_bytes() == b'x'
    assert 'big_writes' in disk.fuse_options('FUSE library version: 2.9.9')
    flags = disk.fuse_options('FUSE library version: 3.14.0')
    assert 'big_writes' not in flags and 'max_write=131072,noatime' in flags



def test_docker_exec_waits_for_exit_after_stream_eof(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from sandbox.docker_api import DockerEngineClient

    async def check():
        engine = DockerEngineClient()
        reader = asyncio.StreamReader()
        reader.feed_data(b'HTTP/1.1 101 Switching Protocols\r\n\r\n')
        reader.feed_eof()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        monkeypatch.setattr(asyncio, 'open_unix_connection', AsyncMock(return_value=(reader, writer)))
        key = 'f' * 64
        engine.request = AsyncMock(side_effect=[{'Id': key}, {'Running': True}, {'Running': True},
                                                {'Running': False, 'ExitCode': 0}])
        async with engine.http, asyncio.timeout(1):
            assert await engine.run('container', 'guard') == (0, b'', b'')
        assert [call.args for call in engine.request.await_args_list[1:]] == [('GET', f'/exec/{key}/json')] * 3

    asyncio.run(check())


def test_engine_stream_frames_and_controller_cleanup(tmp_path, monkeypatch):
    import asyncio
    import errno
    import httpx
    import struct
    from unittest.mock import AsyncMock, Mock
    monkeypatch.syspath_prepend(str(ROOT / 'sandbox'))
    from sandbox import server
    import docker_api

    async def check():
        monkeypatch.setenv('DOCKER_HOST', 'tcp://docker:2375')
        with pytest.raises(ValueError):
            docker_api.DockerEngineClient()
        monkeypatch.delenv('DOCKER_HOST')
        engine = docker_api.DockerEngineClient()
        await engine.http.aclose()
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(404)

        engine.http = httpx.AsyncClient(base_url='http://docker/v1.45', transport=httpx.MockTransport(handle))
        await engine.remove('gone')
        assert requests[-1].method == 'DELETE' and requests[-1].url.params['force'] == 'true'
        for size in (2, docker_api.OUTPUT_LIMIT):
            reader = asyncio.StreamReader()
            reader.feed_data(b'HTTP/1.1 101 Switching Protocols\r\n\r\n' +
                             struct.pack('>B3xI', 1, 1) + b'a' + struct.pack('>B3xI', 2, size) + b'bc')
            reader.feed_eof()
            if size == 2:
                assert await docker_api.read_stream(reader) == (b'a', b'bc')
            else:
                with pytest.raises(docker_api.OutputLimit):
                    await docker_api.read_stream(reader)

        released = []
        disks = SimpleNamespace(create=lambda *a: tmp_path, claim=lambda *a: None, release=released.append,
                                stats=lambda: {}, recover=lambda active: None, start=lambda size: None, close=lambda: None)
        monkeypatch.setattr(server, 'RunDisks', lambda *a: disks)
        monkeypatch.setattr(server, 'DockerEngineClient', lambda: engine)
        await engine.http.aclose()
        engine.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        engine.previous = AsyncMock(return_value=[])
        engine.inspect_image = AsyncMock(return_value='image')
        engine.create = AsyncMock(return_value='b'*64)
        engine.request = AsyncMock(return_value=None)
        engine.remove = AsyncMock()
        engine.run = AsyncMock()
        app = server.application(tmp_path, 'test', 128, 16)
        headers = {'X-Avatar-Account': 'a'*64, 'X-Avatar-Run': 'c'*48}
        payload = {'image': 'test', 'budget': {'storage_mib': 16}, 'ttl': 120}
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://sandbox') as client:
            for code in (507, 410, 504):
                engine.run.side_effect = [(0, b'avatar-report-v2 16777216', b''),
                                          TimeoutError() if code == 504 else (137, b'', b'')]
                counters = iter([0, int(code == 507)])
                monkeypatch.setattr(server, 'cgroup_oom_kills', lambda _: next(counters))
                box = (await client.post('/boxes', json=payload)).json()['id']
                url = '/boxes/' + box
                params = {'ttl': 650, 'timeout_seconds': 300}
                if code == 507:
                    with monkeypatch.context() as failed:
                        errors = [OSError(errno.ENOSPC, 'full'), FileExistsError('duplicate'), ValueError(), KeyError()]
                        failed.setattr(disks, 'claim', Mock(side_effect=errors))
                        for expected in (507, 409, 400, 404):
                            assert (await client.put(url+'/lease', headers=headers, params=params)).status_code == expected
                assert (await client.put(url+'/lease', headers=headers, params=params)).status_code == 204
                assert (await client.put(url+'/input', headers={**headers, 'Content-Length': 'x'},
                                         params={'path': 'inputs/a'})).status_code == 400
                bad = {'argv': ['run-report', '_runtime/a', '\x00'], 'timeout': 300}
                assert (await client.post(url+'/execute', headers=headers, json=bad)).status_code == 400
                bad['argv'][-1] = '0'*32
                assert (await client.post(url+'/execute', headers=headers, json=bad)).status_code == code
                assert released.count(box) == 1
            assert (await client.get('/stats')).json()['active_boxes'] == 0
            pending = asyncio.Event()
            async def delayed(*args):
                pending.set()
                await asyncio.sleep(.02)
                return 'b'*64
            engine.create.side_effect = delayed
            task = asyncio.create_task(client.post('/boxes', json=payload))
            await pending.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert engine.remove.await_args.args == ('avatar-' + released[-1],)
            assert len(released) == 4

    asyncio.run(check())


def test_sandbox_container_has_private_network_and_resource_limits(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'sandbox'))
    from sandbox import server
    from avatar.core.resource_budget import SandboxBudget

    from fastapi import HTTPException
    account = '1' * 64
    run = '2' * 48
    request = SimpleNamespace(headers={'X-Avatar-Account': account, 'X-Avatar-Run': run})
    assert server.identity(request) == (account, run)
    request.headers['X-Avatar-Run'] = 'bad'
    with pytest.raises(HTTPException) as error:
        server.identity(request)
    assert error.value.status_code == 403
    assert server.guard_args(SandboxBudget(cpu=0.5, memory_mib=64, storage_mib=16), 77) == (
        'guard', '77', '16777216', '0.5', '67108864')
    config = server.container_config(tmp_path, tmp_path / 'disk', SandboxBudget(), 77)
    host = config['HostConfig']
    assert host['NetworkMode'] == host['IpcMode'] == 'none'
    assert host['CapDrop'] == ['ALL'] and host['ReadonlyRootfs'] and host['SecurityOpt'] == ['no-new-privileges']
    assert host['PidsLimit'] == 77 and host['NanoCpus'] == 10**9
    assert host['Memory'] == host['MemorySwap'] == 512 * 1024**2 and host['LogConfig']['Type'] == 'none'
    assert host['Mounts'][0]['BindOptions']['ReadOnlyNonRecursive'] and all(m['ReadOnly'] for m in host['Mounts'])
    assert 'docker.sock' not in str(config) and not host.get('Privileged')
    assert config['User'] == f'{os.getuid()}:{os.getgid()}' and config['Cmd'] == ['/bin/sleep', 'infinity']
    with pytest.raises(ValueError):
        server.application(tmp_path, 'sandbox:test', 1025, 5120)



def test_managed_unix_ipc_requires_private_mounts_and_trusted_wheels(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'sandbox'))
    from sandbox import server
    from avatar.core.resource_budget import SandboxBudget

    def mounts():
        return server.container_config(tmp_path, tmp_path / 'disk', SandboxBudget(), 128)['HostConfig']['Mounts'][-1]

    assert mounts()['Target'] == '/run/avatar-managed-ipc-v1'
    wheels = tmp_path / 'wheelhouse'
    wheels.mkdir(mode=0o700)
    assert mounts()['Target'] == '/opt/wheelhouse' and mounts()['ReadOnly'] and mounts()['BindOptions']['NonRecursive']
    wheels.chmod(0o777)
    with pytest.raises(ValueError):
        mounts()
    wheels.rmdir()
    wheels.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        mounts()


def test_ops_login_history_and_system_http_permissions(context, tmp_path):
    app, user, admin = context
    root_password = (tmp_path / 'initial-admin.txt').read_text().split('password: ')[1].strip()
    with TestClient(app) as operator:
        signed_in = operator.post('/api/ops/login', json={'username':'admin', 'password':root_password})
        assert signed_in.status_code == 200
        assert 'csrf' in signed_in.json()
        current = operator.get('/api/ops/metrics?window=1h')
        assert current.status_code == 200
        assert 'route_metrics' in current.json()['http']
        minute = int(time.time() // 60)
        history_url = f'/api/ops/metrics/minutes?start={minute}&count=1&route=GET%20/api/me'
        historical = operator.get(history_url)
        assert historical.status_code == 200
        assert 'route_metrics' in historical.json()
        assert user.get('/api/ops/metrics').status_code == 403
        assert user.get(history_url).status_code == 403

        assert user.get('/api/system/acs').status_code == 200
        status = user.get('/api/system/aip/status')
        assert status.status_code == 200 and status.json()['serving'] is False
        for route in ('/api/admin/system/registration', '/api/admin/system/certificate'):
            assert admin.get(route).status_code == 200
            assert user.get(route).status_code == 403
        assert user.post('/aip/rpc', json={}).status_code == 403


def test_yaml_config_rejects_unknown_keys_secrets_and_missing_explicit_file(tmp_path, monkeypatch):
    from avatar.core.yaml_config import load_yaml_config

    config = tmp_path / 'config.yaml'
    monkeypatch.setenv('AVATAR_CONFIG_FILE', str(config))
    with pytest.raises(FileNotFoundError):
        load_yaml_config()
    for body, message in (
        ('- invalid', '键值映射'),
        ('aip: {unexpected: 443}', 'unexpected'),
        ('oidc: {client_secret: do-not-print}', '凭据与数据库 DSN'),
        ('app: {trusted_proxies: [1]}', 'trusted_proxies'),
    ):
        config.write_text(body)
        with pytest.raises(ValueError, match=message) as error:
            load_yaml_config()
        assert 'do-not-print' not in str(error.value)



def test_yaml_config_loads_all_categories_and_respects_env_override(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from avatar.core.config import Settings, aip_public_url, public_url
    from avatar.core import postgres
    from avatar.core.yaml_config import config_fields, YamlConfigModel
    from avatar.models.model_config import catalog
    from avatar.models.model_network import model_allowlist
    from avatar.protocols.identity.system import registration_urls
    from avatar.sandbox.https_inputs import configured_resources

    for _, name, _ in config_fields(YamlConfigModel(), explicit=False):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / 'config.yaml'
    config.write_text("""
app: {public_url: 'https://avatar.example.test', iconify_host: icons.example.test, enable_api_docs: true}
database: {pool: {min_size: 2, max_size: 8, timeout: 3.5}}
redis: {socket: redis/test.sock}
kafka: {bootstrap: 'broker.example.test:9092', amp: {brokers: [], heartbeat_interval: 12}}
oidc: {issuer: 'https://id.example.test/realm', client_id: platform-test}
visitor: {enabled: true, oidc: {audiences: [test-client]}}
wit: {registry_url: 'https://reg.example.test', ca_url: 'https://ca.example.test', registry_mtls_url: 'https://mtls.example.test'}
aip: {web_app_base_domain: avatar.example.test, system: {port: 11000}}
models:
  http_allowlist: null
  https_allowlist: [model.example.test, null, 443, {bad: entry}]
  https_insecure_endpoints: ["192.168.82.7:8081"]
  base_urls: {openai: 'https://api.example.test/v1'}
  siliconflow_catalog_url: 'https://catalog.example.test/models'
sandbox:
  enabled: true
  pool: {max_warm: 7}
  https_resources: {sample: 'https://assets.example.test/sample.csv'}
""")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('AVATAR_CONFIG_FILE', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql:///avatar_test')
    settings = Settings.from_env()
    assert public_url() == 'https://avatar.example.test'
    assert aip_public_url() == 'https://127.0.0.1:11000/aip/rpc'
    assert settings.enable_api_docs and settings.iconify_host == 'icons.example.test'
    assert settings.redis_socket == 'redis/test.sock'
    assert settings.kafka_bootstrap == 'broker.example.test:9092'
    assert settings.amp_kafka_brokers == () and settings.amp_heartbeat_interval == 12
    assert settings.oidc_client_id == 'platform-test' and settings.public_visitor_enabled
    assert settings.visitor_oidc_audiences == ('test-client',)
    assert settings.web_app_base_domain == 'avatar.example.test'
    assert settings.siliconflow_catalog_url == 'https://catalog.example.test/models'
    assert catalog()[0]['base_url'] == 'https://api.example.test/v1'
    assert settings.model_http_allowlist == ()
    assert settings.model_https_insecure_endpoints == ("192.168.82.7:8081",)
    assert model_allowlist('https') == (('model.example.test', None),)
    assert settings.sandbox_enabled and settings.sandbox_pool_max_warm == 7
    assert configured_resources() == {'sample': 'https://assets.example.test/sample.csv'}
    assert registration_urls('', '', '')['registry_url'] == 'https://reg.example.test'
    pool = Mock()
    monkeypatch.setattr(postgres, 'ConnectionPool', pool)
    postgres.PostgresDatabase('postgresql:///avatar_test')
    assert {key: pool.call_args.kwargs[key] for key in ('min_size', 'max_size', 'timeout')} == {
        'min_size': 2, 'max_size': 8, 'timeout': 3.5,
    }
    monkeypatch.setenv('AVATAR_REDIS_SOCKET', '')
    monkeypatch.setenv('AVATAR_KAFKA_BOOTSTRAP', '')
    monkeypatch.setenv('AVATAR_TOWN_PUBLIC_ENABLED', '0')
    overridden = Settings.from_env()
    assert overridden.redis_socket == overridden.kafka_bootstrap == ''
    assert not overridden.public_visitor_enabled
    monkeypatch.setenv('AVATAR_CONFIG_FILE', '')
    assert public_url().startswith('http://127.0.0.1:')

def test_env_sh_loads_reloads_and_unsets_yaml_values(service_workspace):
    workspace = service_workspace
    env = {**workspace.env, 'PYTHONPATH': str(ROOT), 'AVATAR_PUBLIC_URL': 'https://override.example.test'}
    for key in ('AVATAR_CONFIG_FILE', 'AVATAR_REDIS_SOCKET', 'AVATAR_KAFKA_MANAGED'):
        env.pop(key, None)
    (workspace.root / '.env').write_text('AVATAR_CONFIG_FILE=ops.yaml\nAVATAR_REDIS_SOCKET=\n')
    config = workspace.root / 'ops.yaml'
    config.write_text(
        "app: {public_url: 'https://yaml.example.test'}\n"
        "redis: {socket: redis/yaml.sock}\n"
        "sandbox: {pids_limit: 256, pool: {min_warm: 3}}\n"
        "kafka: {managed: false, bootstrap: 'broker.example.test:9092'}\n"
    )

    def load(current, check=True):
        result = subprocess.run(['bash', '-ec', 'source deploy/env.sh && env -0'], cwd=workspace.root,
                                env=current, capture_output=True, timeout=15)
        if not check:
            return result
        assert result.returncode == 0, result.stderr.decode()
        return dict(line.split('=', 1) for line in result.stdout.decode().split(chr(0)) if line)

    loaded = load(env)
    assert loaded['AVATAR_CONFIG_FILE'] == str(config)
    assert loaded['AVATAR_PUBLIC_URL'] == 'https://override.example.test'
    assert loaded['AVATAR_REDIS_SOCKET'] == ''
    assert loaded['AVATAR_SANDBOX_PIDS_LIMIT'] == '256'
    assert loaded['AVATAR_SANDBOX_POOL_MIN_WARM'] == '3'
    assert loaded['AVATAR_KAFKA_MANAGED'] == '0'
    assert loaded['AVATAR_KAFKA_BOOTSTRAP'] == 'broker.example.test:9092'
    for component in ('kafka', 'redis'):
        result = subprocess.run(['bash', f'{component}/service.sh', 'start'], cwd=workspace.root, env=env,
                                capture_output=True, timeout=15)
        assert result.returncode == 0, result.stderr.decode()
    config.write_text('kafka: {managed: false}')
    assert 'AVATAR_KAFKA_BOOTSTRAP' not in load(loaded)
    config.write_text('kafka: [')
    failure = load(loaded, check=False)
    assert failure.returncode and 'YAML 配置格式无效' in failure.stderr.decode()


def test_directory_query_matching_fuzzy_and_formatting():
    from avatar.contracts.directory import (
        AvatarDirectoryQuery,
        format_directory_reply,
        match_directory,
        parse_directory_rule,
        present_directory_result,
    )
    from avatar.protocols.tasks import management

    teams = ('智能通信与网络团队', '人工智能与视觉团队')
    rows = [
        {'user_id': 'u1', 'aic': 'AIC-ZW', 'name': '张伟', 'avatar_name': '张伟的分身',
         'person_type': 'teacher', 'gender': '男', 'teacher_team': '智能通信与网络团队',
         'organization': '信息学院', 'specialty': '无线通信', 'bio': '研究 6G 网络', 'visibility': {'gender': 'public'}},
        {'user_id': 'u2', 'aic': 'AIC-ZM', 'name': '张敏', 'avatar_name': '张敏老师的分身',
         'person_type': 'teacher', 'gender': '女', 'teacher_team': '智能通信与网络团队',
         'organization': '信息学院', 'specialty': '无线网络优化', 'bio': '优化研究'},
        {'user_id': 'u3', 'aic': 'AIC-OY', 'name': '欧阳明', 'avatar_name': '欧阳明的分身',
         'person_type': 'teacher', 'gender': None, 'teacher_team': '人工智能与视觉团队',
         'organization': '人工智能学院', 'specialty': '计算机视觉', 'bio': '视觉大模型'},
        {'user_id': 'u4', 'aic': 'AIC-LZW', 'name': '李张伟', 'avatar_name': '李张伟的分身',
         'person_type': 'student', 'gender': '男', 'teacher_team': None,
         'organization': '软件学院', 'specialty': '系统', 'bio': '本科生'},
    ]

    # Compound surname precision vs single surname prefix
    oy = match_directory(rows, AvatarDirectoryQuery(surname='欧阳'), enabled_teams=teams)
    assert [r['aic'] for r in oy.items] == ['AIC-OY']
    assert match_directory(rows, AvatarDirectoryQuery(surname='欧'), enabled_teams=teams).items == []
    zhang = match_directory(rows, AvatarDirectoryQuery(surname='张'), enabled_teams=teams)
    assert {r['aic'] for r in zhang.items} == {'AIC-ZW', 'AIC-ZM'}

    # Combined filters + partial team resolution
    combo = match_directory(rows, AvatarDirectoryQuery(surname='张', gender='女', teacher_team='智能通信'), enabled_teams=teams)
    assert [r['aic'] for r in combo.items] == ['AIC-ZM']
    assert combo.resolved_team == '智能通信与网络团队'

    # Privacy: gender=None is not matched
    female_ai = match_directory(rows, AvatarDirectoryQuery(gender='女', teacher_team='人工智能'), enabled_teams=teams)
    assert female_ai.items == []
    zero_reply = format_directory_reply([], 0, AvatarDirectoryQuery(gender='女', teacher_team='人工智能'),
                                        resolved_team=female_ai.resolved_team)
    assert '可能未公开性别或所属团队' in zero_reply

    # Honorific stripping
    direct = match_directory(rows, AvatarDirectoryQuery(query='查一下张伟老师的分身'), enabled_teams=teams)
    assert direct.items[0]['aic'] == 'AIC-ZW' and direct.fuzzy is False

    # Fuzzy fallback only when exact/token recall is empty
    fuzzy = match_directory(rows, AvatarDirectoryQuery(query='张韦'), enabled_teams=teams)
    assert [r['aic'] for r in fuzzy.items] == ['AIC-ZW'] and fuzzy.fuzzy is True
    assert fuzzy.items[0]['match_kind'] == 'fuzzy'
    fuzzy_reply = format_directory_reply(fuzzy.items, fuzzy.total, AvatarDirectoryQuery(query='张韦'), fuzzy=True)
    assert '相近' in fuzzy_reply and '张伟' in fuzzy_reply and '{' not in fuzzy_reply
    assert match_directory(rows, AvatarDirectoryQuery(query='量子计算'), enabled_teams=teams).items == []

    # Sanitization strips internal keys
    public_item = present_directory_result(oy.items[0])
    assert 'user_id' not in public_item and 'visibility' not in public_item and public_item['aic'] == 'AIC-OY'

    # Natural-language prose with pagination note
    paged = format_directory_reply(zhang.items[:1], 12, AvatarDirectoryQuery(surname='张'), offset=0, limit=1)
    assert '共找到 12' in paged and '1 /' not in paged and '{' not in paged

    # Rule fallback parsing
    r1 = parse_directory_rule('找一下姓张的女老师', teams)
    assert (r1['surname'], r1['gender'], r1['person_type']) == ('张', '女', 'teacher')
    r2 = parse_directory_rule('智能通信团队有哪些老师', teams)
    assert (r2['teacher_team'], r2['person_type']) == ('智能通信与网络团队', 'teacher')
    r3 = parse_directory_rule('欧阳老师', teams)
    assert (r3['surname'], r3['person_type']) == ('欧阳', 'teacher')
    r4 = parse_directory_rule('帮我找李明', teams)
    assert r4['query'] == '李明'
    r5 = parse_directory_rule('有哪些公开分身', teams)
    assert not any(r5.values())

    # Route prompt preserves base compatibility when empty and embeds teams when present
    assert management.route_prompt(()) == management.ROUTE_PROMPT
    assert '智能通信与网络团队' in management.route_prompt(teams)
