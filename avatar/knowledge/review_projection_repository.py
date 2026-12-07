"""Knowledge-owned projections for authorized platform review queues."""
from psycopg import sql

from avatar.contracts.db import StatementSpec
from avatar.core.schema_registry import SchemaRegistry


_PENDING_SOUL_COUNT = StatementSpec('soul.pending_review_count', """
    SELECT count(*) AS total FROM soul_builds WHERE status='pending'
""")


def pending_soul_count(db):
    return db.query_one(_PENDING_SOUL_COUNT)['total']


def install_soul_review_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_review_souls()
        RETURNS TABLE(id text,user_id text,profile_snapshot text,created_at timestamptz,
                      status text,reason text,reviewed_at timestamptz,profile_revision text,origin text)
        LANGUAGE sql STABLE SECURITY INVOKER AS $body$
            SELECT b.id,b.user_id,b.profile_snapshot,b.created_at,b.status,b.reason,b.reviewed_at,b.profile_revision,b.origin
            FROM {s}.soul_builds b
            WHERE b.status IN ('pending','approved','rejected') AND b.origin NOT IN ('learning','model_refresh')
        $body$;

        DROP FUNCTION IF EXISTS {s}.avatar_pending_soul_count();
        REVOKE ALL ON FUNCTION avatar_review_souls() FROM PUBLIC
    """).format(s=schema))
