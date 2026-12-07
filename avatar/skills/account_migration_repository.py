"""Skills-owned account migration snapshot."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_skill_migration_projection(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_skills_migration_state(owner text)
        RETURNS TABLE(skills bigint,skills_modified_at text)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT (SELECT count(*) FROM {s}.agent_skills WHERE user_id=$1),
                   (SELECT updated_at::text FROM {s}.agent_skill_collections WHERE user_id=$1)
        $body$;

        REVOKE ALL ON FUNCTION avatar_skills_migration_state(text) FROM PUBLIC
    """).format(s=schema))
