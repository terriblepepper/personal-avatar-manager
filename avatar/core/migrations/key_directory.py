"""Consolidate account identity, partition registration, and personal AIP business keys."""

import re
from psycopg import sql

from avatar.core.migrations.chat_registry import install_chat_registry_view
from avatar.core.schema.performance import first_migration


MIGRATION = 'restricted-identity-key-directory-v1'
_REFERENCE = re.compile(r'REFERENCES (?:[^ .]+\.)?(avatar_account_ids|avatar_aip_task_keys)\s*\(([^)]+)\)')
AIP_COLUMNS = ('local_aic','peer_aic','group_id','session_id','task_id','command_id','task_number','direct_peer','user_id')


def _relink_foreign_keys(connection):
    refs = connection.execute("""
        SELECT s.relname,c.conname,pg_get_constraintdef(c.oid)
        FROM pg_constraint c JOIN pg_class s ON s.oid=c.conrelid
        WHERE c.contype='f' AND c.conparentid=0 AND s.relnamespace=current_schema()::regnamespace
          AND c.confrelid IN ('avatar_account_ids'::regclass,'avatar_aip_task_keys'::regclass)
          AND c.conrelid<>'avatar_aip_task_keys'::regclass
        ORDER BY s.relname,c.conname
    """).fetchall()
    for relation, name, definition in refs:
        def target(match):
            table, columns = match.groups()
            expected = ('id',) if table=='avatar_account_ids' else ('task_number','user_id')
            if tuple(column.strip() for column in columns.split(',')) != expected:
                raise RuntimeError(f'Unexpected directory key reference {relation}.{name}')
            key = 'account_id' if table=='avatar_account_ids' else 'aip_task_number,user_id'
            return f'REFERENCES avatar_user_record_keys({key})'
        rewritten, count = _REFERENCE.subn(target, definition)
        if count != 1:
            raise RuntimeError(f'Could not preserve directory reference {relation}.{name}')
        connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}, ADD CONSTRAINT {} {}').format(
            sql.Identifier(relation),sql.Identifier(name),sql.Identifier(name),sql.SQL(rewritten)))


def _preserve_task_sequence(connection):
    original, = connection.execute("""
        SELECT pg_get_serial_sequence('avatar_aip_task_keys','task_number')
    """).fetchone()
    if not original:
        raise RuntimeError('Missing personal AIP task sequence')
    parameters = connection.execute("""
        SELECT seqstart,seqincrement,seqmin,seqmax,seqcache,seqcycle FROM pg_sequence
        WHERE seqrelid=%s::regclass
    """, (original,)).fetchone()
    start, increment, minimum, maximum, cache, cycles = parameters
    parts = connection.execute("""SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.oid=%s::regclass""", (original,)).fetchone()
    last, called = connection.execute(sql.SQL('SELECT last_value,is_called FROM {}').format(sql.Identifier(*parts))).fetchone()
    connection.execute(sql.SQL('''CREATE SEQUENCE avatar_personal_task_number_seq AS bigint
        START WITH {} INCREMENT BY {} MINVALUE {} MAXVALUE {} CACHE {} {}''').format(
        *map(sql.Literal,(start,increment,minimum,maximum,cache)),sql.SQL('CYCLE' if cycles else 'NO CYCLE')))
    connection.execute("SELECT setval('avatar_personal_task_number_seq',%s,%s)",(last,called))
    connection.execute("""ALTER VIEW avatar_aip_tasks ALTER COLUMN task_number
        SET DEFAULT nextval('avatar_personal_task_number_seq')""")


def migrate_key_directory(connection):
    if not first_migration(connection, MIGRATION):
        return
    connection.execute("""LOCK TABLE avatar_user_data,avatar_user_record_keys,avatar_account_ids,avatar_aip_task_keys
        IN ACCESS EXCLUSIVE MODE""")
    connection.execute("""
        ALTER TABLE avatar_user_record_keys ENABLE ROW LEVEL SECURITY;
        ALTER TABLE avatar_user_record_keys ALTER COLUMN storage_id DROP NOT NULL,
            ADD COLUMN account_id text UNIQUE,
            ADD COLUMN account_chat_table_name text UNIQUE,
            ADD COLUMN account_chat_table_created_at text,
            ADD COLUMN aip_task_number bigint UNIQUE,
            ADD COLUMN aip_local_aic text, ADD COLUMN aip_peer_aic text, ADD COLUMN aip_group_id text,
            ADD COLUMN aip_session_id text, ADD COLUMN aip_task_id text, ADD COLUMN aip_command_id text,
            ADD COLUMN aip_direct_peer text,
            ADD COLUMN aip_owner_id text GENERATED ALWAYS AS
                (CASE WHEN record_kind='directory:aip-task' THEN user_id END) STORED,
            ADD FOREIGN KEY (aip_owner_id) REFERENCES avatar_user_record_keys(account_id),
            ADD UNIQUE (aip_task_number,user_id),
            ADD UNIQUE (aip_local_aic,aip_peer_aic,aip_group_id,aip_session_id,aip_task_id),
            ADD UNIQUE (aip_local_aic,aip_peer_aic,aip_group_id,aip_session_id,aip_command_id),
            ADD CHECK (
                (record_kind='directory:account' AND account_id IS NOT NULL AND account_id=user_id
                     AND business_key=user_id AND storage_id IS NULL
                     AND (account_chat_table_name IS NULL)=(account_chat_table_created_at IS NULL)
                     AND (account_chat_table_name IS NULL OR account_chat_table_name='chat_messages_u_'||
                          left(encode(sha256(convert_to(user_id,'UTF8')),'hex'),24))
                     AND num_nonnulls(aip_task_number,aip_local_aic,aip_peer_aic,aip_group_id,aip_session_id,
                          aip_task_id,aip_command_id,aip_direct_peer)=0)
                OR (record_kind='directory:aip-task' AND storage_id IS NULL AND aip_task_number IS NOT NULL
                     AND business_key=aip_task_number::text AND num_nonnulls(aip_local_aic,aip_peer_aic,
                         aip_group_id,aip_session_id,aip_task_id,aip_command_id)=6
                     AND num_nonnulls(account_id,account_chat_table_name,account_chat_table_created_at)=0)
                OR (record_kind NOT IN ('directory:account','directory:aip-task') AND storage_id IS NOT NULL
                     AND num_nonnulls(account_id,account_chat_table_name,account_chat_table_created_at,aip_task_number,
                          aip_local_aic,aip_peer_aic,aip_group_id,aip_session_id,aip_task_id,aip_command_id,aip_direct_peer)=0)
            );
        CREATE UNIQUE INDEX avatar_directory_aip_direct_scope ON avatar_user_record_keys(
            aip_local_aic,aip_direct_peer,aip_group_id,aip_session_id,aip_task_id) WHERE aip_direct_peer IS NOT NULL;
        INSERT INTO avatar_user_record_keys(record_kind,business_key,user_id,account_id,account_chat_table_name,account_chat_table_created_at)
            SELECT 'directory:account',id,id,id,chat_table_name,chat_table_created_at FROM avatar_account_ids
    """)
    previous = 'SELECT id,chat_table_name,chat_table_created_at FROM avatar_account_ids'
    copied = """SELECT account_id,account_chat_table_name,account_chat_table_created_at FROM avatar_user_record_keys
        WHERE record_kind='directory:account'"""
    if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
        raise RuntimeError('Account directory copy mismatch')
    storage = ','.join('aip_'+column if column!='user_id' else column for column in AIP_COLUMNS)
    columns = ','.join(AIP_COLUMNS)
    connection.execute(f"""
        INSERT INTO avatar_user_record_keys(record_kind,business_key,{storage})
            SELECT 'directory:aip-task',task_number::text,{columns} FROM avatar_aip_task_keys
    """)
    previous = f'SELECT {columns} FROM avatar_aip_task_keys'
    copied = f"SELECT {storage} FROM avatar_user_record_keys WHERE record_kind='directory:aip-task'"
    if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
        raise RuntimeError('Personal AIP task keys did not match the directory')
    _relink_foreign_keys(connection)
    _preserve_task_sequence(connection)
    connection.execute("""
        DROP VIEW chat_message_tables;
        DROP TABLE avatar_aip_task_keys,avatar_account_ids;
        CREATE VIEW avatar_account_ids WITH (security_barrier=true) AS
            SELECT account_id AS id,account_chat_table_name AS chat_table_name,
                   account_chat_table_created_at AS chat_table_created_at
            FROM avatar_user_record_keys WHERE record_kind='directory:account'
    """)
    projection = ','.join(f'{field} AS {name}' for field,name in zip(storage.split(','),AIP_COLUMNS))
    connection.execute(f"""CREATE VIEW avatar_aip_task_keys WITH (security_barrier=true) AS
        SELECT {projection} FROM avatar_user_record_keys WHERE record_kind='directory:aip-task'""")
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    new_values = ','.join('NEW.'+column for column in AIP_COLUMNS)
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_directory_account() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            INSERT INTO avatar_user_record_keys(record_kind,business_key,user_id,account_id,account_chat_table_name,account_chat_table_created_at)
            VALUES('directory:account',NEW.id,NEW.id,NEW.id,NEW.chat_table_name,NEW.chat_table_created_at);
            RETURN NEW;
        END $body$;
        CREATE FUNCTION avatar_insert_directory_aip_task() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            INSERT INTO avatar_user_record_keys(record_kind,business_key,{storage})
            VALUES('directory:aip-task',NEW.task_number::text,{new_values});
            RETURN NEW;
        END $body$
    """).format(schema,schema))
    connection.execute("""
        REVOKE EXECUTE ON FUNCTION avatar_insert_directory_account(),avatar_insert_directory_aip_task() FROM PUBLIC;
        REVOKE ALL ON avatar_account_ids,avatar_aip_task_keys FROM PUBLIC;
        CREATE TRIGGER avatar_insert_directory_account INSTEAD OF INSERT ON avatar_account_ids
            FOR EACH ROW EXECUTE FUNCTION avatar_insert_directory_account();
        CREATE TRIGGER avatar_insert_directory_aip_task INSTEAD OF INSERT ON avatar_aip_task_keys
            FOR EACH ROW EXECUTE FUNCTION avatar_insert_directory_aip_task()
    """)
    install_chat_registry_view(connection)
