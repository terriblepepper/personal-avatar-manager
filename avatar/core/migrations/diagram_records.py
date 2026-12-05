"""Retain diagram keys, binary content, references and workspace deadlines."""

from psycopg import sql

from avatar.core.migrations import diagram_record_types as diagram
from avatar.core.migrations.user_data import PARENT, _copy_records, _install_views, _shape_constraint, install_global_text_key
from avatar.core.schema.performance import first_migration


def diagrams_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (diagram.MIGRATION,)).fetchone()
            is not None)


def migrate_diagrams(connection):
    if not first_migration(connection, diagram.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f'LOCK TABLE {PARENT},{diagram.TABLE} IN ACCESS EXCLUSIVE MODE')
    fields = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in diagram.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True,
                              chat_references=True, session_skills=True, loop_records=True, submission_records=True,
                              soul_build_records=True, diagram_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {fields},
        ADD FOREIGN KEY (user_id,diagram_conversation_id) REFERENCES chat_conversations(user_id,id) ON DELETE CASCADE,
        ADD FOREIGN KEY (diagram_promoted_id) REFERENCES attachments(id) ON DELETE SET NULL,
        DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    install_global_text_key(connection, schema, diagram.TABLE, 'diagram_id')
    _copy_records(connection, diagram.TABLE, 'user_id', tuple(diagram.COLUMNS), None)
    connection.execute(f'DROP TABLE {diagram.TABLE}')
    _install_views(connection, diagram.RECORDS)
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_validate_diagram_record() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF TG_OP='INSERT' AND NOT EXISTS (
                SELECT FROM chat_conversations WHERE id=NEW.diagram_conversation_id
                    AND user_id=NEW.user_id AND platform='web' AND parent_id IS NULL
            ) OR TG_OP='UPDATE' AND NEW.diagram_conversation_id IS DISTINCT FROM OLD.diagram_conversation_id
              OR NEW.diagram_promoted_id IS NOT NULL AND NOT EXISTS (
                SELECT FROM attachments WHERE id=NEW.diagram_promoted_id AND user_id=NEW.user_id
            ) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='diagram owner mismatch';
            END IF;
            IF TG_OP='INSERT' OR NEW.diagram_expires_at IS DISTINCT FROM OLD.diagram_expires_at THEN
                NEW.diagram_expires_at := avatar_workspace_expiry(
                    NEW.diagram_conversation_id,NEW.user_id,NEW.diagram_expires_at,TG_OP='INSERT');
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_validate_diagram_record() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_validate_diagram_record BEFORE INSERT OR UPDATE ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind='{diagram.TABLE}') EXECUTE FUNCTION avatar_validate_diagram_record()""")
    for name, columns, predicate, unique in (
        ('diagram_business_key', 'diagram_id', f"record_kind='{diagram.TABLE}'", ''),
        ('diagram_conversation', 'user_id,diagram_conversation_id,diagram_cache_key', f"record_kind='{diagram.TABLE}'", 'UNIQUE'),
        ('diagram_conversation_fk', 'diagram_conversation_id,user_id', 'diagram_conversation_id IS NOT NULL', ''),
        ('diagram_attachment_fk', 'diagram_promoted_id', 'diagram_promoted_id IS NOT NULL', ''),
        ('diagram_expiry_time', 'avatar_utc_time(diagram_expires_at)', 'diagram_expires_at IS NOT NULL', ''),
    ):
        connection.execute(f'CREATE {unique} INDEX {name} ON {PARENT}({columns}) WHERE {predicate}')
