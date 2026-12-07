"""Conversation-owned facts used to validate empty-account migrations."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_conversation_migration_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_conversation_migration_state(owner text)
        RETURNS TABLE(conversations bigint,messages bigint,dialogues bigint,dialogues_modified_at text,
                      has_jobs boolean,has_open_lease boolean)
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT (SELECT count(*) FROM {s}.chat_conversations WHERE user_id=$1),
                   (SELECT count(*) FROM {s}.chat_messages WHERE user_id=$1),
                   (SELECT count(*) FROM {s}.agent_dialogues WHERE user_id=$1 OR target_user_id=$1),
                   (SELECT max(updated_at)::text FROM {s}.agent_dialogues WHERE user_id=$1 OR target_user_id=$1),
                   EXISTS(SELECT FROM {s}.chat_generation_jobs WHERE user_id=$1),
                   EXISTS(SELECT FROM {s}.chat_conversations WHERE user_id=$1 AND lease_until>CURRENT_TIMESTAMP)
        $body$;

        CREATE OR REPLACE FUNCTION avatar_migration_conversations(owner text) RETURNS SETOF {s}.chat_conversations
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT c.* FROM {s}.chat_conversations c WHERE c.user_id=$1
        $body$;

        CREATE OR REPLACE FUNCTION avatar_migration_child_chat(parents text[]) RETURNS boolean
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT EXISTS(SELECT FROM {s}.chat_conversations WHERE parent_id=ANY($1))
        $body$;

        CREATE OR REPLACE FUNCTION avatar_migration_external_caller(owner text) RETURNS boolean
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT EXISTS(SELECT FROM {s}.chat_conversations
              WHERE user_id<>$1 AND (caller_user_id=$1 OR
                (caller_user_id IS NULL AND caller_id=$1 AND platform IN ('web','dingdang'))))
        $body$;

        REVOKE ALL ON FUNCTION avatar_conversation_migration_state(text),avatar_migration_conversations(text),
            avatar_migration_child_chat(text[]),avatar_migration_external_caller(text) FROM PUBLIC
    """).format(s=schema))
