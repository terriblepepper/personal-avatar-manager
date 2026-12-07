"""Profile-owned access and transfer routines for authorized account migration."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_profile_migration_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_auth_profile_draft(owner text) RETURNS text
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT draft FROM {s}.profiles WHERE user_id=$1
        $body$;

        CREATE OR REPLACE FUNCTION avatar_profile_migration_state(owner text)
        RETURNS TABLE(profile jsonb,avatar jsonb,submissions bigint,account_reviews bigint,has_other_events boolean)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT (SELECT to_jsonb(p) FROM {s}.profiles p WHERE p.user_id=$1),
                   (SELECT jsonb_build_object('aic',a.aic,'last_modified_at',a.last_modified_at::text)
                    FROM {s}.avatars a WHERE a.user_id=$1),
                   (SELECT count(*) FROM {s}.profile_submissions WHERE user_id=$1),
                   (SELECT count(*) FROM {s}.account_reviews WHERE user_id=$1),
                   EXISTS(SELECT FROM {s}.audit_events WHERE user_id=$1
                       AND action NOT IN ('统一认证首次建立业务账户','统一认证登录'))
        $body$;

        CREATE OR REPLACE FUNCTION avatar_transfer_placeholder_audit(source_owner text,target_owner text) RETURNS void
        LANGUAGE sql VOLATILE STRICT SECURITY INVOKER AS $body$
            UPDATE {s}.audit_events SET user_id=$2 WHERE user_id=$1;
            UPDATE {s}.audit_events SET actor_id=$2 WHERE actor_id=$1;
        $body$;

        REVOKE ALL ON FUNCTION avatar_auth_profile_draft(text),avatar_profile_migration_state(text),
            avatar_transfer_placeholder_audit(text,text) FROM PUBLIC
    """).format(s=schema))
