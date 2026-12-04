"""Narrow PostgreSQL projections for authorized cross-account reads."""
from psycopg import sql

IDENTITY = "nullif(current_setting('avatar.user_id', true), '')"
OWNER = f'user_id = {IDENTITY}'


def install_shared_sources(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_peer_metadata_allowed(target text, allow_pending boolean DEFAULT false) RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE actor text := nullif(current_setting('avatar.user_id',true),'');
        BEGIN
            IF to_regclass('avatar_rls_configuration') IS NULL OR session_user=current_user THEN
                RETURN true;
            END IF;
            IF EXISTS (SELECT FROM avatar_rls_configuration WHERE service_role=session_user) THEN RETURN true; END IF;
            IF actor IS NULL OR target IS NULL THEN RETURN false; END IF;
            IF target=actor THEN RETURN true; END IF;
            IF EXISTS (
                SELECT FROM avatar_records a JOIN users u ON u.id=a.user_id
                WHERE a.user_id=target AND a.identity_status='active' AND u.account_status='active'
                  AND (target=nullif(current_setting('avatar.model_user_id',true),'')
                       OR EXISTS (SELECT FROM chat_conversations c WHERE c.user_id=actor
                                   AND c.target_aic=a.aic AND c.platform='dingdang'))
            ) THEN RETURN true; END IF;
            RETURN EXISTS (
                SELECT FROM agent_peer_sessions p JOIN agent_session_members m ON m.session_id=p.id
                WHERE m.user_id=actor AND m.hidden=0 AND (p.accepted=1 OR allow_pending)
                  AND (p.left_user_id,p.right_user_id)=(least(actor,target),greatest(actor,target))
            );
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_peer_metadata_allowed(text,boolean) FROM PUBLIC')
    connection.execute("""
        CREATE OR REPLACE VIEW avatar_approved_soul_styles WITH (security_barrier=true) AS
        SELECT b.id,b.user_id,b.xmin::text AS row_version,md5(b.document) AS checksum,
               b.parent_build,b.origin,encode(sha256(convert_to(b.document,'UTF8')),'hex') AS body_hash,
               EXISTS (SELECT FROM style_learning_runs r WHERE r.build_id=b.id
                         AND r.user_id=b.user_id AND r.mode='auto') AS auto_learned,
               jsonb_build_object('voice',coalesce(b.document::jsonb->'voice','""'::jsonb),'personality',coalesce(b.document::jsonb->'personality','""'::jsonb),
                 'expression',coalesce(b.document::jsonb->'expression','""'::jsonb),'appearance',coalesce(b.document::jsonb->'appearance','""'::jsonb),
                 'boundaries',coalesce(b.document::jsonb->'boundaries','""'::jsonb),'examples',coalesce(b.document::jsonb->'examples','""'::jsonb))::text AS style
        FROM soul_builds b WHERE b.status='approved' AND avatar_peer_metadata_allowed(b.user_id)
    """)
