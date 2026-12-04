"""Migrate scoped EverOS queues, vectors and archives into user partitions."""

from psycopg import sql

from avatar.core.migrations import everos_record_types as everos
from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import PARENT, _copy_records, _shape_constraint
from avatar.core.schema.performance import first_migration

DDL = (
    """CREATE TABLE IF NOT EXISTS everos_queue(
      owner_hash TEXT NOT NULL,index_signature TEXT NOT NULL,project_id TEXT NOT NULL,
      md_path TEXT NOT NULL,kind TEXT NOT NULL,change_type TEXT NOT NULL DEFAULT 'modified',
      lsn BIGINT NOT NULL DEFAULT 0,mtime DOUBLE PRECISION NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',retryable BOOLEAN,retry_count INTEGER NOT NULL DEFAULT 0,
      error TEXT NOT NULL DEFAULT '',first_seen_at TEXT NOT NULL DEFAULT '',
      last_changed_at TEXT NOT NULL DEFAULT '',last_attempt_at TEXT,lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
      updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
      PRIMARY KEY(owner_hash,index_signature,project_id,md_path))""",
    "ALTER TABLE everos_queue ADD COLUMN IF NOT EXISTS first_seen_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_queue ADD COLUMN IF NOT EXISTS last_changed_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_queue ADD COLUMN IF NOT EXISTS last_attempt_at TEXT",
    """CREATE INDEX IF NOT EXISTS everos_queue_pending
      ON everos_queue(owner_hash,index_signature,project_id,status,mtime,md_path)""",
    """CREATE TABLE IF NOT EXISTS everos_vectors(
      owner_hash TEXT NOT NULL,index_signature TEXT NOT NULL,project_id TEXT NOT NULL,
      kind TEXT NOT NULL,record_id TEXT NOT NULL,entry_id TEXT NOT NULL DEFAULT '',
      md_path TEXT NOT NULL DEFAULT '',content_sha256 TEXT NOT NULL DEFAULT '',
      group_name TEXT NOT NULL DEFAULT '',title TEXT NOT NULL DEFAULT '',
      summary TEXT NOT NULL DEFAULT '',content TEXT NOT NULL,tokens TEXT NOT NULL DEFAULT '',
      metadata JSONB NOT NULL DEFAULT '{}'::jsonb,embedding REAL[],
      subject_embedding REAL[],updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
      PRIMARY KEY(owner_hash,index_signature,project_id,record_id))""",
    """CREATE INDEX IF NOT EXISTS everos_vectors_scope
      ON everos_vectors(owner_hash,index_signature,project_id,kind,md_path)""",
    """CREATE TABLE IF NOT EXISTS everos_archive_rows(
      owner_hash TEXT NOT NULL,index_signature TEXT NOT NULL,source_table TEXT NOT NULL,
      source_row_id TEXT NOT NULL,row_data JSONB NOT NULL,source_schema TEXT NOT NULL DEFAULT '',
      digest TEXT NOT NULL DEFAULT '',PRIMARY KEY(owner_hash,index_signature,source_table,source_row_id))""",
    """CREATE TABLE IF NOT EXISTS everos_archive_blobs(
      owner_hash TEXT NOT NULL,index_signature TEXT NOT NULL,kind TEXT NOT NULL,
      record_id TEXT NOT NULL,media_type TEXT NOT NULL DEFAULT 'application/octet-stream',
      payload BYTEA NOT NULL,digest TEXT NOT NULL DEFAULT '',
      PRIMARY KEY(owner_hash,index_signature,kind,record_id))""",
    """CREATE TABLE IF NOT EXISTS everos_vector_stage(
      owner_hash TEXT NOT NULL,index_signature TEXT NOT NULL,project_id TEXT NOT NULL,
      generation TEXT NOT NULL,kind TEXT NOT NULL,record_id TEXT NOT NULL,
      entry_id TEXT NOT NULL DEFAULT '',md_path TEXT NOT NULL DEFAULT '',
      content_sha256 TEXT NOT NULL DEFAULT '',group_name TEXT NOT NULL DEFAULT '',
      title TEXT NOT NULL DEFAULT '',summary TEXT NOT NULL DEFAULT '',content TEXT NOT NULL,
      tokens TEXT NOT NULL DEFAULT '',metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
      embedding REAL[],subject_embedding REAL[],
      PRIMARY KEY(owner_hash,index_signature,project_id,generation,record_id))""",
)

MIGRATIONS = (
    "ALTER TABLE everos_vectors ADD COLUMN IF NOT EXISTS entry_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vectors ADD COLUMN IF NOT EXISTS md_path TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vectors ADD COLUMN IF NOT EXISTS content_sha256 TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vectors ADD COLUMN IF NOT EXISTS subject_embedding REAL[]",
    "ALTER TABLE everos_vectors ADD COLUMN IF NOT EXISTS tokens TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vectors ALTER COLUMN embedding DROP NOT NULL",
    "CREATE INDEX IF NOT EXISTS everos_vectors_keyword ON everos_vectors USING gin (to_tsvector('simple',tokens))",
    "ALTER TABLE everos_vector_stage ADD COLUMN IF NOT EXISTS entry_id TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vector_stage ADD COLUMN IF NOT EXISTS md_path TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vector_stage ADD COLUMN IF NOT EXISTS content_sha256 TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vector_stage ADD COLUMN IF NOT EXISTS subject_embedding REAL[]",
    "ALTER TABLE everos_vector_stage ADD COLUMN IF NOT EXISTS tokens TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE everos_vector_stage ALTER COLUMN embedding DROP NOT NULL",
)


def everos_records_migrated(connection):
    return connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (everos.MIGRATION,)).fetchone() is not None


def _install_owner_lookup(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_everos_owner(hash text) RETURNS text
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        DECLARE owner_id text := nullif(current_setting('avatar.user_id',true),'');
        BEGIN
            IF avatar_wire_service_access() THEN
                SELECT id INTO STRICT owner_id FROM {IDENTITY_INDEX}
                    WHERE encode(sha256(convert_to(id,'UTF8')),'hex')=hash;
            ELSIF owner_id IS NULL OR encode(sha256(convert_to(owner_id,'UTF8')),'hex') IS DISTINCT FROM hash THEN
                RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='EverOS record owner mismatch';
            END IF;
            RETURN owner_id;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_everos_owner(text) FROM PUBLIC')


def _install_views(connection, table, fields, defaults):
    columns = ','.join(f'{name} AS {everos.COLUMN_NAMES[name]}' for name in fields)
    write_view = WRITE_VIEW_PREFIX + table
    for view, fields in ((table, columns), (write_view, f'{columns},user_id,record_kind,id')):
        connection.execute(f"""CREATE VIEW {view} WITH (security_invoker=true) AS
            SELECT {fields} FROM {PARENT} WHERE record_kind='{table}' WITH LOCAL CHECK OPTION""")
    for column, default in (*defaults, ('id', "nextval('avatar_user_record_id_seq')"), ('record_kind', repr(table))):
        connection.execute(sql.SQL('ALTER VIEW {} ALTER COLUMN {} SET DEFAULT {}').format(
            sql.Identifier(write_view), sql.Identifier(column), sql.SQL(default)))


def _install_indexes(connection):
    for table, key in everos.KEYS.items():
        columns = ','.join('everos_' + name for name in key.split(','))
        connection.execute(f"""CREATE UNIQUE INDEX {table}_key ON {PARENT}(user_id,{columns})
            WHERE record_kind='{table}'""")
    for name, table, columns in (
        ('everos_queue_pending', 'everos_queue',
         'everos_owner_hash,everos_index_signature,everos_project_id,everos_status,everos_mtime,everos_md_path'),
        ('everos_vectors_scope', 'everos_vectors',
         'everos_owner_hash,everos_index_signature,everos_project_id,everos_kind,everos_md_path'),
        ('everos_vectors_keyword', 'everos_vectors', "to_tsvector('simple',everos_tokens)"),
    ):
        method = 'USING gin' if name == 'everos_vectors_keyword' else ''
        connection.execute(f"CREATE INDEX {name} ON {PARENT} {method} ({columns}) WHERE record_kind='{table}'")


def install_everos_records(connection):
    if everos_records_migrated(connection):
        return
    for statement in (*DDL, *MIGRATIONS):
        connection.execute(statement)
    if not first_migration(connection, everos.MIGRATION):
        return

    connection.execute(f"LOCK TABLE {PARENT},{','.join(everos.RECORDS)} IN ACCESS EXCLUSIVE MODE")
    _install_owner_lookup(connection)
    columns = ','.join(f'ADD COLUMN {field} {kind}' for field, kind in everos.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True,
                              auth_records=True, aip_records=True, everos_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    for table, (_, layout, _, _) in everos.RECORDS.items():
        fields = tuple(layout.split())
        source = sql.SQL(f'SELECT avatar_everos_owner(old.owner_hash),{{}} FROM {table} old')
        _copy_records(connection, table, None, fields, None, source=source)
        legacy = connection.execute("""SELECT a.attname,pg_get_expr(d.adbin,d.adrelid)
            FROM pg_attribute a LEFT JOIN pg_attrdef d ON a.attrelid=d.adrelid AND a.attnum=d.adnum
            WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""", (table,)).fetchall()
        ordered = tuple('everos_' + column for column, _ in legacy)
        if set(ordered) != set(fields):
            raise RuntimeError(f'Unexpected EverOS columns in {table}')
        defaults = [(column, default) for column, default in legacy if default is not None]
        connection.execute(f'DROP TABLE {table}')
        _install_views(connection, table, ordered, defaults)
    _install_indexes(connection)
