"""Allow direct legacy SQL in isolated PostgreSQL pytest fixtures."""
import re
from contextlib import contextmanager

import psycopg
from psycopg.conninfo import conninfo_to_dict

from avatar.contracts.db import StatementSpec
from avatar.core.database_access import database_access
from avatar.core.db_session import PostgresSession
from avatar.core.postgres import WRITE_LOCK, lock_schema_transaction, set_database_user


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
        parts[i] = part
    # Psycopg's param parser also sees percent signs in literal strings.
    for i in range(1, len(parts), 2):
        parts[i] = parts[i].replace('%', '%%')
    return ''.join(parts)


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor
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



def _fixture_params(values):
    return tuple(int(value) if isinstance(value, bool) else value for value in values)


class FixtureSession(PostgresSession):
    @property
    def raw(self):
        return self.connection

    def execute(self, spec, params=()):
        if isinstance(spec, StatementSpec):
            return super().execute(spec, params)
        return Cursor(self.raw.execute(_translate(spec), _fixture_params(params), prepare=False))

    def executemany(self, spec, rows):
        if isinstance(spec, StatementSpec):
            return super().executemany(spec, rows)
        with self.raw.cursor() as cursor:
            cursor.executemany(_translate(spec), map(_fixture_params, rows))


@contextmanager
def connect_fixture(database, write=False, *, account_scope=None):
    from tests.support import OWNED, ROLE_OWNERS, test_dsn

    _, test_database = test_dsn()
    user_id, privileged = database_access()
    pool = database.service_pool if privileged and database.service_pool else database.pool
    schema = conninfo_to_dict(pool.conninfo).get('application_name', '')
    if not any(conninfo_to_dict(url).get('application_name') == schema for url in OWNED):
        raise RuntimeError('Fixture SQL requires a PostgreSQL schema owned by this test process')
    # Direct test SQL prepares or inspects fixtures; production read/write never use this owner connection.
    owner_url = ROLE_OWNERS.get(pool.conninfo)
    with (psycopg.connect(owner_url) if owner_url else pool.connection()) as raw:
        if raw.execute('SELECT current_database(),current_schema()').fetchone() != (test_database, schema):
            raise RuntimeError('Fixture SQL connected to an unexpected database or schema')
        if database.service_pool:
            set_database_user(raw, user_id)
        if write:
            lock_schema_transaction(raw, WRITE_LOCK, account_scope=account_scope,
                                    dispatch=database.dispatch_enabled)
        yield FixtureSession(raw, audit=database.audit)
