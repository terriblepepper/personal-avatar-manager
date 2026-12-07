"""Model-owned profile and account migration read projections."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_model_profile_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_profile_recent_calls(owner text) RETURNS TABLE(calls jsonb)
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT coalesce(jsonb_agg(to_jsonb(c) - 'id' ORDER BY c.id DESC),'[]') FROM (
                SELECT id,provider,model,usage,created_at,purpose FROM {s}.model_calls
                WHERE user_id=$1 ORDER BY id DESC LIMIT 20
            ) c
        $body$;

        CREATE OR REPLACE FUNCTION avatar_models_migration_state(owner text)
        RETURNS TABLE(model_settings bigint,model_calls bigint,model_modified_at text)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT (SELECT count(*) FROM {s}.account_model_settings WHERE user_id=$1),
                   (SELECT count(*) FROM {s}.model_calls WHERE user_id=$1),
                   (SELECT updated_at::text FROM {s}.account_model_settings WHERE user_id=$1 AND kind='llm')
        $body$;

        REVOKE ALL ON FUNCTION avatar_profile_recent_calls(text),avatar_models_migration_state(text) FROM PUBLIC
    """).format(s=schema))
