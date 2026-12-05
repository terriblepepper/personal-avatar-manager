"""Narrow authorizations for user-partition records that have shared readers."""
from psycopg import sql

from avatar.core.private_access import IDENTITY, OWNER

RAG_FILE_KEYS = '(SELECT owner,source_kind,file_key FROM avatar_visible_rag_files())'
RAG_VECTOR_KEYS = '(SELECT owner,collection_key,record_key FROM avatar_visible_rag_records())'

SHARED = {
    'chat_conversations': (OWNER, 'avatar_workspace_visible(conv_id)'),
    'chat_generation_jobs': (OWNER, None),
    'chat_files': (f'({OWNER} OR avatar_workspace_visible(cfile_conversation_id))',
                   'avatar_task_file_visible(cfile_id)'),
    'agent_peer_sessions': (f'{IDENTITY} IN (psess_left_user_id,psess_right_user_id)', None),
    'agent_dialogues': (f'{IDENTITY} IN (user_id,pdialog_target_user_id)', None),
    'agent_session_members': ("avatar_business_participant('session',psmem_session_id)", None),
    'agent_task_members': ("avatar_business_participant('task',ptmem_task_id)", None),
    'agent_task_files': ("avatar_business_participant('task',ptfile_task_id)", None),
    'agent_shared_workspaces': ('avatar_business_participant(pwork_scope,pwork_scope_id)', None),
    'agent_dialogue_messages': ('false', "avatar_business_participant('task',pmsg_dialogue_id)"),
    'attachments': (OWNER, "attach_visibility='public' AND attach_saved_at IS NOT NULL"),
    'file_rag_documents': (OWNER, f'(user_id,rdoc_source,rdoc_file_id) IN {RAG_FILE_KEYS}'),
    'file_rag_nodes': (OWNER, f'(user_id,rnode_source,rnode_file_id) IN {RAG_FILE_KEYS}'),
    'rag_publications': (OWNER, f'(user_id,rpub_source,rpub_file_id) IN {RAG_FILE_KEYS}'),
    'rag_lexical_records': (OWNER, f'(user_id,source,file_id) IN {RAG_FILE_KEYS}'),
    'rag_vector_records': (OWNER, f'(user_id,collection,record_id) IN {RAG_VECTOR_KEYS}'),
}
MESSAGE_WRITE = "record_kind='agent_dialogue_messages' AND avatar_business_participant('task',pmsg_dialogue_id)"


def business_policy(default_write, default_read):
    reads = {}
    for kind, (write, read) in SHARED.items():
        reads[kind] = f'CASE WHEN {OWNER} THEN true ELSE ({read}) END' if write == OWNER and read else read

    def predicate(rules, default):
        branches = ' '.join(f"WHEN '{kind}' THEN ({rule or 'false'})" for kind, rule in rules.items())
        return f'CASE record_kind {branches} ELSE ({default}) END'

    return predicate({kind: write for kind, (write, _) in SHARED.items()}, default_write), predicate(reads, default_read)


def install_business_access(connection, schema, roles):
    ns = sql.Identifier(schema)
    functions = (
        ("avatar_business_participant(scope_kind text, scope_key text, scope_owner text DEFAULT NULL, "
         "expected_state text DEFAULT NULL, scope_session text DEFAULT NULL)", f"""
            SELECT CASE
                WHEN scope_kind='task' THEN EXISTS (
                    SELECT FROM avatar_user_data d WHERE d.record_kind='agent_dialogues' AND d.pdialog_id=scope_key
                    AND d.user_id=(SELECT user_id FROM avatar_user_record_keys WHERE
                                   record_kind='agent_dialogues' AND business_key=scope_key)
                    AND {IDENTITY} IN (d.user_id,d.pdialog_target_user_id)
                    AND (scope_owner IS NULL OR scope_owner IN (d.user_id,d.pdialog_target_user_id))
                    AND (expected_state IS NULL OR d.pdialog_status=expected_state)
                    AND (scope_session IS NULL OR d.pdialog_session_id=scope_session))
                WHEN scope_kind='session' THEN EXISTS (
                    SELECT FROM avatar_user_data s WHERE s.record_kind='agent_peer_sessions' AND s.psess_id=scope_key
                    AND s.user_id=(SELECT user_id FROM avatar_user_record_keys WHERE
                                   record_kind='agent_peer_sessions' AND business_key=scope_key)
                    AND {IDENTITY} IN (s.psess_left_user_id,s.psess_right_user_id))
                ELSE false END
        """, 'text,text,text,text,text'),
        ('avatar_workspace_visible(conversation_key text)', f"""
            SELECT EXISTS (SELECT FROM avatar_user_data w
                WHERE w.record_kind='agent_shared_workspaces' AND w.pwork_conversation_id=conversation_key
                AND w.user_id=(SELECT user_id FROM avatar_user_record_keys WHERE
                               record_kind='shared-workspace-conversation' AND business_key=conversation_key)
                AND avatar_business_participant(w.pwork_scope,w.pwork_scope_id)
                AND ((w.pwork_scope='task' AND EXISTS (
                    SELECT FROM avatar_user_data m WHERE m.record_kind='agent_task_members'
                    AND m.user_id={IDENTITY} AND m.ptmem_task_id=w.pwork_scope_id AND m.ptmem_hidden=0))
                 OR (w.pwork_scope='session' AND EXISTS (
                    SELECT FROM avatar_user_data m WHERE m.record_kind='agent_session_members'
                    AND m.user_id={IDENTITY} AND m.psmem_session_id=w.pwork_scope_id AND m.psmem_hidden=0))))
        """, 'text'),
        ('avatar_task_file_visible(file_key text)', f"""
            SELECT EXISTS (SELECT FROM avatar_user_data l JOIN avatar_user_data m
                ON m.record_kind='agent_task_members' AND m.ptmem_task_id=l.ptfile_task_id
                WHERE l.record_kind='agent_task_files' AND l.ptfile_file_id=file_key
                AND m.user_id={IDENTITY} AND m.ptmem_hidden=0
                AND avatar_business_participant('task',l.ptfile_task_id))
        """, 'text'),
        ('avatar_chat_usage_visible(file_key text)', f"""
            SELECT EXISTS (SELECT FROM avatar_user_data f
                WHERE f.record_kind='chat_files' AND f.cfile_id=file_key
                AND f.user_id=(SELECT user_id FROM avatar_user_record_keys WHERE
                               record_kind='chat_files' AND business_key=file_key)
                AND (f.user_id={IDENTITY} OR avatar_workspace_visible(f.cfile_conversation_id)
                     OR avatar_task_file_visible(file_key)))
        """, 'text'),
    )
    sets = (
        ('avatar_visible_rag_files', 'owner text,source_kind text,file_key text', f"""
            SELECT f.user_id,'profile',f.attach_id FROM avatar_user_data f
            WHERE f.record_kind='attachments' AND f.attach_visibility='public' AND f.attach_saved_at IS NOT NULL
            UNION ALL
            SELECT f.user_id,'chat',f.cfile_id FROM avatar_user_data f WHERE f.record_kind='chat_files'
            AND (f.cfile_expires_at IS NULL OR avatar_utc_time(f.cfile_expires_at)>CURRENT_TIMESTAMP)
            AND (f.user_id={IDENTITY} OR avatar_workspace_visible(f.cfile_conversation_id) OR avatar_task_file_visible(f.cfile_id))
        """),
        ('avatar_visible_rag_records', 'owner text,collection_key text,record_key text', """
            SELECT n.user_id,n.rnode_collection,n.rnode_record_id
            FROM avatar_visible_rag_files() f JOIN avatar_user_data d
               ON d.record_kind='file_rag_documents'
               AND (d.user_id,d.rdoc_source,d.rdoc_file_id)=(f.owner,f.source_kind,f.file_key)
               AND d.rdoc_active_publication<>''
            JOIN avatar_user_data n ON n.record_kind='file_rag_nodes'
               AND (n.user_id,n.rnode_source,n.rnode_file_id)=(f.owner,f.source_kind,f.file_key)
        """),
    )
    # Cache plans across statements so policy checks do not repeatedly plan wide partitions.
    for definition, body, types in functions:
        name = sql.Identifier(definition.split('(',1)[0])
        connection.execute(sql.SQL("""
            CREATE OR REPLACE FUNCTION {} RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER
            SET search_path TO {},pg_temp AS $body$
            BEGIN
                RETURN ({});
            END
            $body$
        """).format(sql.SQL(definition),ns,sql.SQL(body)))
        signature = sql.SQL('{}({})').format(name,sql.SQL(types))
        connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION {} FROM PUBLIC').format(signature))
        connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION {} TO {}').format(signature,roles))
    # These sets are uncorrelated subplans. Shared file access is evaluated once per statement.
    for name, fields, body in sets:
        relation = sql.Identifier(name)
        connection.execute(sql.SQL("""
            CREATE OR REPLACE FUNCTION {}() RETURNS TABLE({}) LANGUAGE plpgsql STABLE SECURITY DEFINER
            SET search_path TO {},pg_temp AS $body$
            BEGIN
                RETURN QUERY {};
            END
            $body$
        """).format(relation,sql.SQL(fields),ns,sql.SQL(body)))
        connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION {}() FROM PUBLIC').format(relation))
        connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION {}() TO {}').format(relation,roles))
    immutable = ('id dialogue_id turn speaker_aic speaker_name content usage created_at speaker_role '
                 'task_action state_detail tool_activity legacy_display_content').split()
    compare = ['(' + ','.join(f'{row}.pmsg_{field}' for field in immutable) + ')' for row in ('NEW','OLD')]
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_validate_peer_message_update() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {},pg_temp AS $body$
        BEGIN
            IF session_user=(SELECT runtime_role FROM avatar_rls_configuration) AND {} IS DISTINCT FROM {}
            THEN
                RAISE EXCEPTION USING ERRCODE='42501',MESSAGE='Cannot edit protected peer message fields';
            END IF;
            RETURN NEW;
        END $body$
    """).format(ns,*map(sql.SQL,compare)))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_validate_peer_message_update() FROM PUBLIC')
    connection.execute("""CREATE OR REPLACE TRIGGER avatar_validate_peer_message_update BEFORE UPDATE ON avatar_user_data
        FOR EACH ROW WHEN(OLD.record_kind='agent_dialogue_messages') EXECUTE FUNCTION avatar_validate_peer_message_update()""")


def remove_business_access(connection):
    connection.execute('DROP TRIGGER IF EXISTS avatar_validate_peer_message_update ON avatar_user_data')
    connection.execute("""DROP FUNCTION IF EXISTS avatar_validate_peer_message_update(),
        avatar_visible_rag_records(), avatar_visible_rag_files(), avatar_chat_usage_visible(text),
        avatar_task_file_visible(text), avatar_workspace_visible(text),
        avatar_business_participant(text,text,text,text,text)""")
