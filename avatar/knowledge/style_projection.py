"""Install a narrow view of one approved Soul build for authorized collaboration."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql

from avatar.core.schema_access import RoutineAccess


STYLE_ACCESS = RoutineAccess('avatar_approved_soul_style(text,text)', runtime=True)


def install_style_projection(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_approved_soul_style(target text, requested_build text DEFAULT NULL)
        RETURNS TABLE (id text, checksum text, body_hash text, parent_build text,
                       origin text, auto_learned boolean, style jsonb)
        LANGUAGE SQL STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $function$
            SELECT b.id,md5(b.document),encode(sha256(convert_to(b.document,'UTF8')),'hex'),b.parent_build,b.origin,
                EXISTS (SELECT 1 FROM style_learning_runs r
                        WHERE (r.user_id,r.build_id)=(b.user_id,b.id) AND r.mode='auto'),
                jsonb_build_object(
                    'voice',coalesce(b.document::jsonb->'voice','""'::jsonb),
                    'personality',coalesce(b.document::jsonb->'personality','""'::jsonb),
                    'expression',coalesce(b.document::jsonb->'expression','""'::jsonb),
                    'appearance',coalesce(b.document::jsonb->'appearance','""'::jsonb),
                    'boundaries',coalesce(b.document::jsonb->'boundaries','""'::jsonb),
                    'examples',coalesce(b.document::jsonb->'examples','""'::jsonb))
            FROM soul_builds b WHERE b.user_id=target AND b.status='approved'
              AND b.id=coalesce(requested_build,(SELECT a.build_id FROM active_souls a WHERE a.user_id=target))
              AND avatar_peer_metadata_allowed(target)
        $function$
    """).format(schema))
    SchemaRegistry.install_objects(connection, 'REVOKE EXECUTE ON FUNCTION avatar_approved_soul_style(text,text) FROM PUBLIC')


def install_soul_review_access(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_soul_review_pending(owner_id text, build_id text)
        RETURNS boolean LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {}, pg_temp AS $body$
            SELECT EXISTS(SELECT FROM soul_builds b WHERE b.user_id=$1 AND b.id=$2 AND b.status='pending')
        $body$;
        REVOKE EXECUTE ON FUNCTION avatar_soul_review_pending(text,text) FROM PUBLIC
    """).format(schema))
