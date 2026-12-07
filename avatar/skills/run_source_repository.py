"""Skill revisions observed by a durable conversation run."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_run_skill_projection(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_run_skill_fences(owner_id text)
        RETURNS TABLE(skill_revision timestamptz, skill_fence bigint)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {}, pg_temp AS $body$
            SELECT (SELECT updated_at FROM agent_skill_collections WHERE user_id=$1),
                   (SELECT bit_xor(hashtextextended(id||':'||content_revision::text,0))
                    FROM agent_skills WHERE user_id=$1)
        $body$;
        REVOKE EXECUTE ON FUNCTION avatar_run_skill_fences(text) FROM PUBLIC
    """).format(schema))
