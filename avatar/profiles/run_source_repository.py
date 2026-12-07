"""Private profile revision visible to the executing owner."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_run_profile_projection(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_run_owner_profile_version(owner_id text) RETURNS text
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {}, pg_temp AS $body$
            SELECT md5(profile) FROM avatars WHERE user_id=$1
        $body$;
        REVOKE EXECUTE ON FUNCTION avatar_run_owner_profile_version(text) FROM PUBLIC
    """).format(schema))
