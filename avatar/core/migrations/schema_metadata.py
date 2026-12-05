"""Keep schema state and account key material behind separate, narrowly granted views."""

from psycopg import sql

from avatar.core.schema.performance import first_migration


METADATA = 'avatar_schema_metadata'
RECOVERY_STAMP = 'avatar_mark_peer_recovery(text)'
READ_ONLY = ('avatar_schema_version', 'data_migrations', 'avatar_rls_configuration')
_LAYOUTS = {
    'avatar_schema_version': ('version', 'schema_version'),
    'data_migrations': ('name applied_at', 'migration_name applied_at'),
    'avatar_rls_configuration': ('singleton revision runtime_role service_role', 'rls_singleton revision runtime_role service_role'),
    'avatar_account_key_seed': ('singleton secret', 'seed_singleton seed_secret'),
}


def _view(connection, name):
    columns, fields = (item.split() for item in _LAYOUTS[name])
    projection = ','.join(f'{field} AS {column}' for column, field in zip(columns,fields))
    writer = 'avatar_meta_write_' + name
    connection.execute(f"""
        CREATE VIEW {writer} WITH (security_barrier=true) AS
            SELECT {projection},kind FROM {METADATA} WHERE kind='{name}' WITH LOCAL CHECK OPTION;
        ALTER VIEW {writer} ALTER COLUMN kind SET DEFAULT '{name}';
        CREATE VIEW {name} WITH (security_barrier=true) AS SELECT {','.join(columns)} FROM {writer}
    """)
    if name in ('avatar_rls_configuration','avatar_account_key_seed'):
        connection.execute(f'ALTER VIEW {writer} ALTER COLUMN singleton SET DEFAULT true')
    if name == 'avatar_account_key_seed':
        connection.execute(f'ALTER VIEW {writer} ALTER COLUMN secret SET DEFAULT gen_random_uuid()')


def create_rls_configuration_view(connection):
    if connection.execute("SELECT to_regclass('avatar_rls_configuration')").fetchone()[0] is None:
        _view(connection, 'avatar_rls_configuration')


def drop_rls_configuration_view(connection):
    connection.execute("""
        DROP VIEW avatar_rls_configuration,avatar_meta_write_avatar_rls_configuration;
        DELETE FROM avatar_schema_metadata WHERE kind='avatar_rls_configuration'
    """)


def migrate_schema_metadata(connection):
    if not first_migration(connection, 'restricted-system-metadata-v1'):
        return
    tables = [name for name in _LAYOUTS
              if connection.execute('SELECT to_regclass(%s)',(name,)).fetchone()[0] is not None]
    connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(sql.SQL(',').join(map(sql.Identifier,tables))))
    connection.execute(f"""
        CREATE TABLE {METADATA} (
            kind text NOT NULL,
            schema_version bigint UNIQUE,
            migration_name text UNIQUE, applied_at text,
            rls_singleton boolean UNIQUE, revision integer, runtime_role name, service_role name,
            seed_singleton boolean UNIQUE, seed_secret uuid,
            CHECK ((kind='avatar_schema_version' AND schema_version IS NOT NULL AND num_nonnulls(migration_name,
                        applied_at,rls_singleton,revision,runtime_role,service_role,seed_singleton,seed_secret)=0)
                OR (kind='data_migrations' AND migration_name IS NOT NULL AND applied_at IS NOT NULL
                        AND num_nonnulls(schema_version,rls_singleton,revision,runtime_role,service_role,seed_singleton,seed_secret)=0)
                OR (kind='avatar_rls_configuration' AND rls_singleton IS NOT DISTINCT FROM true
                        AND revision IS NOT NULL AND revision IN (1,2) AND runtime_role IS NOT NULL AND service_role IS NOT NULL
                        AND num_nonnulls(schema_version,migration_name,applied_at,seed_singleton,seed_secret)=0)
                OR (kind='avatar_account_key_seed' AND seed_singleton IS NOT DISTINCT FROM true AND seed_secret IS NOT NULL
                        AND num_nonnulls(schema_version,migration_name,applied_at,rls_singleton,revision,runtime_role,service_role)=0))
        );
        ALTER TABLE {METADATA} ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON {METADATA} FROM PUBLIC
    """)
    for name in tables:
        columns, fields = (','.join(item.split()) for item in _LAYOUTS[name])
        previous = f'SELECT {columns} FROM {name}'
        copied = f"SELECT {fields} FROM {METADATA} WHERE kind='{name}'"
        connection.execute(f"INSERT INTO {METADATA}(kind,{fields}) SELECT '{name}',{columns} FROM {name}")
        if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
            raise RuntimeError(f'Schema metadata copy did not match {name}')
        connection.execute(f'DROP TABLE {name}')
        _view(connection, name)
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_mark_peer_recovery(stamp text) RETURNS boolean
        LANGUAGE sql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            WITH inserted AS (
                INSERT INTO data_migrations(name,applied_at)
                VALUES ('peer-structured-terminal-recovery-v1',stamp) ON CONFLICT DO NOTHING RETURNING name
            ) SELECT EXISTS(SELECT FROM inserted)
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION ' + RECOVERY_STAMP + ' FROM PUBLIC')
