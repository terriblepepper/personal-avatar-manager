"""Preserve session skill authorization in the conversation owner's partition."""

from psycopg import sql

from avatar.core.migrations import session_skill_types as skills
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _copy_records, _install_views, _shape_constraint
from avatar.core.schema.performance import first_migration


def session_skills_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (skills.MIGRATION,)).fetchone()
            is not None)


def _install_scope_check(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_validate_session_skill() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF (NEW.chat_skill_conversation,NEW.chat_skill_id) IS DISTINCT FROM
                   (OLD.chat_skill_conversation,OLD.chat_skill_id) THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='session skill association is immutable';
                END IF;
            ELSIF NOT EXISTS(SELECT FROM chat_conversations c JOIN agent_skills s ON s.user_id=c.user_id
                WHERE c.id=NEW.chat_skill_conversation AND c.user_id=NEW.user_id AND s.id=NEW.chat_skill_id
                  AND c.platform='web' AND c.parent_id IS NULL) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='session skill owner mismatch';
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_validate_session_skill() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_validate_session_skill
        BEFORE INSERT OR UPDATE OF chat_skill_conversation,chat_skill_id ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind='{skills.TABLE}')
        EXECUTE FUNCTION avatar_validate_session_skill()""")


def _install_compatibility_insert(connection, schema):
    for name, default in skills.DEFAULTS.items():
        connection.execute(f'ALTER VIEW {skills.TABLE} ALTER COLUMN {name} SET DEFAULT {default}')
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_session_skill() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE owner_id text;
        BEGIN
            SELECT user_id INTO owner_id FROM chat_conversations WHERE id=NEW.conversation_id;
            IF owner_id IS NULL THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='session skill owner mismatch';
            END IF;
            INSERT INTO {skills.WRITE_VIEW}(user_id,conversation_id,skill_id,enabled,last_used_at,authorized)
                VALUES(owner_id,NEW.conversation_id,NEW.skill_id,NEW.enabled,NEW.last_used_at,NEW.authorized);
            NEW.skill_kind := 'agent_skills';
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_insert_session_skill() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_insert_session_skill INSTEAD OF INSERT ON {skills.TABLE}
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_session_skill()""")


def migrate_session_skills(connection):
    if not first_migration(connection, skills.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},chat_conversations,{skills.TABLE} IN ACCESS EXCLUSIVE MODE")
    columns = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in skills.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True,
                              chat_references=True, session_skills=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN chat_skill_key_kind text GENERATED ALWAYS AS
            (CASE WHEN record_kind='{skills.TABLE}' THEN 'agent_skills'::text END) STORED,
        ADD FOREIGN KEY(user_id,chat_skill_conversation) REFERENCES chat_conversations(user_id,id) ON DELETE CASCADE,
        ADD FOREIGN KEY(chat_skill_key_kind,chat_skill_id) REFERENCES {KEY_TABLE}(record_kind,business_key) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    _install_scope_check(connection, schema)
    identifier, fields, _, _ = skills.RECORDS[skills.TABLE]
    source = sql.SQL('SELECT c.user_id,{} FROM chat_session_skills old JOIN chat_conversations c ON c.id=old.conversation_id')
    _copy_records(connection, skills.TABLE, None, tuple(fields.split()), identifier, source=source)
    connection.execute(f'DROP TABLE {skills.TABLE}')
    connection.execute(f"""CREATE UNIQUE INDEX session_skill_scope ON {PARENT}(user_id,chat_skill_conversation,chat_skill_id)
        WHERE record_kind='{skills.TABLE}'""")
    connection.execute(f"""CREATE INDEX session_skill_ref ON {PARENT}(chat_skill_key_kind,chat_skill_id)
        WHERE chat_skill_id IS NOT NULL""")
    _install_views(connection, skills.RECORDS)
    _install_compatibility_insert(connection, schema)
