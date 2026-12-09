"""Scoped identity-hostname occupancy lookup for ACS drafts."""
from psycopg import sql

from avatar.contracts.db import StatementSpec
from avatar.core.schema_registry import SchemaRegistry


_HOST = """lower(substring(
    CASE WHEN acs_document IS JSON OBJECT THEN acs_document::jsonb->>'webAppUrl' END
    FROM '^(?:https?://)?([^:/?#]+)'))"""
_TAKEN = StatementSpec('profile.web_app_hostname_taken',
                       'SELECT avatar_web_app_hostname_taken(%s,%s) AS taken')


class ReservedIdentityHostnames:
    def __init__(self, db, user_id, *, match_prefix=False):
        self.db = db
        self.user_id = user_id
        self.match_prefix = match_prefix

    def __contains__(self, hostname):
        label = hostname.partition('.')[0]
        return self.db.query_one(_TAKEN, (self.user_id, label if self.match_prefix else hostname))['taken']


def install_hostname_lookup(connection):
    schema = SchemaRegistry.namespace(connection)
    host_match = sql.SQL("{host}=lower($2) OR (strpos($2,'.')=0 AND split_part({host},'.',1)=lower($2))").format(host=sql.SQL(_HOST))
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE INDEX IF NOT EXISTS profiles_web_app_hostname ON {}.profiles (({}));
        CREATE INDEX IF NOT EXISTS avatars_web_app_hostname ON {}.avatars (({}))
            WHERE identity_status IN ('active','unregistering');

        CREATE OR REPLACE FUNCTION avatar_web_app_hostname_taken(owner text, hostname text)
        RETURNS boolean LANGUAGE sql STABLE STRICT SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $body$
            SELECT ($1=nullif(current_setting('avatar.user_id',true),'') OR session_user=current_user)
              AND (EXISTS(SELECT FROM {}.profiles WHERE user_id<>$1 AND ({host_match}))
                OR EXISTS(SELECT FROM {}.avatars WHERE user_id<>$1
                    AND identity_status IN ('active','unregistering') AND ({host_match})))
        $body$;

        REVOKE ALL ON FUNCTION avatar_web_app_hostname_taken(text,text) FROM PUBLIC
    """).format(schema, sql.SQL(_HOST), schema, sql.SQL(_HOST), schema, schema, host_match=host_match))
