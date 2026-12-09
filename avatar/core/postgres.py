"""Scoped PostgreSQL transactions and advisory locks."""
from time import perf_counter
from contextlib import contextmanager

from psycopg import sql as psql
from psycopg_pool import ConnectionPool

from avatar.contracts.db import AccountScope, DbScope, PairAccountScope, PublicReadScope, ServiceScope, StatementSpec
from avatar.core.database_access import database_access
from avatar.core.db_session import PostgresSession
from avatar.core.yaml_config import config_environment
from avatar.core.performance import measure, record_duration


WRITE_LOCK = 1096172626
SCHEMA_LOCK = 1096172627
ACCOUNT_WRITE_LOCK = 1096172628


def set_database_user(raw, user_id):
    # Account scopes bind the authorized DB actor, which may be a protocol target owner.
    # Transaction-local identity must never survive returning the connection to the pool.
    raw.execute(psql.SQL('SET LOCAL avatar.user_id TO {}').format(psql.Literal(user_id or '')))


def lock_schema_transaction(raw, domain, *, account_scope=None, dispatch=None, shared=False):
    # Match the installer and migration lock order before taking any account lock.
    legacy = "SELECT pg_advisory_xact_lock_shared(%s::bigint)"
    if dispatch is not None:
        mode = 'on' if dispatch else 'detect'
        legacy += f", set_config('avatar.dispatch_enabled','{mode}',true)"
    if account_scope is None:
        lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        raw.execute(f"""WITH legacy AS MATERIALIZED ({legacy})
            SELECT {lock}(%s::integer,hashtext(current_schema())) FROM legacy""",
            (domain, domain))
        return
    raw.execute(f"""WITH legacy AS MATERIALIZED ({legacy}), barrier AS MATERIALIZED (
            SELECT pg_advisory_xact_lock_shared(%s::integer,hashtext(current_schema())) FROM legacy)
        SELECT pg_advisory_xact_lock(%s::integer,hashtext(current_schema() || ':' || %s::text)) FROM barrier""",
        (domain, domain, ACCOUNT_WRITE_LOCK, account_scope))


class PostgresDatabase:
    def __init__(self, url, *, schema=None, service_url=None, verify_schema=None, existing_account=None, audit=None,
                 pool_min=None, pool_max=None, pool_timeout=None):
        self.install_schema = schema
        self.verify_schema = verify_schema
        self.existing_account = existing_account
        self.audit = audit
        pool = (pool_min, pool_max, pool_timeout)
        self.pool = self._pool(url, *pool)
        self.service_pool = self._pool(service_url, *pool) if service_url else None
        self.dispatch_enabled = False

    @staticmethod
    def _configure_pool_connection(raw):
        raw.execute('SET constraint_exclusion TO partition')
        raw.commit()

    @staticmethod
    def _pool(url, pool_min=None, pool_max=None, pool_timeout=None):
        env = config_environment()
        return ConnectionPool(
            url, min_size=int(env.get('AVATAR_PG_POOL_MIN', '1')) if pool_min is None else pool_min,
            max_size=int(env.get('AVATAR_PG_POOL_MAX', '10')) if pool_max is None else pool_max,
            timeout=float(env.get('AVATAR_PG_POOL_TIMEOUT', '30')) if pool_timeout is None else pool_timeout,
            configure=PostgresDatabase._configure_pool_connection, open=True,
        )

    def _require_existing_account(self, raw):
        if self.existing_account is None:
            raise ValueError('An existing account check was not configured')
        if not self.existing_account(raw):
            raise ValueError('数据目录已有账户或旧库，须先完成离线迁移并核对 DATABASE_URL')

    def initialize(self, *, existing_data=False):
        with self.pool.connection() as raw:
            lock_schema_transaction(raw, SCHEMA_LOCK)
            rls = raw.execute("SELECT to_regclass('avatar_rls_configuration')").fetchone()[0]
            lock_schema_transaction(raw, WRITE_LOCK, shared=bool(rls or self.service_pool))
            if rls or self.service_pool:
                if not rls or not self.service_pool or self.verify_schema is None:
                    raise ValueError('RLS requires a migrated schema and both runtime and service database roles')
                roles = raw.execute('SELECT runtime_role::text, service_role::text FROM avatar_rls_configuration').fetchone()
                location_sql = ('SELECT session_user::text,current_database(),current_schema(),'
                                'inet_server_addr(),inet_server_port()')
                role, *location = raw.execute(location_sql).fetchone()
                with self.service_pool.connection() as service:
                    service.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    service_role, *service_location = service.execute(location_sql).fetchone()
                    if (role, service_role) != roles or location != service_location:
                        raise ValueError('Unexpected RLS database role or schema')
                    self.verify_schema(service, *roles)
                    if existing_data:
                        self._require_existing_account(service)
            else:
                if existing_data:
                    self._require_existing_account(raw)
                if self.install_schema is None:
                    raise ValueError('PostgreSQL schema installer is required')
                self.install_schema(raw)

    def check_available(self):
        with self.pool.connection() as connection:
            PostgresSession(connection).query_one(StatementSpec('database_health', 'SELECT 1'))

    def read(self, scope: DbScope, *, repeatable_read=False):
        return self._scoped_transaction(scope, write=False, repeatable_read=repeatable_read)

    def write(self, scope: DbScope, *, advisory_lock_key=None):
        return self._scoped_transaction(scope, write=True, advisory_lock_key=advisory_lock_key)

    @contextmanager
    def _scoped_transaction(self, scope, *, write, repeatable_read=False, advisory_lock_key=None):
        user_id, _ = database_access()
        accounts = ()
        pool = self.pool
        if isinstance(scope, AccountScope):
            accounts = (scope.user_id,)
        elif isinstance(scope, PairAccountScope):
            accounts = tuple(dict.fromkeys((scope.first_user_id, scope.second_user_id)))
        elif isinstance(scope, ServiceScope):
            pool = self.service_pool or self.pool
            user_id = None
        elif isinstance(scope, PublicReadScope):
            if write:
                raise ValueError('Public scope cannot write')
            user_id = None
        else:
            raise TypeError('A database transaction requires a DbScope')
        if accounts and user_id not in accounts:
            raise PermissionError('Transaction scope does not contain the authenticated account')
        if advisory_lock_key is not None:
            if not isinstance(advisory_lock_key, str) or not advisory_lock_key.strip():
                raise ValueError('Advisory lock key must be a nonempty string')
            accounts = (*accounts, advisory_lock_key)

        started = perf_counter()
        with pool.connection() as raw:
            record_duration('db_pool_acquire', perf_counter() - started)
            if not write:
                raw.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'
                            if repeatable_read else 'SET TRANSACTION READ ONLY')
            set_database_user(raw, user_id)
            if isinstance(scope, ServiceScope):
                raw.execute("SELECT set_config('avatar.service_reason', %s, true)", (scope.reason,))
            if write:
                with measure('db_write_lock'):
                    lock_schema_transaction(raw, WRITE_LOCK, shared=True, dispatch=self.dispatch_enabled)
                    for key in sorted(set(accounts)):
                        raw.execute("""SELECT pg_advisory_xact_lock(
                            %s::integer,hashtext(current_schema() || ':' || %s::text))""",
                                    (ACCOUNT_WRITE_LOCK, key))
            yield PostgresSession(raw, audit=self.audit)

    def close(self):
        self.pool.close()
        if self.service_pool:
            self.service_pool.close()
