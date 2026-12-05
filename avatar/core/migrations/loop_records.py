"""Migrate checkpoint ledgers while retaining database-enforced scope and cascade rules."""

from psycopg import sql

from avatar.core.migrations import loop_record_types as loop
from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX
from avatar.core.migrations.aip_record_types import REGISTRY
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _copy_records, _shape_constraint
from avatar.core.schema.performance import first_migration


def loop_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (loop.MIGRATION,)).fetchone()
            is not None)


def _install_global_key(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_loop_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF NEW.loop_uuid=OLD.loop_uuid THEN RETURN NULL; END IF;
                DELETE FROM {KEY_TABLE} WHERE (record_kind,business_key,user_id,storage_id)=
                    (OLD.record_kind,OLD.loop_uuid::text,OLD.user_id,OLD.id);
            END IF;
            INSERT INTO {KEY_TABLE} (record_kind,business_key,user_id,storage_id)
                VALUES(NEW.record_kind,NEW.loop_uuid::text,NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_loop_key() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_register_loop_key AFTER INSERT OR UPDATE OF loop_uuid ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind='{loop.RUNS}') EXECUTE FUNCTION avatar_register_loop_key()""")


def _install_views(connection, schema):
    for table, (_, fields, defaults, _) in loop.RECORDS.items():
        mapped = {field: loop.COLUMN_NAMES[field] for field in fields.split()}
        if table == loop.RUNS:
            mapped = {'loop_uuid': 'id', 'user_id': 'owner', **{k: v for k, v in mapped.items() if k != 'loop_uuid'},
                      'loop_chat_id': 'chat_id', 'loop_dialogue_id': 'dialogue_id', 'loop_protocol_id': 'protocol_id'}
        projection = ','.join(f'{field} AS {name}' for field, name in mapped.items())
        owner_column = '' if table == loop.RUNS else ',user_id'
        writer = WRITE_VIEW_PREFIX + table
        connection.execute(f"""CREATE VIEW {writer} WITH (security_invoker=true) AS
            SELECT {projection}{owner_column},id AS storage_id,record_kind FROM {PARENT}
            WHERE record_kind='{table}' AND id<=-1000 WITH LOCAL CHECK OPTION""")
        for name, default in {'storage_id': "nextval('avatar_user_record_id_seq')",
                              'record_kind': repr(table), **defaults}.items():
            connection.execute(f'ALTER VIEW {writer} ALTER COLUMN {name} SET DEFAULT {default}')
        connection.execute(f"""CREATE VIEW {table} WITH (security_invoker=true) AS
            SELECT {','.join(mapped.values())} FROM {writer}""")
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_loop_chunk() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE owner_id text;
        BEGIN
            SELECT owner INTO owner_id FROM {loop.RUNS} WHERE id=NEW.run;
            IF owner_id IS NULL THEN
                RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='checkpoint run unavailable';
            END IF;
            INSERT INTO {WRITE_VIEW_PREFIX}{loop.CHUNKS}(user_id,run,draft,start_byte,is_binary,content)
                VALUES(owner_id,NEW.run,NEW.draft,NEW.start_byte,NEW.is_binary,NEW.content);
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_insert_loop_chunk() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_insert_loop_chunk INSTEAD OF INSERT ON {loop.CHUNKS}
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_loop_chunk()""")


def migrate_loop_records(connection):
    if not first_migration(connection, loop.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},{loop.RUNS},{loop.CHUNKS} IN ACCESS EXCLUSIVE MODE")
    fields = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in loop.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True,
                              chat_references=True, session_skills=True, loop_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {fields},
        ADD COLUMN loop_owner_id text GENERATED ALWAYS AS (CASE WHEN record_kind='{loop.RUNS}' THEN user_id END)
            STORED REFERENCES {IDENTITY_INDEX}(id) ON DELETE CASCADE,
        ADD COLUMN loop_chat_id text GENERATED ALWAYS AS (CASE WHEN loop_scope='chat' THEN loop_scope_id END)
            STORED REFERENCES chat_conversations(id) ON DELETE CASCADE,
        ADD COLUMN loop_dialogue_id text GENERATED ALWAYS AS (CASE WHEN loop_scope='dialogue' THEN loop_scope_id END)
            STORED REFERENCES agent_dialogues(id) ON DELETE CASCADE,
        ADD COLUMN loop_protocol_id bigint GENERATED ALWAYS AS (CASE WHEN loop_scope='protocol' THEN loop_scope_id::bigint END) STORED,
        ADD FOREIGN KEY(loop_protocol_id,user_id) REFERENCES {REGISTRY}(task_number,user_id) ON DELETE CASCADE,
        ADD FOREIGN KEY(loop_chat_job) REFERENCES chat_generation_jobs(task_id) ON DELETE CASCADE,
        ADD UNIQUE(user_id,loop_uuid),
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    connection.execute(f"""ALTER TABLE {PARENT} ADD FOREIGN KEY(user_id,loop_chunk_run)
        REFERENCES {PARENT}(user_id,loop_uuid) ON DELETE CASCADE""")
    _install_global_key(connection, schema)
    _copy_records(connection, loop.RUNS, 'owner', tuple(loop.RECORDS[loop.RUNS][1].split()), None)
    source = sql.SQL(f'SELECT r.owner,{{}} FROM {loop.CHUNKS} old JOIN {loop.RUNS} r ON r.id=old.run')
    _copy_records(connection, loop.CHUNKS, None, tuple(loop.RECORDS[loop.CHUNKS][1].split()), None, source=source)
    connection.execute(f'DROP TABLE {loop.CHUNKS}, {loop.RUNS}')
    connection.execute(f"""CREATE UNIQUE INDEX loop_run_scope_key ON {PARENT}(user_id,loop_scope,loop_scope_id,loop_run_id)
        WHERE record_kind='{loop.RUNS}'""")
    connection.execute(f"""CREATE UNIQUE INDEX loop_chunk_offset_key ON {PARENT}(loop_chunk_run,loop_draft,loop_start_byte,user_id)
        WHERE record_kind='{loop.CHUNKS}'""")
    connection.execute(f"""CREATE INDEX loop_run_expiry ON {PARENT}(loop_updated_at) WHERE record_kind='{loop.RUNS}'""")
    for column in ('loop_owner_id', 'loop_chat_id', 'loop_dialogue_id', 'loop_protocol_id', 'loop_chat_job'):
        connection.execute(f'CREATE INDEX {column}_fk ON {PARENT}({column}) WHERE {column} IS NOT NULL')
    _install_views(connection, schema)
