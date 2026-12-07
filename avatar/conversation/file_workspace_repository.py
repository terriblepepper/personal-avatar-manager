"""Conversation-side authorization and lifecycle for file workspaces."""
from avatar.core.schema_registry import SchemaRegistry
from datetime import UTC, datetime

from fastapi import HTTPException

from avatar.contracts.db import StatementSpec


_CONVERSATION = StatementSpec('file_workspace_conversation', """SELECT * FROM chat_conversations
    WHERE id=%s AND parent_id IS NULL AND platform='web'""")
_SHARED_SCOPE = StatementSpec('file_workspace_shared_scope', """SELECT scope,scope_id FROM agent_shared_workspaces
    WHERE user_id=%s AND conversation_id=%s""")
_PEER_TASK = StatementSpec('file_workspace_peer_task', 'SELECT status,expires_at FROM agent_dialogues WHERE id=%s')
_TASK_BY_WORKSPACE = StatementSpec('file_workspace_legacy_task', """SELECT d.status,d.expires_at FROM agent_task_members m
    JOIN agent_dialogues d ON d.id=m.task_id WHERE m.resource_conversation_id=%s AND m.user_id=%s
      AND d.delivery_mode<>'message' AND NOT m.hidden AND NOT EXISTS(
          SELECT FROM agent_session_members s WHERE s.user_id=m.user_id
            AND s.resource_conversation_id=m.resource_conversation_id)
    ORDER BY d.expires_at DESC NULLS FIRST LIMIT 1""")
_NEW = StatementSpec('create_chat_file_workspace', """INSERT INTO chat_conversations
    (id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
    VALUES(%s,%s,'peer',%s,%s,'web',%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
_SETTINGS = {}
_SET_SETTINGS = {}
_VISIBLE = {}
for scope, table, key in (('task', 'agent_task_members', 'task_id'), ('session', 'agent_session_members', 'session_id')):
    _SETTINGS[scope] = StatementSpec(f'{scope}_resource_settings', f"""SELECT resource_conversation_id
        FROM {table} WHERE {key}=%s AND user_id=%s""")
    _SET_SETTINGS[scope] = StatementSpec(f'set_{scope}_resource_settings', f"""UPDATE {table}
        SET resource_conversation_id=%s WHERE {key}=%s AND user_id=%s""")
    _VISIBLE[scope] = StatementSpec(f'visible_{scope}_file_workspace', f"""SELECT 1 FROM {table}
        WHERE {key}=%s AND user_id=%s AND NOT hidden""")
_SHARED = StatementSpec('shared_chat_file_workspace', """SELECT conversation_id FROM agent_shared_workspaces
    WHERE scope=%s AND scope_id=%s""")
_REGISTER_SHARED = StatementSpec('register_shared_file_workspace', """INSERT INTO agent_shared_workspaces
    (scope,scope_id,user_id,conversation_id) VALUES(%s,%s,%s,%s)""")
_DETACH_MESSAGES = StatementSpec('detach_archived_workspace_messages', """UPDATE chat_messages SET conversation_id=NULL
    WHERE user_id=%s AND conversation_id=%s""")
_DETACH_INTENTS = StatementSpec('drop_workspace_intents', """DELETE FROM agent_intents
    WHERE user_id=%s AND conversation_id=%s""")
_DROP = StatementSpec('drop_expired_file_workspace', 'DELETE FROM chat_conversations WHERE user_id=%s AND id=%s')


class WorkspaceRepository:
    @staticmethod
    def authorize(db, user_id, conversation_id, editable=False):
        row = db.query_one(_CONVERSATION, (conversation_id,))
        if not row:
            raise HTTPException(404, '会话不存在')
        shared = None
        if row['channel'] == 'peer':
            shared = db.query_one(_SHARED_SCOPE, (row['user_id'], conversation_id))
        if shared:
            if not db.query_one(_VISIBLE[shared['scope']], (shared['scope_id'], user_id)):
                raise HTTPException(404, '会话不存在')
        elif row['user_id'] != user_id:
            raise HTTPException(404, '会话不存在')
        now = datetime.now(UTC)
        if editable and row['lease_until'] > now:
            raise HTTPException(409, '会话正在处理，请等待回答完成')
        task = None
        if shared and shared['scope'] == 'task':
            task = db.query_one(_PEER_TASK, (shared['scope_id'],))
        elif row['channel'] == 'peer' and not shared:
            task = db.query_one(_TASK_BY_WORKSPACE, (conversation_id, user_id))
        if task and task['status'] == 'ended':
            if task['expires_at'] and task['expires_at'] <= now:
                raise HTTPException(410, '任务工作区已过期')
            if editable:
                raise HTTPException(409, '已结束任务的工作区仅可查看或转存')
        return row

    @staticmethod
    def create(db, identifier, owner, aic, title):
        db.execute(_NEW, (identifier, owner, aic, owner, title))

    @staticmethod
    def settings(db, scope, identifier, owner):
        return db.query_one(_SETTINGS[scope], (identifier, owner))

    @staticmethod
    def set_settings(db, scope, identifier, owner, conversation):
        db.execute(_SET_SETTINGS[scope], (conversation, identifier, owner))

    @staticmethod
    def shared(db, scope, scope_id):
        row = db.query_one(_SHARED, (scope, scope_id))
        return row['conversation_id'] if row else None

    @staticmethod
    def register_shared(db, scope, scope_id, owner, conversation):
        db.execute(_REGISTER_SHARED, (scope, scope_id, owner, conversation))

    @staticmethod
    def detach_messages(db, owner, conversation):
        db.execute(_DETACH_MESSAGES, (owner, conversation))

    @staticmethod
    def delete(db, owner, conversation):
        db.execute(_DETACH_INTENTS, (owner, conversation))
        db.execute(_DROP, (owner, conversation))

    @staticmethod
    def shared_attachment_ids(db, owner, conversation, files):
        statement = StatementSpec('linked_attachment_ids_in_workspace', """SELECT DISTINCT a.file_id
            FROM agent_shared_workspaces w JOIN agent_dialogues d ON (
                (w.scope='task' AND w.scope_id=d.id) OR (w.scope='session' AND w.scope_id=d.session_id))
            JOIN agent_task_files a ON a.user_id=d.user_id AND a.task_id=d.id
            WHERE w.user_id=%s AND w.conversation_id=%s AND a.file_owner_id=w.user_id AND a.file_id=ANY(%s::text[])""")
        return {row['file_id'] for row in db.query_all(statement, (owner, conversation, files))}

    @staticmethod
    def task_scope(db, task_id):
        statement = StatementSpec('task_file_workspace_scope', 'SELECT session_id,delivery_mode FROM agent_dialogues WHERE id=%s')
        return db.query_one(statement, (task_id,))

    @staticmethod
    def visible_member(db, scope, scope_id, owner):
        return db.query_one(_VISIBLE[scope], (scope_id, owner)) is not None

    @staticmethod
    def lock_for_removal(db, owner, workspace):
        statement = StatementSpec('lock_expired_workspace', """SELECT 1 FROM chat_conversations
            WHERE user_id=%s AND id=%s AND channel='peer' FOR UPDATE""")
        return db.query_one(statement, (owner, workspace)) is not None

    @staticmethod
    def has_visible_settings(db, owner, workspace):
        statement = StatementSpec('workspace_active_settings', """SELECT 1 FROM agent_task_members
            WHERE user_id=%s AND resource_conversation_id=%s AND NOT hidden
            UNION ALL SELECT 1 FROM agent_session_members
            WHERE user_id=%s AND resource_conversation_id=%s AND NOT hidden LIMIT 1""")
        return db.query_one(statement, (owner, workspace, owner, workspace)) is not None

    @staticmethod
    def unused_shared(db, scope, scope_id):
        table, key = ('agent_task_members', 'task_id') if scope == 'task' else ('agent_session_members', 'session_id')
        statement = StatementSpec(f'unused_{scope}_workspace', f"""SELECT w.user_id,w.conversation_id AS id
            FROM agent_shared_workspaces w WHERE w.scope=%s AND w.scope_id=%s
              AND NOT EXISTS(SELECT FROM {table} WHERE {key}=%s AND NOT hidden)""")
        return db.query_one(statement, (scope, scope_id, scope_id))

    @staticmethod
    def owner(db, workspace):
        statement = StatementSpec('workspace_storage_owner', 'SELECT user_id FROM chat_conversations WHERE id=%s')
        row = db.query_one(statement, (workspace,))
        return row['user_id'] if row else None

    @staticmethod
    def link_file(db, task_owner, task_id, file_owner, file_id, source_user, source_id, message_id=None):
        statement = StatementSpec('record_task_file_grant', """INSERT INTO agent_task_files
            (user_id,task_id,file_owner_id,file_id,source_user_id,source_file_id,message_id) VALUES(%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(task_id,file_id) DO NOTHING""")
        db.execute(statement, (task_owner, task_id, file_owner, file_id, source_user, source_id, message_id))

    @staticmethod
    def linked_source_files(db, task_id, source_user):
        statement = StatementSpec('verified_task_source_files', """SELECT file_id FROM agent_task_files
            WHERE task_id=%s AND source_user_id=%s""")
        return [row['file_id'] for row in db.query_all(statement, (task_id, source_user))]

    @staticmethod
    def linked_tasks(db, ids):
        statement = StatementSpec('tasks_with_linked_files', """SELECT DISTINCT task_id FROM agent_task_files
            WHERE task_id=ANY(%s::text[])""")
        return {row['task_id'] for row in db.query_all(statement, (ids,))}

    @staticmethod
    def expired_file_cards(db, task_ids, owner):
        statement = StatementSpec('expired_workspace_cards', """SELECT task_id,expired_files FROM agent_task_members
            WHERE user_id=%s AND NOT hidden AND task_id=ANY(%s::text[])""")
        return db.query_all(statement, (owner, task_ids))

    @staticmethod
    def linked_files(db, task_id):
        statement = StatementSpec('existing_task_linked_files', 'SELECT file_id FROM agent_task_files WHERE task_id=%s')
        return [row['file_id'] for row in db.query_all(statement, (task_id,))]

    @staticmethod
    def links(db, task_ids, *, message_id=None):
        statement = StatementSpec('task_message_file_links' if message_id is not None else 'task_file_links',
            'SELECT * FROM agent_task_files WHERE task_id=ANY(%s::text[])'
            + (' AND message_id=%s' if message_id is not None else ''))
        params = (task_ids, message_id) if message_id is not None else (task_ids,)
        return db.query_all(statement, params)

    @staticmethod
    def file_workspaces(db, task_ids, viewer):
        statement = StatementSpec('task_effective_file_workspace', """SELECT d.id,w.user_id AS workspace_owner,
            w.conversation_id AS shared_workspace,m.resource_conversation_id AS viewer_workspace
            FROM agent_dialogues d LEFT JOIN agent_shared_workspaces w
                ON (d.delivery_mode='message' AND w.scope='session' AND w.scope_id=d.session_id)
                    OR (d.delivery_mode<>'message' AND w.scope='task' AND w.scope_id=d.id)
            JOIN agent_task_members m ON m.task_id=d.id AND m.user_id=%s AND NOT m.hidden
                AND m.user_id IN (d.user_id,d.target_user_id)
            WHERE d.id=ANY(%s::text[])""")
        return {row['id']: row for row in db.query_all(statement, (viewer, task_ids))}

    @staticmethod
    def links_for_workspace(db, scope, scope_id):
        where = "d.id=%s AND d.delivery_mode<>'message'" if scope == 'task' else "d.session_id=%s AND d.delivery_mode='message'"
        statement = StatementSpec(f'prior_{scope}_workspace_file_links', f"""SELECT l.* FROM agent_task_files l
            JOIN agent_dialogues d ON d.user_id=l.user_id AND d.id=l.task_id WHERE {where}""")
        return db.query_all(statement, (scope_id,))

    @staticmethod
    def shared_origin_file_ids(db, owner, ids, task_id):
        statement = StatementSpec('files_granted_to_current_task', """SELECT DISTINCT file_id FROM agent_task_files
            WHERE file_owner_id=%s AND file_id=ANY(%s::text[]) AND (task_id=%s OR message_id IS NOT NULL)""")
        return {row['file_id'] for row in db.query_all(statement, (owner, ids, task_id))}

    @staticmethod
    def task_expiry_workspaces(db, task_id):
        statement = StatementSpec('task_workspaces_requiring_expiry', """SELECT
            m.user_id,m.resource_conversation_id AS conversation_id,d.expires_at
            FROM agent_task_members m JOIN agent_dialogues d ON d.id=m.task_id
            JOIN chat_conversations c ON c.id=m.resource_conversation_id AND c.user_id=m.user_id AND c.channel='peer'
            WHERE d.id=%s AND NOT EXISTS(SELECT FROM agent_session_members s
                WHERE s.user_id=c.user_id AND s.resource_conversation_id=c.id)
            UNION SELECT w.user_id,w.conversation_id,d.expires_at
            FROM agent_shared_workspaces w JOIN agent_dialogues d ON w.scope='task' AND w.scope_id=d.id
            WHERE d.id=%s""")
        return db.query_all(statement, (task_id, task_id))

    @staticmethod
    def expired_shared_workspaces(db):
        statement = StatementSpec('expired_shared_file_workspaces', """SELECT w.user_id,w.conversation_id AS id,d.id AS task_id
            FROM agent_shared_workspaces w JOIN agent_dialogues d ON w.scope='task' AND w.scope_id=d.id
            WHERE d.status='ended' AND d.expires_at<=CURRENT_TIMESTAMP
            ORDER BY d.expires_at,d.id LIMIT 10 FOR UPDATE OF w SKIP LOCKED""")
        return db.query_all(statement)

    @staticmethod
    def expired_member_workspaces(db):
        statement = StatementSpec('expired_member_file_workspaces', """SELECT m.task_id,m.user_id,m.resource_conversation_id
            FROM agent_task_members m JOIN agent_dialogues d ON d.id=m.task_id
            JOIN chat_conversations c ON c.id=m.resource_conversation_id AND c.user_id=m.user_id AND c.channel='peer'
            WHERE d.delivery_mode<>'message' AND d.status='ended' AND d.expires_at<=CURRENT_TIMESTAMP
              AND NOT EXISTS(SELECT FROM agent_session_members s WHERE s.user_id=c.user_id AND s.resource_conversation_id=c.id)
              AND NOT EXISTS(SELECT FROM agent_task_members other JOIN agent_dialogues sibling ON sibling.id=other.task_id
                    WHERE other.resource_conversation_id=m.resource_conversation_id
                      AND other.user_id=m.user_id AND other.task_id<>m.task_id
                      AND (sibling.expires_at IS NULL OR sibling.expires_at>CURRENT_TIMESTAMP))
            ORDER BY d.expires_at,d.id,m.user_id LIMIT 10 FOR UPDATE OF m SKIP LOCKED""")
        return db.query_all(statement)

    @staticmethod
    def task_members_for_archive(db, task_id):
        statement = StatementSpec('task_member_file_archive', """SELECT user_id FROM agent_task_members
            WHERE task_id=%s AND NOT hidden""")
        return [row['user_id'] for row in db.query_all(statement, (task_id,))]

    @staticmethod
    def archive_file_cards(db, task_id, owner, cards):
        statement = StatementSpec('archive_expired_file_metadata', """UPDATE agent_task_members SET expired_files=%s
            WHERE task_id=%s AND user_id=%s""")
        db.execute(statement, (cards, task_id, owner))

    @staticmethod
    def live_workspace_pairs(db, scopes):
        if not scopes:
            return set()
        owners, workspaces = zip(*sorted(scopes), strict=True)
        statement = StatementSpec('known_chat_file_workspace_pairs', """SELECT c.user_id,c.id FROM chat_conversations c
            JOIN unnest(%s::text[],%s::text[]) AS wanted(owner,id) ON wanted.owner=c.user_id AND wanted.id=c.id""")
        return {(row['user_id'], row['id']) for row in db.query_all(statement, (list(owners), list(workspaces)))}


def install_file_message_projection(connection):
    from psycopg import sql

    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""CREATE OR REPLACE FUNCTION avatar_workspace_messages(
        account text, conversation text, identifiers bigint[], lock_messages boolean)
    RETURNS TABLE(id bigint, created_at timestamptz)
    LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path TO {}, pg_temp AS $body$
    BEGIN
        IF lock_messages THEN
            RETURN QUERY SELECT m.id,m.created_at FROM chat_messages m
                WHERE m.user_id=account AND m.conversation_id=conversation
                  AND (identifiers IS NULL OR m.id=ANY(identifiers))
                ORDER BY m.id FOR SHARE;
        ELSE
            RETURN QUERY SELECT m.id,m.created_at FROM chat_messages m
                WHERE m.user_id=account AND m.conversation_id=conversation
                  AND (identifiers IS NULL OR m.id=ANY(identifiers));
        END IF;
    END $body$""").format(schema))
    SchemaRegistry.install_objects(connection, 'REVOKE EXECUTE ON FUNCTION avatar_workspace_messages(text,text,bigint[],boolean) FROM PUBLIC')
