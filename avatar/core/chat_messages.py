"""Route message storage to one account's physical PostgreSQL table."""

import re
from hashlib import sha256

from psycopg import sql

_TABLE_NAME = re.compile(r'chat_messages_u_[0-9a-f]{24}')


def table_name_for(user_id):
    return 'chat_messages_u_' + sha256(user_id.encode('utf-8')).hexdigest()[:24]


def validate_table_name(name):
    if not _TABLE_NAME.fullmatch(name):
        raise ValueError('Invalid chat message table name')
    return name


def table_identifier(name):
    return sql.Identifier(validate_table_name(name))


def _registered_table(user_id, name):
    if validate_table_name(name) != table_name_for(user_id):
        raise RuntimeError('Chat message table registry does not match its owner')
    return name


def existing_user_table(db, user_id):
    raw = getattr(db, 'raw', db)
    row = raw.execute('SELECT table_name FROM chat_message_tables WHERE user_id=%s', (user_id,)).fetchone()
    return _registered_table(user_id, row[0]) if row else None


def ensure_user_table(db, user_id):
    if (name := existing_user_table(db, user_id)) is not None:
        return name
    raw = getattr(db, 'raw', db)
    name = raw.execute('SELECT avatar_ensure_user_chat_table(%s)', (user_id,)).fetchone()[0]
    return _registered_table(user_id, name)


def drop_user_table(db, user_id):
    raw = getattr(db, 'raw', db)
    raw.execute('SELECT avatar_drop_user_chat_table(%s)', (user_id,))


def all_user_tables(db):
    raw = getattr(db, 'raw', db)
    return [(user_id, _registered_table(user_id, name)) for user_id, name in
            raw.execute('SELECT user_id,table_name FROM chat_message_tables ORDER BY user_id')]


def message_query(db, table, query, params=()):
    view = sql.Identifier('message_view_' + validate_table_name(table)).as_string()
    return db.execute(query.replace('{messages}', view), params)


def insert_message(db, user_id, **fields):
    table = ensure_user_table(db, user_id)
    columns = sql.SQL(',').join(map(sql.Identifier, ('user_id', *fields))).as_string()
    placeholders = ','.join('?' for _ in range(len(fields) + 1))
    return message_query(db, table, f'INSERT INTO {{messages}} ({columns}) VALUES ({placeholders}) RETURNING id',
                         (user_id, *fields.values())).fetchone()[0]


def install_message_view(connection, schema, name):
    connection.execute('SELECT avatar_create_message_view(%s,%s)', (schema, name))


def install_chat_table_functions(connection, *, account_relation="users"):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    create_partition = sql.SQL("""EXECUTE format(
        'CREATE TABLE %I.%I PARTITION OF %I.avatar_user_data FOR VALUES IN (%L)',
        current_schema(),table_id,current_schema(),owner_id);""")
    if account_relation != 'users':
        # Attaching an empty table allows existing readers to keep their snapshots during registration.
        create_partition = sql.SQL("""EXECUTE format(
            'CREATE TABLE %I.%I (LIKE %I.avatar_user_data INCLUDING DEFAULTS INCLUDING GENERATED INCLUDING CONSTRAINTS)',
            current_schema(),table_id,current_schema());
            EXECUTE format('ALTER TABLE %I.avatar_user_data ATTACH PARTITION %I.%I FOR VALUES IN (%L)',
                current_schema(),current_schema(),table_id,owner_id);""")
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_create_message_view(namespace text, table_id text) RETURNS void
        LANGUAGE plpgsql SET search_path TO {schema}, pg_temp AS $body$
        BEGIN
            EXECUTE format('CREATE OR REPLACE VIEW %I.%I WITH (security_invoker=true) AS
                SELECT id,user_id,channel,role,content,created_at,profile_modified_at,conversation_id,
                    responder_aic,responder_name,tool_events,used_skills,task_event
                FROM %I.%I WHERE id>0 WITH LOCAL CHECK OPTION',
                namespace,'message_view_'||table_id,namespace,table_id);
        END $body$
    """).format(schema=schema, account_relation=sql.Identifier(account_relation)))
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_storage_partition(account text) RETURNS regclass
        LANGUAGE sql STABLE STRICT SET search_path TO {}, pg_temp AS $body$
            SELECT inhrelid::regclass FROM pg_inherits
            WHERE inhparent='avatar_user_data'::regclass
              AND inhrelid=to_regclass(format('%I.%I', current_schema(), CASE WHEN account='' THEN
                'avatar_system_records' ELSE 'chat_messages_u_'||
                left(encode(sha256(convert_to(account,'UTF8')),'hex'),24) END))
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_storage_partition(text) FROM PUBLIC')
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_create_message_view(text,text) FROM PUBLIC')
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_ensure_user_chat_table(owner_id text) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {schema}, pg_temp AS $body$
        DECLARE
            table_id text := 'chat_messages_u_' || left(encode(sha256(convert_to(owner_id, 'UTF8')), 'hex'), 24);
            registered text;
        BEGIN
            IF to_regclass('avatar_rls_configuration') IS NOT NULL THEN
                IF EXISTS(SELECT 1 FROM avatar_rls_configuration WHERE runtime_role=session_user)
                    AND nullif(current_setting('avatar.user_id', true), '') IS DISTINCT FROM owner_id THEN
                    RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='chat message owner mismatch';
                END IF;
            END IF;
            PERFORM 1 FROM {account_relation} WHERE id=owner_id FOR UPDATE;
            IF NOT FOUND THEN RAISE EXCEPTION 'Chat message table requires an existing account'; END IF;
            SELECT table_name INTO registered FROM chat_message_tables WHERE user_id=owner_id;
            IF FOUND THEN
                IF registered <> table_id THEN RAISE EXCEPTION 'Chat message table registry does not match its owner'; END IF;
                RETURN registered;
            END IF;
            {create_partition}
            PERFORM avatar_create_message_view(current_schema(),table_id);
            EXECUTE format('CREATE INDEX %I ON %I.%I (conversation_id,profile_modified_at,id)',
                           table_id||'_conversation_profile',current_schema(),table_id);
            EXECUTE format('CREATE INDEX %I ON %I.%I (conversation_id,id)',
                           table_id||'_conversation',current_schema(),table_id);
            EXECUTE format('CREATE INDEX %I ON %I.%I (responder_aic) WHERE responder_aic IS NOT NULL',
                           table_id||'_responder',current_schema(),table_id);
            EXECUTE format('CREATE TRIGGER user_chat_message_conversation BEFORE INSERT OR UPDATE OF conversation_id,id
                           ON %I.%I FOR EACH ROW WHEN (NEW.id>0) EXECUTE FUNCTION avatar_trigger_user_chat_message_conversation()',
                           current_schema(),table_id);
            EXECUTE format('CREATE TRIGGER user_chat_message_delete AFTER DELETE ON %I.%I
                            FOR EACH ROW WHEN (OLD.id>0) EXECUTE FUNCTION avatar_trigger_user_chat_message_delete()',
                           current_schema(),table_id);
            INSERT INTO chat_message_tables(user_id,table_name,created_at) VALUES
                (owner_id,table_id,to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US')||'+00:00');
            IF to_regclass('avatar_rls_configuration') IS NOT NULL THEN
                PERFORM avatar_protect_chat_message_table(table_id);
            END IF;
            RETURN table_id;
        END $body$
    """).format(schema=schema, account_relation=sql.Identifier(account_relation), create_partition=create_partition))
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_drop_user_chat_table(owner_id text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {schema}, pg_temp AS $body$
        DECLARE
            table_id text;
            found_row integer;
        BEGIN
            PERFORM 1 FROM {account_relation} WHERE id=owner_id FOR UPDATE;
            IF NOT FOUND THEN RETURN; END IF;
            SELECT table_name INTO table_id FROM chat_message_tables WHERE user_id=owner_id;
            IF NOT FOUND THEN RETURN; END IF;
            IF table_id <> 'chat_messages_u_' || left(encode(sha256(convert_to(owner_id,'UTF8')), 'hex'),24) THEN
                RAISE EXCEPTION 'Chat message table registry does not match its owner';
            END IF;
            EXECUTE format('LOCK TABLE ONLY %I.avatar_user_data IN ACCESS EXCLUSIVE MODE', current_schema());
            EXECUTE format('LOCK TABLE %I.%I IN ACCESS EXCLUSIVE MODE', current_schema(), table_id);
            EXECUTE format('SELECT 1 FROM %I.%I LIMIT 1', current_schema(), table_id) INTO found_row;
            IF found_row IS NOT NULL THEN RAISE EXCEPTION 'Cannot drop a user table that contains data'; END IF;
            DELETE FROM chat_message_tables WHERE user_id=owner_id;
            EXECUTE format('DROP VIEW %I.%I', current_schema(), 'message_view_'||table_id);
            EXECUTE format('ALTER TABLE %I.avatar_user_data DETACH PARTITION %I.%I',
                           current_schema(), current_schema(), table_id);
            EXECUTE format('DROP TABLE %I.%I', current_schema(), table_id);
        END $body$
    """).format(schema=schema, account_relation=sql.Identifier(account_relation)))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_ensure_user_chat_table(text), avatar_drop_user_chat_table(text) FROM PUBLIC')
