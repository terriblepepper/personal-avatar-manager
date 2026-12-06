"""PostgreSQL adapter for the application's existing DB-API usage."""
import os
import re
import sys
from functools import lru_cache, partial
from itertools import chain
from time import perf_counter
from contextlib import contextmanager

from psycopg import sql as psql
from psycopg_pool import ConnectionPool

from avatar.core.database_access import database_access
from avatar.core.migrations.key_directory import MIGRATION as SYSTEM_STORAGE_MIGRATION
from avatar.core.performance import measure, record_duration
from avatar.core.postgres_schema import install_core_schema
from avatar.core.row_security import verify_row_security


WRITE_LOCK = 1096172626
SCHEMA_LOCK = 1096172627
ACCOUNT_WRITE_LOCK = 1096172628


def set_database_user(raw, user_id):
    # SET LOCAL leaves read-only/repeatable-read callers free to set transaction isolation.
    raw.execute(psql.SQL('SET LOCAL avatar.user_id TO {}').format(psql.Literal(user_id or '')))


def lock_schema_transaction(raw, domain, *, account_scope=None, dispatch=None):
    # Acquire the legacy barrier, schema barrier and account lock in the same order across writers.
    legacy = "SELECT pg_advisory_xact_lock_shared(%s::bigint)"
    if dispatch is not None:
        mode = 'on' if dispatch else 'detect'
        legacy += f", set_config('avatar.dispatch_enabled','{mode}',true)"
    if account_scope is None:
        raw.execute(f"""WITH legacy AS MATERIALIZED ({legacy})
            SELECT pg_advisory_xact_lock(%s::integer,hashtext(current_schema())) FROM legacy""",
            (domain, domain))
        return
    raw.execute(f"""WITH legacy AS MATERIALIZED ({legacy}), barrier AS MATERIALIZED (
            SELECT pg_advisory_xact_lock_shared(%s::integer,hashtext(current_schema())) FROM legacy)
        SELECT pg_advisory_xact_lock(%s::integer,hashtext(current_schema() || ':' || %s::text)) FROM barrier""",
        (domain, domain, ACCOUNT_WRITE_LOCK, account_scope))


class Row:
    __slots__ = ("_names", "_indexes", "_values")

    def __init__(self, names, indexes, values):
        self._indexes = indexes
        self._names = names
        self._values = values

    def keys(self):
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._indexes[key]
            except KeyError:
                raise ValueError(f"{key!r} is not in list") from None
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def _tokens(sql):
    # Keep placeholders and identifiers inside quoted strings and comments untouched.
    return re.split(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/)", sql)


def _translate(sql):
    parts = _tokens(sql)
    for i in range(0, len(parts), 2):
        part = parts[i].replace('%', '%%').replace('?', '%s')
        part = re.sub(r'\bauthorization\b', '"authorization"', part, flags=re.I)
        parts[i] = part
    # Psycopg's param parser also sees percent signs in literal strings.
    for i in range(1, len(parts), 2):
        parts[i] = parts[i].replace('%', '%%')
    return ''.join(parts)


class Cursor:
    def __init__(self, cursor, lastrowid=None):
        self.cursor = cursor
        self.lastrowid = lastrowid
        self.rowcount = cursor.rowcount
        self.names = [column.name for column in cursor.description or ()]
        self.indexes = {}
        for index, name in enumerate(self.names):
            self.indexes.setdefault(name, index)

    def _row(self, values):
        if values is None:
            return None
        return Row(self.names, self.indexes, values)

    def fetchone(self):
        return self._row(self.cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self.cursor.fetchall()]

    def __iter__(self):
        return (self._row(row) for row in self.cursor)


def _compile_sql(metadata, sql):
    original = sql
    match = re.match(r'\s*INSERT\s+(?:(OR\s+(IGNORE|REPLACE))\s+)?INTO\s+(\w+)\s*(\([^)]*\))?', sql, re.I)
    identity = None
    if match:
        mode, table = match.group(2), match.group(3).lower()
        columns, pk, identity = metadata.get(table, ([], [], None))
        if match.group(4):
            inserted = [x.strip().strip('"') for x in match.group(4)[1:-1].split(',')]
        else:
            inserted = columns
        if mode:
            sql = re.sub(r'\bINSERT\s+OR\s+(?:IGNORE|REPLACE)\b', 'INSERT', sql, count=1, flags=re.I)
            if mode.upper() == 'IGNORE':
                sql += ' ON CONFLICT DO NOTHING'
            elif pk:
                updates = [c for c in inserted if c not in pk]
                sql += ' ON CONFLICT (' + ','.join('"'+c+'"' for c in pk) + ') DO UPDATE SET ' + ','.join('"'+c+'"=EXCLUDED."'+c+'"' for c in updates) if updates else ' ON CONFLICT DO NOTHING'
            else:
                raise ValueError('No primary key for INSERT OR REPLACE: ' + table)
        if re.search(r'\bRETURNING\b', sql, re.I):
            identity = None
        elif identity:
            sql += ' RETURNING "' + identity + '"'
    sql = re.sub(r"\bIS\s+NOT\s+(?=')", 'IS DISTINCT FROM ', sql, flags=re.I)
    sql = re.sub(r'\?\s+IS\s+NULL', '?::text IS NULL', sql, flags=re.I)
    translated = _translate(sql)
    bulk_write = bool(match or re.match(r'\s*(UPDATE|DELETE)\b', original, re.I))
    bulk_write = bulk_write and not identity and not re.search(r'\bRETURNING\b', sql, re.I)
    return translated, identity, bulk_write


def _params(values):
    return tuple(int(value) if isinstance(value, bool) else value for value in values)


class Connection:
    def __init__(self, raw, metadata, compile_static=None):
        self.raw = raw
        self.metadata = metadata
        self.compile_static = compile_static

    def bind_new_account(self, user_id):
        set_database_user(self.raw, user_id)

    def _plan(self, sql, constants):
        # Source literals may be cached; runtime-built SQL and its literals stay request-local.
        static = len(sql) <= 8192 and sql in constants
        if static and self.compile_static is not None:
            return self.compile_static(sql), True
        return _compile_sql(self.metadata, sql), static

    def _execute(self, plan, params, static, *, prepare=None):
        translated, identity, _ = plan
        if prepare is None and not static:
            prepare = False
        with measure('db_sql'):
            cur = self.raw.execute(translated, _params(params), prepare=prepare)
        lastrowid = None
        if identity:
            returned = cur.fetchone()
            lastrowid = returned[0] if returned else None
        return Cursor(cur, lastrowid)

    def execute(self, sql, params=(), *, prepare=None):
        plan, static = self._plan(sql, sys._getframe(1).f_code.co_consts)
        return self._execute(plan, params, static, prepare=prepare)

    def executemany(self, sql, params):
        rows = iter(params)
        sentinel = object()
        first = next(rows, sentinel)
        if first is sentinel:
            return None
        plan, static = self._plan(sql, sys._getframe(1).f_code.co_consts)
        if not plan[2] or not static or not hasattr(self.raw, "cursor"):
            for values in chain((first,), rows):
                result = self._execute(plan, values, static)
            return result
        last = first
        def before_last():
            nonlocal last
            for row in rows:
                previous, last = last, row
                yield _params(previous)

        # The caller sees the final statement's cursor and rowcount, not the batch total.
        with measure('db_sql'), self.raw.cursor() as cursor:
            cursor.executemany(plan[0], before_last())
        return self._execute(plan, last, static)


class PostgresDatabase:
    def __init__(self, url, *, schema=install_core_schema, service_url=None):
        self.install_schema = schema
        self.pool = self._pool(url)
        self.service_pool = self._pool(service_url) if service_url else None
        self.metadata = {}
        self.dispatch_enabled = False
        self.compile_static = lru_cache(maxsize=512)(partial(_compile_sql, self.metadata))

    @staticmethod
    def _configure_pool_connection(raw):
        # Declarative partition pruning does not need to inspect wide row-shape checks.
        raw.execute('SET constraint_exclusion TO off')
        raw.commit()

    @staticmethod
    def _pool(url):
        return ConnectionPool(
            url, min_size=int(os.getenv('AVATAR_PG_POOL_MIN', '1')),
            max_size=int(os.getenv('AVATAR_PG_POOL_MAX', '10')),
            timeout=float(os.getenv('AVATAR_PG_POOL_TIMEOUT', '30')),
            configure=PostgresDatabase._configure_pool_connection, open=True,
        )

    @staticmethod
    def _has_root(raw):
        users = raw.execute("SELECT to_regclass(format('%I.users',current_schema()))").fetchone()[0]
        return users is not None and raw.execute('SELECT 1 FROM users WHERE is_root=1 LIMIT 1').fetchone() is not None

    def initialize(self, *, existing_data=False):
        with self.pool.connection() as raw:
            lock_schema_transaction(raw, SCHEMA_LOCK)
            lock_schema_transaction(raw, WRITE_LOCK)
            if existing_data and not self._has_root(raw):
                raise ValueError('数据目录已有账户或旧库，须先完成离线迁移并核对 DATABASE_URL')
            rls = raw.execute("SELECT to_regclass('avatar_rls_configuration')").fetchone()[0]
            if rls or self.service_pool:
                if not rls or not self.service_pool:
                    raise ValueError('RLS requires a migrated schema and both runtime and service database roles')
                roles = raw.execute('SELECT runtime_role::text, service_role::text FROM avatar_rls_configuration').fetchone()
                identity_query = ('SELECT session_user::text,current_database(),current_schema(),'
                                  'inet_server_addr(),inet_server_port()')
                role, *location = raw.execute(identity_query).fetchone()
                with self.service_pool.connection() as service:
                    service_role, *service_location = service.execute(identity_query).fetchone()
                    if (role, service_role) != roles or location != service_location:
                        raise ValueError('Unexpected RLS database role or schema')
                    if not service.execute(
                        'SELECT 1 FROM data_migrations WHERE name=%s', (SYSTEM_STORAGE_MIGRATION,),
                    ).fetchone():
                        raise ValueError('Run the system record and key directory migrations before starting the application')
                    verify_row_security(service, *roles)
            else:
                self.install_schema(raw)
            self._load_metadata(raw)

    def _load_metadata(self, raw):
        metadata = {}
        rows = raw.execute("""SELECT t.relname, a.attname,
                (a.attidentity<>'' OR pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'),
                coalesce(a.attnum=ANY((k.indkey::smallint[])[0:k.indnkeyatts-1]),false)
            FROM pg_class t JOIN pg_attribute a ON a.attrelid=t.oid
            LEFT JOIN pg_index k ON k.indrelid=t.oid AND k.indisprimary
            LEFT JOIN pg_attrdef d ON d.adrelid=t.oid AND d.adnum=a.attnum
            WHERE t.relnamespace=current_schema()::regnamespace AND t.relkind IN ('r','p','v','m','f')
              AND a.attnum>0 AND NOT a.attisdropped ORDER BY t.relname,a.attnum""").fetchall()
        for table, column, identity, primary in rows:
            cols, pk, generated = metadata.setdefault(table, ([], [], None))
            cols.append(column)
            if primary:
                pk.append(column)
            if identity and (primary or (table in ('audit_events','account_reviews','agent_dialogue_messages') and column=='id')):
                metadata[table] = (cols, pk, column)
        self.metadata = metadata
        self.compile_static = lru_cache(maxsize=512)(partial(_compile_sql, metadata))

    @contextmanager
    def connect(self, write=False, *, account_scope=None):
        started = perf_counter()
        user_id, service_access = database_access()
        pool = self.service_pool if service_access and self.service_pool else self.pool
        with pool.connection() as raw:
            record_duration('db_pool_acquire', perf_counter() - started)
            if self.service_pool:
                set_database_user(raw, user_id)
            if write:
                with measure('db_write_lock'):
                    lock_schema_transaction(raw, WRITE_LOCK, account_scope=account_scope,
                                            dispatch=self.dispatch_enabled)
            yield Connection(raw, self.metadata, self.compile_static)

    def close(self):
        self.pool.close()
        if self.service_pool:
            self.service_pool.close()
