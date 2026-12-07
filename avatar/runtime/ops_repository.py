"""Durable operations storage for the system identity."""
from contextlib import contextmanager
from threading import RLock

import psycopg

from avatar.contracts.db import StatementSpec
from avatar.core.db import dump
from avatar.core.db_session import PostgresSession
from avatar.core.postgres import WRITE_LOCK, lock_schema_transaction
from avatar.protocols.tasks.store import TERMINAL


TASK_KEY = "local_aic=%s AND peer_aic=%s AND group_id=%s AND session_key=%s AND task_id=%s"
COMMAND_KEY = "local_aic=%s AND peer_aic=%s AND group_id=%s AND command_id=%s"
LOCK = StatementSpec('system_task_owner_lock',
                     "SELECT pg_try_advisory_lock(hashtextextended(current_schema() || %s,0))")
RECEIPT = StatementSpec('system_task_receipt', f"SELECT wire,response FROM system_management_receipts WHERE {COMMAND_KEY}")
FIND = StatementSpec('system_task_find', """SELECT session_key,document,extract(epoch FROM deadline) AS deadline
    FROM system_management_tasks WHERE local_aic=%s AND peer_aic=%s AND group_id=%s AND task_id=%s
    AND (session_key=%s OR session_id=%s) LIMIT 2""")
LEGACY = StatementSpec('has_legacy_command', f"""SELECT TRUE AS found FROM system_management_tasks WHERE {COMMAND_KEY}
    UNION ALL SELECT TRUE FROM system_management_continuations WHERE {COMMAND_KEY} LIMIT 1""")
INSERT_TASK = StatementSpec('system_task_insert', """INSERT INTO system_management_tasks(
    local_aic,peer_aic,group_id,session_key,task_id,session_id,command_id,document,deadline,
    state,active_command_id,kind,updated_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),%s,%s,%s,%s)""")
UPDATE_FIELDS = "document=%s,deadline=to_timestamp(%s),finished_at=%s,state=%s,active_command_id=%s,updated_at=%s"
UPDATE_TASK = StatementSpec('system_task_update', f"UPDATE system_management_tasks SET {UPDATE_FIELDS} WHERE {TASK_KEY}")
UPDATE_ACTIVE = StatementSpec('system_task_update_active', f"""UPDATE system_management_tasks SET {UPDATE_FIELDS}
    WHERE {TASK_KEY} AND active_command_id=%s AND state IN ('accepted','working')""")
INSERT_CONTINUATION = StatementSpec('system_task_continue', f"""INSERT INTO system_management_continuations(
    management_task_id,local_aic,peer_aic,group_id,session_key,task_id,command_id)
    SELECT id,local_aic,peer_aic,group_id,session_key,task_id,%s FROM system_management_tasks WHERE {TASK_KEY}""")
INSERT_RECEIPT = StatementSpec('system_task_save_receipt', f"""INSERT INTO system_management_receipts(
    management_task_id,local_aic,peer_aic,group_id,session_key,task_id,command_id,operation,wire,response,pending_outcome)
    SELECT id,local_aic,peer_aic,group_id,session_key,task_id,%s,%s,%s,%s,%s
    FROM system_management_tasks WHERE {TASK_KEY}""")
PENDING = StatementSpec('system_task_pending', f"""SELECT * FROM system_management_receipts
    WHERE {TASK_KEY} AND pending_outcome IS NOT NULL ORDER BY command_id""")
PENDING_ALL = StatementSpec('system_task_pending_all', """SELECT * FROM system_management_receipts
    WHERE local_aic=%s AND pending_outcome IS NOT NULL ORDER BY command_id""")
SET_OUTCOME = StatementSpec('system_task_set_outcome', f"""UPDATE system_management_receipts
    SET pending_outcome=%s WHERE {COMMAND_KEY}""")
ACKNOWLEDGE = StatementSpec('system_task_acknowledge', f"""UPDATE system_management_receipts
    SET pending_outcome=NULL WHERE {COMMAND_KEY} AND pending_outcome=%s""")
RECOVER = StatementSpec('system_tasks_recover', """SELECT local_aic,peer_aic,group_id,session_key,task_id,
    session_id,command_id,document FROM system_management_tasks
    WHERE local_aic=%s AND finished_at IS NULL AND (deadline<=to_timestamp(%s)
    OR (%s AND state IN ('accepted','working')))""")
HAS_UNACKNOWLEDGED = StatementSpec('system_task_unacknowledged', f"""SELECT 1 FROM system_management_receipts
    WHERE {TASK_KEY} AND pending_outcome IS NOT NULL LIMIT 1""")
PRUNE = StatementSpec('system_tasks_prune', """DELETE FROM system_management_tasks t
    WHERE t.local_aic=%s AND t.finished_at<CURRENT_TIMESTAMP-INTERVAL '30 days'
      AND NOT EXISTS(SELECT 1 FROM system_management_receipts r
          WHERE r.management_task_id=t.id AND r.pending_outcome IS NOT NULL)""")


class SystemManagementRepository:
    def __init__(self, database, aic):
        self.database, self.aic = database, aic
        self._transactions = RLock()

    def acquire(self):
        # The persistent session fences writes for one local system identity.
        pool = self.database.service_pool or self.database.pool
        owner = psycopg.connect(pool.conninfo, autocommit=True)
        try:
            locked = PostgresSession(owner).query_one(LOCK, ('/system-management/' + self.aic,))
            if not locked['pg_try_advisory_lock']:
                raise RuntimeError('该系统身份的任务管理器已运行')
        except BaseException:
            owner.close()
            raise
        return owner

    @contextmanager
    def transaction(self, owner, *, write=False):
        with self._transactions, owner.transaction():
            if write:
                lock_schema_transaction(owner, WRITE_LOCK, shared=True)
            else:
                owner.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield PostgresSession(owner)

    @staticmethod
    def lookup(db, scope, session, task_id, command_id):
        receipt = db.query_one(RECEIPT, (*scope, command_id))
        rows = db.query_all(FIND, (*scope, task_id, session, session))
        legacy = not receipt and db.query_one(LEGACY, (*scope, command_id, *scope, command_id))
        return receipt, rows, legacy

    @staticmethod
    def insert_task(db, key, document, command_id, deadline):
        db.execute(INSERT_TASK, (*key, document['sessionId'], command_id, dump(document), deadline,
                                document['status']['state'], document.get('_active'),
                                document.get('_skill'), document['sentAt']))

    @staticmethod
    def save_task(db, key, document, deadline=None, *, active=None):
        state = document['status']['state']
        finished = document['sentAt'] if state in TERMINAL else None
        values = (dump(document), deadline, finished, state, document.get('_active'), document['sentAt'], *key)
        if active is None:
            return db.execute(UPDATE_TASK, values) == 1
        return db.execute(UPDATE_ACTIVE, (*values, active)) == 1

    @staticmethod
    def add_continuation(db, key, command_id):
        if db.execute(INSERT_CONTINUATION, (command_id, *key)) != 1:
            raise RuntimeError('续接命令的原任务不存在')

    @staticmethod
    def add_receipt(db, key, command_id, operation, wire, response, outcome):
        if db.execute(INSERT_RECEIPT, (command_id, operation, wire, response, outcome, *key)) != 1:
            raise RuntimeError('命令回执的原任务不存在')

    def pending(self, db, key):
        return db.query_all(PENDING, key) if key else db.query_all(PENDING_ALL, (self.aic,))

    @staticmethod
    def set_outcome(db, outcome, scope, command_id):
        db.execute(SET_OUTCOME, (outcome, *scope, command_id))

    @staticmethod
    def acknowledge(db, row):
        db.execute(ACKNOWLEDGE, (row['local_aic'], row['peer_aic'], row['group_id'],
                                 row['command_id'], row['pending_outcome']))

    def recoverable(self, db, timestamp, restart):
        return db.query_all(RECOVER, (self.aic, timestamp, restart))

    @staticmethod
    def has_unacknowledged(db, key):
        return db.query_one(HAS_UNACKNOWLEDGED, key) is not None

    def prune(self, db):
        db.execute(PRUNE, (self.aic,))


_TAKE_DISPATCH = StatementSpec('take_dispatch_batch', """
    DELETE FROM avatar_dispatch_events AS e
    USING (SELECT id FROM avatar_dispatch_events ORDER BY id LIMIT 100 FOR UPDATE SKIP LOCKED) AS pending
    WHERE e.id=pending.id RETURNING e.id,e.payload
""")
_MONITOR_TIMEOUT = StatementSpec('monitor_timeout', "SET LOCAL statement_timeout='1s'", prepare=False)
_METRIC_HISTORY = StatementSpec('monitor_metric_history', """
    SELECT minute, metrics - %s::text AS values FROM ops_metric_minutes WHERE minute >= %s ORDER BY minute
""")
_METRIC_SAVE = StatementSpec('monitor_save_metric', """
    INSERT INTO ops_metric_minutes(minute,metrics) VALUES (%s,%s)
    ON CONFLICT(minute) DO UPDATE SET metrics=EXCLUDED.metrics
""")
_METRIC_PRUNE = StatementSpec('monitor_prune_metrics', 'DELETE FROM ops_metric_minutes WHERE minute < %s')
_DATABASE_ACTIVITY = StatementSpec('monitor_database_activity', """
    SELECT numbackends,xact_commit,xact_rollback,deadlocks
    FROM pg_stat_database WHERE datname=current_database()
""")
_LOCK_WAITS = StatementSpec('monitor_lock_waits', """
    SELECT count(*) AS waiting FROM pg_stat_activity
    WHERE datname=current_database() AND wait_event_type='Lock'
""")
_DISPATCH_BACKLOG = StatementSpec('monitor_dispatch_backlog', 'SELECT count(*) AS pending FROM avatar_dispatch_events')
_ROUTE_HISTOGRAMS = StatementSpec('monitor_route_histograms', """
    SELECT metrics -> %s::text -> %s::text AS sample FROM ops_metric_minutes
    WHERE minute >= %s AND minute < %s
""")


async def take_dispatch_batch(connection):
    cursor = await connection.execute(_TAKE_DISPATCH.sql, prepare=_TAKE_DISPATCH.prepare)
    return [payload for _, payload in sorted(await cursor.fetchall())]


class OpsRepository:
    def __init__(self, database, *, queue_readers=()):
        self.database = database
        self.queue_readers = queue_readers

    @contextmanager
    def _monitoring_transaction(self):
        pool = self.database.service_pool or self.database.pool
        with pool.connection(timeout=.75) as connection:
            db = PostgresSession(connection)
            db.execute(_MONITOR_TIMEOUT)
            yield db

    def rollup_metrics(self, rows, minute, restore):
        from psycopg.types.json import Jsonb
        from avatar.core.http_metrics import HISTORY_MINUTES, ROUTE_HISTOGRAMS

        oldest = minute - HISTORY_MINUTES
        with self._monitoring_transaction() as db:
            history = db.query_all(_METRIC_HISTORY, (ROUTE_HISTOGRAMS, oldest)) if restore else ()
            if rows:
                db.executemany(_METRIC_SAVE, [(key, Jsonb(metrics)) for key, metrics in rows])
                db.execute(_METRIC_PRUNE, (oldest,))
        return [(row['minute'], row['values']) for row in history]

    def postgres_status(self):
        pool_stats = self.database.pool.get_stats()
        pool = {key: pool_stats.get(key, 0) for key in
                ('pool_size', 'pool_available', 'requests_waiting', 'requests_queued', 'requests_errors')}
        try:
            with self._monitoring_transaction() as db:
                stats = db.query_one(_DATABASE_ACTIVITY)
                waiting = db.query_one(_LOCK_WAITS)['waiting']
                pending = db.query_one(_DISPATCH_BACKLOG)['pending']
                queues = {}
                for read_depth in self.queue_readers:
                    queues.update(read_depth(db))
            return ({'state': 'ready', 'pool': pool, 'connections': stats['numbackends'],
                     'commits': stats['xact_commit'], 'rollbacks': stats['xact_rollback'],
                     'deadlocks': stats['deadlocks'], 'lock_waits': waiting}, queues, pending)
        except (psycopg.Error, OSError):
            return ({'state': 'unavailable', 'pool': pool}, None, None)

    def route_histograms(self, lower, upper, route):
        from avatar.core.http_metrics import ROUTE_HISTOGRAMS

        with self._monitoring_transaction() as db:
            rows = db.query_all(_ROUTE_HISTOGRAMS, (ROUTE_HISTOGRAMS, route, lower, upper))
        return [row['sample'] for row in rows if row['sample'] is not None]

    def setting(self, key: str) -> str | None:
        from avatar.contracts.db import ServiceScope

        with self.database.read(ServiceScope('Read platform settings')) as db:
            return self.setting_in(db, key)

    @staticmethod
    def setting_in(db, key: str) -> str | None:
        row = db.query_one(StatementSpec('get_system_setting', 'SELECT value FROM system_settings WHERE key=%s'), (key,))
        return row['value'] if row else None

    def settings(self, keys):
        from avatar.contracts.db import ServiceScope

        with self.database.read(ServiceScope('Read platform settings')) as db:
            return self.settings_in(db, keys)

    @staticmethod
    def settings_in(db, keys):
        spec = StatementSpec('get_system_settings', 'SELECT key,value FROM system_settings WHERE key=ANY(%s::text[])')
        return db.query_all(spec, (list(keys),))

    def save_setting(self, key: str, value: str):
        from avatar.contracts.db import ServiceScope

        with self.database.write(ServiceScope('Update platform settings'), advisory_lock_key='setting:' + key) as db:
            self.save_setting_in(db, key, value)

    @staticmethod
    def save_setting_in(db, key: str, value: str):
        spec = StatementSpec('save_system_setting', """
            INSERT INTO system_settings (key,value) VALUES (%s,%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """)
        db.execute(spec, (key, value))

    @staticmethod
    def save_settings_in(db, values):
        spec = StatementSpec('save_system_settings', """
            INSERT INTO system_settings (key,value) VALUES (%s,%s)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """)
        db.executemany(spec, sorted(values.items()))

    def resource_policy(self):
        from avatar.core.resource_budget import ResourcePolicy

        value = self.setting('rag_resource_policy')
        return ResourcePolicy.model_validate_json(value) if value else None


class PlatformCertificateRepository:
    """Renewal bookkeeping for the existing system identity."""

    key = 'platform_certificate_renewal'

    def __init__(self, database):
        self.database = database

    @classmethod
    def job(cls, db):
        import json

        value = OpsRepository.setting_in(db, cls.key)
        return json.loads(value) if value else {}

    @classmethod
    def save(cls, db, job):
        OpsRepository.save_setting_in(db, cls.key, dump(job))

    def read(self):
        from avatar.contracts.db import ServiceScope

        with self.database.read(ServiceScope('Read platform certificate renewal status')) as db:
            return self.job(db)

    def transaction(self, reason):
        from avatar.contracts.db import ServiceScope

        return self.database.write(ServiceScope(reason), advisory_lock_key='setting:' + self.key)
