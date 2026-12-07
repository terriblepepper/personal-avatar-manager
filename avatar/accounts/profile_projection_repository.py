"""Account-owned projections used by profile and review pages."""
from psycopg import sql

from avatar.contracts.db import StatementSpec
from avatar.core.schema_registry import SchemaRegistry


_PROFILE_ACCOUNT_STATE = StatementSpec('account.profile_state', """
    SELECT coalesce((SELECT role IN ('admin','super_admin') FROM users WHERE id=%s),false) AS is_admin,
           coalesce((SELECT jsonb_agg(to_jsonb(b)) FROM (
               SELECT platform,account_id,created_at FROM account_platform_bindings WHERE user_id=%s
           ) b),'[]') AS bindings,
           (SELECT to_jsonb(j) FROM (
               SELECT registration_phase,error,status FROM account_provision_jobs
               WHERE user_id=%s ORDER BY updated_at DESC,id DESC LIMIT 1
           ) j) AS registration
""")


def profile_account_state(db, user_id):
    return db.query_one(_PROFILE_ACCOUNT_STATE, (user_id, user_id, user_id))


def install_account_profile_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_profile_admin_accounts()
        RETURNS TABLE(id text,username text,teacher_id text,person_type text,account_status text,
                      account_reason text,created_at timestamptz,identity_username text)
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT u.id,u.username,u.teacher_id,u.person_type,u.account_status,u.account_reason,u.created_at,i.username
            FROM {s}.users u LEFT JOIN {s}.account_oidc_identities i ON i.user_id=u.id
        $body$;

        CREATE OR REPLACE FUNCTION avatar_profile_admin_user_count() RETURNS bigint
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$ SELECT count(*) FROM {s}.users $body$;

        CREATE OR REPLACE FUNCTION avatar_profile_provision_jobs() RETURNS SETOF {s}.account_provision_jobs
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$ SELECT j.* FROM {s}.account_provision_jobs j $body$;

        DROP FUNCTION IF EXISTS {s}.avatar_profile_account_state(text);
        REVOKE ALL ON FUNCTION avatar_profile_admin_accounts(),avatar_profile_admin_user_count(),avatar_profile_provision_jobs() FROM PUBLIC
    """).format(s=schema))
