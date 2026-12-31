"""Narrow SQL projections of precomputed public avatar data."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql

from avatar.profiles.schema import install_public_account_status


def install_profile_projections(connection):
    install_public_account_status(connection)
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_public_identity(target text, owner_only boolean)
        RETURNS TABLE(user_id text,aic text,identity_status text,account_status text,
                      profile text,last_modified_at timestamptz)
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT a.user_id,a.aic,a.identity_status::text,a.account_status,
                   a.public_summary_json::text,a.last_modified_at
            FROM avatars a
            WHERE a.user_id=$1 OR (NOT $2 AND a.aic=$1)
            ORDER BY (a.aic=$1) DESC LIMIT 1
        $body$;

        CREATE OR REPLACE FUNCTION avatar_console_avatar_catalog(target text)
        RETURNS TABLE(user_id text,aic text,identity_status text,account_status text,
                      profile text,last_modified_at timestamptz)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF nullif(current_setting('avatar.user_id',true),'') IS NULL AND session_user<>current_user THEN
                IF to_regclass('avatar_rls_configuration') IS NULL THEN
                    RETURN;
                END IF;
                IF NOT EXISTS (SELECT FROM avatar_rls_configuration WHERE service_role=session_user) THEN
                    RETURN;
                END IF;
            END IF;
            RETURN QUERY SELECT a.user_id,a.aic,a.identity_status::text,'active'::text,
                   a.public_summary_json::text,a.last_modified_at
            FROM avatars a
            WHERE ($1='' OR a.aic=$1) AND a.identity_status='active' AND a.account_status='active'
            ORDER BY a.aic;
        END
        $body$;

        CREATE OR REPLACE FUNCTION avatar_public_acs(owner_id text, identity_aic text)
        RETURNS TABLE(acs_document text)
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT a.acs_document FROM avatars a
            WHERE a.user_id=$1 AND a.aic=$2 AND a.is_published AND a.identity_status='active'
              AND a.account_status='active' AND a.aic NOT LIKE 'DEMO-%'
        $body$;

        CREATE OR REPLACE FUNCTION avatar_public_directory_page(search_text text,start_offset integer,page_size integer)
        RETURNS TABLE(items jsonb,total bigint)
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            WITH items AS (
                SELECT a.aic,jsonb_strip_nulls(jsonb_build_object(
                    'aic',a.aic,'name',coalesce(a.public_summary_json->>'name',''),
                    'avatar_name',coalesce(a.avatar_name,''),
                    'bio',a.public_summary_json->>'bio','organization',a.public_summary_json->>'organization',
                    'specialty',a.public_summary_json->>'specialty'
                )) AS item
                FROM avatars a
                WHERE a.account_status='active' AND a.identity_status='active'
                  AND a.is_published AND a.aic NOT LIKE 'DEMO-%'
            ), matches AS MATERIALIZED (
                SELECT aic,item FROM items
                WHERE $1='' OR EXISTS (
                    SELECT FROM jsonb_each_text(item) AS field WHERE strpos(lower(field.value),lower($1))>0
                )
            ), page AS (
                SELECT aic,item FROM matches ORDER BY aic LIMIT greatest(0,least($3,100)) OFFSET greatest($2,0)
            )
            SELECT coalesce((SELECT jsonb_agg(item ORDER BY aic) FROM page),'[]'),
                   (SELECT count(*) FROM matches)
        $body$;

        CREATE OR REPLACE FUNCTION avatar_public_directory_catalog(include_demo boolean)
        RETURNS TABLE(aic text,avatar_name text,name text,preferred_name text,person_type text,
                      bio text,organization text,specialty text,gender text,teacher_team text)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF $1 THEN
                IF nullif(current_setting('avatar.user_id',true),'') IS NULL AND session_user<>current_user THEN
                    IF to_regclass('avatar_rls_configuration') IS NULL THEN
                        RETURN;
                    END IF;
                    IF NOT EXISTS (SELECT FROM avatar_rls_configuration WHERE service_role=session_user) THEN
                        RETURN;
                    END IF;
                END IF;
            END IF;
            RETURN QUERY
            SELECT a.aic,
                   coalesce(a.avatar_name,''),
                   coalesce(a.public_summary_json->>'name',''),
                   a.public_summary_json->>'preferred_name',
                   a.public_summary_json->>'person_type',
                   a.public_summary_json->>'bio',
                   a.public_summary_json->>'organization',
                   a.public_summary_json->>'specialty',
                   a.public_summary_json->>'gender',
                   a.public_summary_json->>'teacher_team'
            FROM avatars a
            WHERE a.account_status='active' AND a.identity_status='active'
              AND ($1 OR (a.is_published AND a.aic NOT LIKE 'DEMO-%'))
            ORDER BY a.aic;
        END
        $body$;

        CREATE OR REPLACE FUNCTION avatar_available_entity_port(first_port bigint,last_port bigint) RETURNS bigint
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT candidate FROM generate_series(greatest($1,1024),least($2,65535)) candidate
            WHERE NOT EXISTS (SELECT FROM avatar_entity_ports allocated WHERE allocated.port=candidate)
            ORDER BY candidate LIMIT 1
        $body$;

        CREATE OR REPLACE FUNCTION avatar_audit_event_rows(account text, include_actor boolean, previous pg_snapshot)
        RETURNS TABLE(id bigint,user_id text,actor text,action text,detail text,created_at timestamptz,
                      actor_id text,audit_xid xid8,processing_request boolean)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            WITH event_access AS (
                SELECT avatar_account_may_admin($1) AND $2 AS admin
                WHERE avatar_account_exists($1)
                    AND ($1=nullif(current_setting('avatar.user_id',true),'') OR session_user=current_user)
            )
            SELECT e.id,e.owner_user_id,e.actor,e.action,e.detail,e.created_at,e.actor_id,e.audit_xid,
                   pending.processing_request
            FROM event_access a CROSS JOIN audit_events e
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN e.action='soul 构建完成，等待审核' THEN avatar_soul_review_pending(e.user_id,e.detail)
                    WHEN e.action IN ('提交创建审核','提交更新审核') THEN EXISTS (
                        SELECT FROM profile_submissions p WHERE p.user_id=e.user_id AND p.status='pending'
                          AND p.last_modified_at=CASE WHEN starts_with(e.detail,'资料修改于 ')
                              AND pg_input_is_valid(substr(e.detail,7),'timestamptz')
                              THEN substr(e.detail,7)::timestamptz END
                    )
                    ELSE false
                END AS processing_request
            ) pending
            WHERE ($3 IS NULL OR (e.audit_xid>=pg_snapshot_xmin($3) AND NOT pg_visible_in_snapshot(e.audit_xid,$3)))
              AND (
                (NOT a.admin AND e.user_id=$1)
                OR (a.admin AND (
                    (e.action='统一认证登录' AND e.user_id=$1)
                    OR (e.action<>'统一认证登录' AND (
                        e.actor_id=$1 OR (e.actor_id IS NULL AND e.user_id=$1
                            AND e.actor IN ('system','keycloak','demo-recovery','verified-platform'))
                        OR pending.processing_request
                    ))
                ))
              )
        $body$;

        REVOKE ALL ON FUNCTION avatar_public_identity(text,boolean), avatar_console_avatar_catalog(text),
            avatar_public_acs(text,text),
            avatar_public_directory_page(text,integer,integer),
            avatar_public_directory_catalog(boolean),
            avatar_available_entity_port(bigint,bigint),
            avatar_audit_event_rows(text,boolean,pg_snapshot) FROM PUBLIC
    """).format(schema, schema, schema, schema, schema, schema, schema))
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_admin_profile_labels()
        RETURNS TABLE(user_id text,name text,employee_id text,aic text)
        LANGUAGE sql STABLE SECURITY INVOKER AS $profiles$
            SELECT user_id,p.draft::jsonb->>'name',p.draft::jsonb->>'employee_id',a.aic
            FROM {}.profiles p FULL OUTER JOIN {}.avatars a USING(user_id)
        $profiles$;

        CREATE OR REPLACE FUNCTION avatar_admin_approved_profile(owner text)
        RETURNS TABLE(document text,approved_at timestamptz)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $profiles$
            WITH approved AS MATERIALIZED (
                SELECT p.snapshot,p.reviewed_at FROM {}.profile_submissions p
                WHERE p.user_id=$1 AND p.status='approved'
                ORDER BY p.reviewed_at DESC,p.submitted_at DESC,p.id DESC LIMIT 1
            )
            SELECT snapshot,reviewed_at FROM approved
            UNION ALL
            SELECT a.profile,a.updated_at FROM {}.avatars a
            WHERE a.user_id=$1 AND NOT EXISTS (SELECT 1 FROM approved)
        $profiles$;

        REVOKE ALL ON FUNCTION avatar_admin_profile_labels(),avatar_admin_approved_profile(text) FROM PUBLIC;
    """).format(schema, schema, schema, schema))
