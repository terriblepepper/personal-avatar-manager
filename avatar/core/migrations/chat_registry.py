"""Store the chat partition registry with the account identity keys."""

from psycopg import sql

from avatar.core.schema.performance import first_migration


MIGRATION = 'account-chat-partition-registry-v1'


def migrate_chat_registry(connection):
    if not first_migration(connection, MIGRATION):
        return
    connection.execute("""
        LOCK TABLE avatar_account_ids,chat_message_tables IN ACCESS EXCLUSIVE MODE;
        ALTER TABLE avatar_account_ids ADD COLUMN chat_table_name text UNIQUE,
            ADD COLUMN chat_table_created_at text,
            ADD CHECK ((chat_table_name IS NULL)=(chat_table_created_at IS NULL)
                AND (chat_table_name IS NULL OR chat_table_name='chat_messages_u_'||
                     left(encode(sha256(convert_to(id,'UTF8')),'hex'),24)));
        UPDATE avatar_account_ids u SET chat_table_name=t.table_name,chat_table_created_at=t.created_at
            FROM chat_message_tables t WHERE u.id=t.user_id
    """)
    previous = 'SELECT user_id,table_name,created_at FROM chat_message_tables'
    copied = 'SELECT id,chat_table_name,chat_table_created_at FROM avatar_account_ids WHERE chat_table_name IS NOT NULL'
    if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
        raise RuntimeError('Chat partition registry copy mismatch')
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_chat_registry_visible(account text) RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF account=nullif(current_setting('avatar.user_id',true),'')
                OR pg_has_role(session_user,current_user,'USAGE') THEN RETURN true; END IF;
            IF to_regclass('avatar_rls_configuration') IS NULL THEN RETURN false; END IF;
            RETURN EXISTS(SELECT FROM avatar_rls_configuration WHERE service_role=session_user);
        END $body$;
        CREATE FUNCTION avatar_write_chat_registry() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF TG_OP='DELETE' THEN
                UPDATE avatar_account_ids SET chat_table_name=NULL,chat_table_created_at=NULL
                WHERE id=OLD.user_id AND chat_table_name=OLD.table_name;
                IF FOUND THEN RETURN OLD; END IF;
                RETURN NULL;
            END IF;
            UPDATE avatar_account_ids SET chat_table_name=NEW.table_name,chat_table_created_at=NEW.created_at
            WHERE id=NEW.user_id AND chat_table_name IS NULL;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING ERRCODE='23505', MESSAGE='Chat partition requires an unregistered account';
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema, schema))
    connection.execute("""
        REVOKE EXECUTE ON FUNCTION avatar_chat_registry_visible(text),avatar_write_chat_registry() FROM PUBLIC;
        DROP TABLE chat_message_tables
    """)
    install_chat_registry_view(connection)


def install_chat_registry_view(connection):
    connection.execute("""
        CREATE VIEW chat_message_tables WITH (security_barrier=true) AS
            SELECT id AS user_id,chat_table_name AS table_name,chat_table_created_at AS created_at FROM avatar_account_ids
            WHERE chat_table_name IS NOT NULL AND avatar_chat_registry_visible(id);
        CREATE TRIGGER avatar_write_chat_registry INSTEAD OF INSERT OR DELETE ON chat_message_tables
        FOR EACH ROW EXECUTE FUNCTION avatar_write_chat_registry()
    """)
