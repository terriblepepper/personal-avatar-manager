"""Execute explicit repository statements on one PostgreSQL transaction."""
from psycopg.rows import dict_row

from avatar.contracts.db import StatementSpec
from avatar.core.performance import measure


class PostgresSession:
    def __init__(self, connection, *, audit=None):
        self.connection = connection
        self.audit = audit

    def record_audit_event(self, user_id, actor, action, detail, *, actor_id=None):
        if self.audit is None:
            raise RuntimeError("Database audit recorder is not configured")
        self.audit(self, user_id, actor, action, detail, actor_id=actor_id)

    def query_one(self, spec: StatementSpec, params=()):
        with measure('db_sql'), self.connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(spec.sql, params, prepare=spec.prepare).fetchone()

    def query_all(self, spec: StatementSpec, params=()):
        with measure('db_sql'), self.connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(spec.sql, params, prepare=spec.prepare).fetchall()

    def execute(self, spec: StatementSpec, params=()):
        with measure('db_sql'), self.connection.cursor() as cursor:
            return cursor.execute(spec.sql, params, prepare=spec.prepare).rowcount

    def executemany(self, spec: StatementSpec, rows):
        if not rows:
            return 0
        with measure('db_sql'), self.connection.cursor() as cursor:
            if spec.prepare:
                cursor.executemany(spec.sql, rows)
                return cursor.rowcount
            return sum(cursor.execute(spec.sql, row, prepare=False).rowcount for row in rows)
