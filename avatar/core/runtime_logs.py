"""Private daily archives for platform runtime and inbound AIP logs."""
import asyncio
import json
import logging
import os
import re
import stat
import sys
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from time import monotonic

from wit.acps.atr.storage import PrivateDirectory, lock_file
from wit.acps.identity import current_local_entity

from avatar.core.execution import run_blocking


ARCHIVE = re.compile(r'(runtime|aip-inbound)-([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl')


class RuntimeLogs:
    def __init__(self, data_dir, retention_days):
        self.root = data_dir / 'logs'
        self.retention_days = retention_days
        self.warn_after = 0

    def warn(self, error):
        now = monotonic()
        if now >= self.warn_after:
            self.warn_after = now + 60
            with suppress(OSError):
                print(f'平台日志归档失败（{type(error).__name__}）', file=sys.stderr)

    def append(self, kind, document, *, at=None):
        at = at or datetime.now(UTC)
        name = f'{kind}-{at.date().isoformat()}.jsonl'
        line = (json.dumps({'timestamp': at.isoformat(), **document}, separators=(',', ':')) + '\n').encode()
        with PrivateDirectory(self.root, create=True) as directory:
            with os.fdopen(directory.open(name, create=True), 'r+b', buffering=0) as stream:
                lock_file(stream.fileno())
                directory.validate(stream.fileno(), name)
                before = stream.seek(0, os.SEEK_END)
                try:
                    if stream.write(line) != len(line):
                        raise OSError('incomplete log write')
                except OSError:
                    stream.truncate(before)
                    raise

    def prune(self, at=None):
        today = (at or datetime.now(UTC)).date()
        oldest = (today - timedelta(days=self.retention_days - 1)).isoformat()
        with PrivateDirectory(self.root, create=True) as directory:
            for name in os.listdir(directory.fd):
                match = ARCHIVE.fullmatch(name)
                if match is None or match[2] >= oldest:
                    continue
                try:
                    info = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    directory.unlink(name, missing_ok=True)

    async def maintain(self):
        while True:
            try:
                await run_blocking(self.prune)
            except (OSError, ValueError) as error:
                self.warn(error)
            await asyncio.sleep(3600)


class RuntimeLogHandler(logging.Handler):
    def __init__(self, archive):
        super().__init__(logging.INFO)
        self.archive = archive

    def emit(self, record):
        try:
            entity = current_local_entity()
            local_aic = getattr(record, 'local_aic', None) or (entity.aic if entity is not None else None)
            self.archive.append('runtime', {
                'local_aic': local_aic,
                'level': record.levelname, 'logger': record.name, 'message': self.format(record),
            }, at=datetime.fromtimestamp(record.created, UTC))
        except (OSError, ValueError) as error:
            self.archive.warn(error)


@contextmanager
def capture_runtime_logs(archive):
    handler = RuntimeLogHandler(archive)
    app = logging.getLogger('avatar')
    prior_level = app.level
    if prior_level == logging.NOTSET and app.getEffectiveLevel() > logging.INFO:
        app.setLevel(logging.INFO)
    loggers = [logging.getLogger()]
    for name in ('uvicorn', 'uvicorn.error'):
        logger = logging.getLogger(name)
        if not logger.propagate:
            loggers.append(logger)
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        app.setLevel(prior_level)
        handler.close()
