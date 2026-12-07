"""Collaboration metadata access and predicates for wire retention."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql


def install_peer_retention_access(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        DROP FUNCTION IF EXISTS {schema}.avatar_peer_task_exists(text);
        DROP FUNCTION IF EXISTS {schema}.avatar_peer_wire_retained(text,text,text);

        CREATE OR REPLACE FUNCTION avatar_conversation_metadata_allowed(actor text, target text,
                active_aic text, allow_pending boolean)
        RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER
        SET search_path TO {schema}, pg_temp AS $body$
            SELECT EXISTS (SELECT FROM chat_conversations c WHERE c.user_id=$1
                              AND c.target_aic=$3 AND c.platform='dingdang')
                OR EXISTS (SELECT FROM agent_peer_sessions p JOIN agent_session_members m ON m.session_id=p.id
                    WHERE m.user_id=$1 AND NOT m.hidden AND (p.accepted OR $4)
                      AND (p.left_user_id,p.right_user_id)=(least($1,$2),greatest($1,$2)))
        $body$;

        REVOKE EXECUTE ON FUNCTION avatar_conversation_metadata_allowed(text,text,text,boolean) FROM PUBLIC
    """).format(schema=schema))

def peer_task_present(task_id):
    return f"EXISTS (SELECT FROM agent_dialogues WHERE id={task_id})"


def peer_wire_retained(local_identity, peer_identity, command_id):
    return f"""EXISTS (
        SELECT FROM agent_dialogues
        WHERE ({local_identity},{peer_identity}) IN ((own_aic,target_aic),(target_aic,own_aic))
          AND (status<>'ended' OR {command_id} IN (resume_wire,unconfirmed_wire))
    )"""
