"""Account projections that reveal no credentials or private contact data."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql


def install_account_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_account_exists(account_id text) RETURNS boolean
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp
        AS $body$ SELECT EXISTS(SELECT FROM users WHERE id=$1) $body$;

        CREATE OR REPLACE FUNCTION avatar_account_status(account_id text) RETURNS text
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp
        AS $body$ SELECT account_status::text FROM users WHERE id=$1 $body$;

        CREATE OR REPLACE FUNCTION avatar_account_may_admin(account_id text) RETURNS boolean
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {}, pg_temp
        AS $body$ SELECT EXISTS(SELECT FROM users WHERE id=$1 AND role IN ('admin','super_admin')) $body$;

        CREATE OR REPLACE FUNCTION avatar_usernames(accounts text[]) RETURNS TABLE(id text,username text)
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT u.id,u.username FROM users u
            WHERE u.id=ANY($1) AND
                (nullif(current_setting('avatar.user_id',true),'') IS NOT NULL OR session_user=current_user)
        $body$;

        REVOKE ALL ON FUNCTION avatar_account_exists(text), avatar_account_status(text),
            avatar_usernames(text[]), avatar_account_may_admin(text) FROM PUBLIC
    """).format(schema, schema, schema, schema))
