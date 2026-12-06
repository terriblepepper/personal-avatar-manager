import json
import logging
from datetime import UTC, datetime, timedelta

from types import SimpleNamespace

from avatar.core.config import Settings
from avatar.core.runtime_logs import RuntimeLogs, capture_runtime_logs
from avatar.protocols.transport.request_logs import AipRequestLog


def test_runtime_logs_keep_thirty_days_and_only_remove_managed_files(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_URL', 'dbname=avatar_test')
    assert Settings.from_env().log_retention_days == 30
    monkeypatch.setenv('AVATAR_LOG_RETENTION_DAYS', '2')
    settings = Settings.from_env()
    logs = RuntimeLogs(tmp_path, settings.log_retention_days)
    today = datetime(2026, 12, 6, tzinfo=UTC)
    for offset in range(3):
        at = today - timedelta(days=offset)
        logs.append('runtime', {'message': 'platform'}, at=at)
        logs.append('aip-inbound', {'receiver': 'avatar'}, at=at)
    unmanaged = logs.root / 'old-diagnostics.log'
    unmanaged.touch()
    target = tmp_path / 'keep.txt'
    target.touch()
    (logs.root / 'aip-inbound-2026-12-01.jsonl').symlink_to(target)
    logs.prune(today)
    assert sorted(p.name for p in logs.root.glob('runtime-*.jsonl')) == [
        'runtime-2026-12-05.jsonl', 'runtime-2026-12-06.jsonl']
    assert sorted(p.name for p in logs.root.glob('aip-inbound-*.jsonl') if not p.is_symlink()) == [
        'aip-inbound-2026-12-05.jsonl', 'aip-inbound-2026-12-06.jsonl']
    assert unmanaged.exists() and target.exists()
    assert logs.root.stat().st_mode & 0o777 == 0o700
    assert (logs.root / 'runtime-2026-12-06.jsonl').stat().st_mode & 0o777 == 0o600


def test_runtime_archive_retains_platform_and_selected_avatar(tmp_path, monkeypatch):
    from avatar.core import runtime_logs

    logs = RuntimeLogs(tmp_path, 30)
    logger = logging.getLogger('avatar.runtime.test')
    with capture_runtime_logs(logs):
        logger.info('platform message')
        logger.warning('avatar startup failure', extra={'local_aic': 'AIC-avatar'})
        monkeypatch.setattr(runtime_logs, 'current_local_entity', lambda: SimpleNamespace(aic='AIC-avatar'))
        logger.warning('avatar message')
    logger.warning('after shutdown')
    records = [json.loads(line) for path in logs.root.glob('runtime-*.jsonl')
               for line in path.read_text().splitlines()]
    assert [(item['local_aic'], item['message']) for item in records] == [
        (None, 'platform message'), ('AIC-avatar', 'avatar startup failure'), ('AIC-avatar', 'avatar message')]


def test_aip_archive_preserves_raw_body_and_original_encoding(tmp_path):
    import base64

    log = AipRequestLog(Settings(data_dir=tmp_path), 'platform')
    raw = '{\n  "keycloakSubject": "分身", "keycloakUserId": "123", "keycloakUserId": "456"\n}'
    scope = {'method': 'POST', 'http_version': '1.1', 'path': '/aip/rpc',
             'raw_path': b'/aip/%72pc', 'query_string': b'tag=a&tag=b',
             'headers': [(b'x-fixture', b'\xff'), (b'x-fixture', b'other')]}
    log(scope, 'system', 'peer', raw.encode())
    encoded = raw.encode('utf-16')
    log(scope, 'system', 'peer', encoded)
    archive, = log.archive.root.glob('aip-inbound-*.jsonl')
    first, second = map(json.loads, archive.read_text().splitlines())
    assert first['request_json'] == raw
    assert first['raw_path'] == '/aip/%72pc' and first['query_string'] == 'tag=a&tag=b'
    assert [value.encode('latin-1') for name, value in first['headers'] if name == 'x-fixture'] == [bytes([255]), b'other']
    assert archive.stat().st_mode & 0o777 == 0o600
    assert base64.b64decode(second['body_base64']) == encoded
