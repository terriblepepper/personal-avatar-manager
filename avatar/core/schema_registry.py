"""Install versioned domain schemas in a single transaction."""

from dataclasses import dataclass

from psycopg import sql


SCHEMA_VERSION = 19


@dataclass(frozen=True, slots=True)
class SchemaDefinition:
    table_names: tuple[str, ...]
    tables: tuple[str, ...]
    partitions: tuple[tuple[str, int], ...] = ()
    indexes: tuple[str, ...] = ()
    foreign_keys: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()
    integrity: tuple[str, ...] = ()
    immutable_owners: tuple[str, ...] = ()


class SchemaRegistry:
    def __init__(self, *definitions: SchemaDefinition):
        self.definitions = definitions

    @staticmethod
    def namespace(connection):
        name, = connection.execute('SELECT current_schema()').fetchone()
        return sql.Identifier(name)

    @staticmethod
    def install_objects(connection, *statements):
        """Install static DDL emitted by the registered domain schemas."""
        for statement in statements:
            text = statement.as_string(connection) if isinstance(statement, sql.Composable) else statement
            command = text.lstrip().split(maxsplit=1)[0].upper()
            if command not in ('CREATE', 'ALTER', 'REVOKE', 'GRANT', 'DROP'):
                raise ValueError('Schema objects require a DDL statement')
            connection.execute(statement)

    @property
    def table_names(self):
        return tuple(name for definition in self.definitions for name in definition.table_names)

    def install(self, connection, *, foreign_keys=True):
        """Create the physical schema before importing data or granting application access."""
        with connection.transaction():
            self._install(connection, foreign_keys=foreign_keys)

    def _install(self, connection, *, foreign_keys):
        if self._has_version(connection):
            self.verify(connection)
            return

        for phase in ('setup', 'tables'):
            for definition in self.definitions:
                for statement in getattr(definition, phase):
                    connection.execute(statement)

        for definition in self.definitions:
            for table, count in definition.partitions:
                parent = sql.Identifier(table)
                for remainder in range(count):
                    partition = sql.Identifier(f'{table}_p{remainder:02d}')
                    connection.execute(sql.SQL(
                        'CREATE TABLE {} PARTITION OF {} FOR VALUES WITH (MODULUS {}, REMAINDER {})'
                    ).format(partition, parent, sql.Literal(count), sql.Literal(remainder)))

        for definition in self.definitions:
            for statement in definition.indexes:
                connection.execute(statement)
        if foreign_keys:
            self.install_foreign_keys(connection)

        connection.execute('CREATE TABLE avatar_schema_version (version BIGINT PRIMARY KEY)')
        connection.execute('INSERT INTO avatar_schema_version VALUES (%s)', (SCHEMA_VERSION,))
        connection.execute('''CREATE TABLE data_migrations (
            name TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )''')

    def install_foreign_keys(self, connection):
        for definition in self.definitions:
            for statement in definition.foreign_keys:
                connection.execute(statement)

        self._install_integrity(connection)

    @staticmethod
    def _has_version(connection):
        return connection.execute("""
            SELECT EXISTS (
                SELECT FROM pg_class
                WHERE relnamespace=current_schema()::regnamespace AND relname='avatar_schema_version'
            )
        """).fetchone()[0]

    def verify(self, connection):
        """Check the active layout without executing DDL."""
        if not self._has_version(connection):
            raise RuntimeError('Database schema has not been initialized')
        versions = connection.execute("SELECT version FROM avatar_schema_version ORDER BY version").fetchall()
        if versions != [(SCHEMA_VERSION,)]:
            raise RuntimeError(f'Expected database schema version {SCHEMA_VERSION}, found {versions}')
        physical = {
            name for name, in connection.execute("""
                SELECT relname FROM pg_class
                WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('p','r') AND NOT relispartition
            """)
        }
        missing = sorted(set(self.table_names) - physical)
        if missing:
            raise RuntimeError('Missing database relations: ' + ', '.join(missing))

        expected = {
            table: count for definition in self.definitions for table, count in definition.partitions
        }
        if expected:
            found = dict(connection.execute("""
                SELECT rel.relname, count(inh.inhrelid)
                FROM pg_partitioned_table partitions JOIN pg_class rel ON rel.oid=partitions.partrelid
                JOIN pg_inherits inh ON inh.inhparent=rel.oid
                WHERE rel.relnamespace=current_schema()::regnamespace
                    AND rel.relname=ANY(%s) AND partitions.partstrat='h'
                GROUP BY rel.relname
            """, (list(expected),)))
            if found != expected:
                raise RuntimeError(f'Unexpected partition layout: {found}')

    def _install_integrity(self, connection):
        schema, path = connection.execute(
            "SELECT current_schema(), current_setting('search_path')"
        ).fetchone()
        connection.execute(sql.SQL('SET LOCAL search_path TO {}, pg_temp').format(sql.Identifier(schema)))
        immutable_owners = tuple(
            name for definition in self.definitions for name in definition.immutable_owners
        )
        if immutable_owners:
            connection.execute("""
                CREATE FUNCTION enforce_immutable_owner() RETURNS trigger
                LANGUAGE plpgsql SET search_path FROM CURRENT AS $body$
                BEGIN
                    IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
                        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Record owner is immutable';
                    END IF;
                    RETURN NEW;
                END
                $body$
            """)
            connection.execute('REVOKE EXECUTE ON FUNCTION enforce_immutable_owner() FROM PUBLIC')
            for name in immutable_owners:
                connection.execute(sql.SQL("""
                    CREATE TRIGGER immutable_owner BEFORE UPDATE OF user_id ON {}
                    FOR EACH ROW EXECUTE FUNCTION enforce_immutable_owner()
                """).format(sql.Identifier(name)))
        for definition in self.definitions:
            for statement in definition.integrity:
                connection.execute(statement)
        connection.execute("SELECT set_config('search_path', %s, true)", (path,))


class SchemaProjectionPlan:
    """Collect projection DDL while allowing server-dependent catalog lookups."""

    def __init__(self, connection):
        self.connection = connection
        self.adapters = connection.adapters
        self.statements = []

    def execute(self, statement):
        text = statement.as_string(self.connection) if isinstance(statement, sql.Composable) else statement
        if text.lstrip().upper().startswith('SELECT '):
            return self.connection.execute(statement)
        self.statements.append(text)

    def install(self):
        SchemaRegistry.install_objects(self.connection, *self.statements)
