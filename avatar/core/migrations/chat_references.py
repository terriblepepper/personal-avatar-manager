"""Consolidate the two chat associations without changing message ownership checks."""

from psycopg import sql

from avatar.core.migrations import chat_reference_types as references
from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX
from avatar.core.migrations.user_data import PARENT, _copy_records, _install_views, _shape_constraint
from avatar.core.schema.performance import first_migration


def chat_references_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s',
                                   (references.MIGRATION,)).fetchone() is not None)


def _install_message_check(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_validate_chat_reference() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE file_conversation text; file_owner text;
        BEGIN
            IF NEW.record_kind='{references.FILES}' THEN
                SELECT user_id,conversation_id INTO file_owner,file_conversation
                    FROM chat_files WHERE id=NEW.chat_ref_file_id FOR KEY SHARE;
                IF file_owner IS DISTINCT FROM NEW.user_id OR NOT avatar_user_chat_file_message_exists(
                    file_owner,NEW.chat_ref_message_id,'user',file_conversation) THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='chat file usage mismatch';
                END IF;
            ELSE
                SELECT user_id INTO file_owner FROM attachments WHERE id=NEW.chat_ref_attachment_id FOR KEY SHARE;
                IF file_owner IS DISTINCT FROM NEW.user_id OR NOT avatar_user_chat_message_exists(
                    file_owner,NEW.chat_ref_message_id) THEN
                    RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='chat message material owner mismatch';
                END IF;
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_validate_chat_reference() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_validate_chat_reference BEFORE INSERT OR UPDATE OF
        chat_ref_message_id,chat_ref_file_id,chat_ref_attachment_id ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ('{references.FILES}','{references.MATERIALS}'))
        EXECUTE FUNCTION avatar_validate_chat_reference()""")


def _install_legacy_writes(connection, schema, table, fields, defaults):
    parent, key = references.PARENTS[table]
    columns = ','.join(references.COLUMN_NAMES[name] for name in fields)
    values = ','.join(f'NEW.{references.COLUMN_NAMES[name]}' for name in fields)
    code, message = (('23514', 'chat file usage mismatch') if table == references.FILES
                     else ('23503', 'chat message material owner mismatch'))
    for label, default in defaults.items():
        connection.execute(f'ALTER VIEW {table} ALTER COLUMN {label} SET DEFAULT {default}')
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_{table}() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE file_owner text;
        BEGIN
            SELECT user_id INTO file_owner FROM {parent} WHERE id=NEW.{key} FOR KEY SHARE;
            IF file_owner IS NULL THEN
                RAISE EXCEPTION USING ERRCODE='{code}', MESSAGE='{message}';
            END IF;
            INSERT INTO {WRITE_VIEW_PREFIX}{table}(user_id,{columns}) VALUES(file_owner,{values});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_insert_{table}() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_insert_{table} INSTEAD OF INSERT ON {table}
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_{table}()""")


def migrate_chat_references(connection):
    if not first_migration(connection, references.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},chat_files,attachments,{references.FILES},{references.MATERIALS} IN ACCESS EXCLUSIVE MODE")
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS avatar_chat_file_owner_key ON chat_files(user_id,id)')
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS avatar_attachment_owner_key ON attachments(user_id,id)')
    columns = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in references.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True, chat_references=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD FOREIGN KEY(user_id,chat_ref_file_id) REFERENCES chat_files(user_id,id) ON DELETE CASCADE,
        ADD FOREIGN KEY(user_id,chat_ref_attachment_id) REFERENCES attachments(user_id,id) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    _install_message_check(connection, schema)
    for table, (identifier, fields, _, _) in references.RECORDS.items():
        parent, column = references.PARENTS[table]
        source = sql.SQL(f'SELECT f.user_id,{{}} FROM {table} old JOIN {parent} f ON f.id=old.{column}')
        _copy_records(connection, table, None, tuple(fields.split()), identifier, source=source)
        connection.execute(f'DROP TABLE {table}')
        key = 'chat_ref_' + column
        connection.execute(f"""CREATE UNIQUE INDEX {table}_owner_key ON {PARENT}(user_id,{key},chat_ref_message_id)
            WHERE record_kind='{table}'""")
        connection.execute(f"""CREATE INDEX {table}_file_idx ON {PARENT}({key},chat_ref_message_id)
            WHERE {key} IS NOT NULL""")
    connection.execute(f"""CREATE INDEX avatar_chat_reference_message ON {PARENT}(chat_ref_message_id)
        WHERE chat_ref_message_id IS NOT NULL""")
    _install_views(connection, references.RECORDS)
    for table, (_, fields, defaults, _) in references.RECORDS.items():
        _install_legacy_writes(connection, schema, table, fields.split(), defaults)
