"""Persist messages by explicit account and conversation ownership."""
from avatar.contracts.db import DbSession, StatementSpec


INSERT_MESSAGE = StatementSpec('chat_message_insert', """
    INSERT INTO chat_messages (
        user_id, conversation_id, channel, role, content, created_at, profile_modified_at,
        responder_aic, responder_name, tool_events, used_skills, task_event
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING id
""")


def insert_message(
    session: DbSession,
    user_id: str,
    *,
    conversation_id: str | None = None,
    channel: str,
    role: str,
    content: str,
    created_at,
    profile_modified_at=None,
    responder_aic: str | None = None,
    responder_name: str | None = None,
    tool_events: str = '[]',
    used_skills: str = '[]',
    task_event: str = '{}',
) -> int:
    row = session.query_one(
        INSERT_MESSAGE,
        (user_id, conversation_id, channel, role, content, created_at, profile_modified_at or None,
         responder_aic, responder_name, tool_events, used_skills, task_event),
    )
    if row is None:
        raise RuntimeError('Chat message insert returned no identifier')
    return row['id']


THREAD_HISTORY = StatementSpec('conversation_thread_history', """
    SELECT * FROM (
        SELECT m.* FROM chat_messages m
        WHERE m.user_id=%s
          AND (m.conversation_id=%s OR m.conversation_id IN (
              SELECT c.id FROM chat_conversations c
              WHERE c.user_id=m.user_id AND c.caller_id=m.user_id
                AND c.parent_id=%s AND c.platform='dingdang'
          ))
          AND (m.task_event::jsonb->>'kind') IS DISTINCT FROM 'superseded'
          AND (%s::bigint IS NULL OR m.id<%s)
        ORDER BY m.id DESC LIMIT %s
    ) AS recent ORDER BY recent.id
""")
MEMORY_SIZE = StatementSpec('conversation_message_memory_size', """
    SELECT COALESCE(SUM((octet_length(content)+octet_length(tool_events)+2)/3 + 16),0) AS size
    FROM chat_messages WHERE user_id=%s AND conversation_id=%s AND profile_modified_at=%s AND id>%s
""")
RECENT_QUESTIONS = StatementSpec('conversation_recent_questions', """
    SELECT role,content FROM chat_messages
    WHERE user_id=%s AND conversation_id=%s AND role='user' ORDER BY id DESC LIMIT %s
""")
MEMORY_MESSAGES = StatementSpec('conversation_message_memory_rows', """
    SELECT id,role,content,tool_events FROM chat_messages
    WHERE user_id=%s AND conversation_id=%s AND profile_modified_at=%s AND id>%s ORDER BY id
""")
REHOME_MESSAGES = StatementSpec('conversation_rehome_messages', """
    UPDATE chat_messages SET conversation_id=%s WHERE user_id=%s AND channel=%s AND conversation_id IS NULL
""")
REMOVE_THREAD_MESSAGES = StatementSpec('conversation_remove_thread_messages', """
    DELETE FROM chat_messages m WHERE m.user_id=%s
      AND (m.conversation_id=%s OR m.conversation_id IN (
          SELECT c.id FROM chat_conversations c WHERE c.parent_id=%s AND c.user_id=m.user_id
      ))
""")
REPLACE_INTENT_MESSAGE = StatementSpec('conversation_replace_intent_message', """
    UPDATE chat_messages SET content=%s,task_event=%s
    WHERE user_id=%s AND id=%s AND conversation_id=%s AND role='assistant'
""")
FORGET_SHARED_MESSAGES = StatementSpec('conversation_delete_shared_message_projections', """
    WITH removed AS (
        DELETE FROM chat_messages WHERE user_id=%s AND id=ANY(%s::bigint[])
        RETURNING user_id,conversation_id
    )
    UPDATE chat_conversations c SET summary='',summary_through=0
    FROM removed WHERE (c.user_id,c.id)=(removed.user_id,removed.conversation_id)
""")
LIST_CONVERSATIONS = StatementSpec('conversation_list', """
    WITH conversations AS MATERIALIZED (
        SELECT * FROM chat_conversations
        WHERE user_id=%s AND channel=%s AND platform='web' AND caller_id=user_id
    ), sources AS (
        SELECT user_id,id AS parent,id AS child FROM conversations
        UNION ALL
        SELECT c.user_id,c.id,s.id FROM conversations c JOIN chat_conversations s
          ON (s.user_id,s.parent_id)=(c.user_id,c.id)
        WHERE s.caller_id=s.user_id AND s.platform='dingdang'
    ), counts AS (
        SELECT s.parent,count(*) AS messages FROM sources s JOIN chat_messages m
          ON (m.user_id,m.conversation_id)=(s.user_id,s.child)
        WHERE m.user_id=%s AND (m.task_event::jsonb->>'kind') IS DISTINCT FROM 'superseded'
        GROUP BY s.parent
    )
    SELECT c.*,coalesce(n.messages,0) AS message_count
    FROM conversations c LEFT JOIN counts n ON n.parent=c.id ORDER BY c.updated_at DESC
""")
SAVE_AUTO_TITLE = StatementSpec('conversation_save_auto_title', """
    UPDATE chat_conversations c SET title=%s,title_source='auto'
    WHERE c.user_id=%s AND c.id=%s AND c.title_source='pending'
      AND EXISTS (SELECT 1 FROM chat_messages m WHERE (m.user_id,m.conversation_id)=(c.user_id,c.id))
""")


def history(session, user_id, conversation_id, before=None, limit=100):
    return session.query_all(THREAD_HISTORY, (user_id, conversation_id, conversation_id, before, before, limit))


def memory_size(session, user_id, conversation_id, modified, through):
    return session.query_one(MEMORY_SIZE, (user_id, conversation_id, modified or None, through))['size']


def recent_questions(session, user_id, conversation_id, limit):
    return session.query_all(RECENT_QUESTIONS, (user_id, conversation_id, limit))


def memory_messages(session, user_id, conversation_id, modified, through):
    return session.query_all(MEMORY_MESSAGES, (user_id, conversation_id, modified or None, through))


def rehome_messages(session, user_id, channel, conversation_id):
    return session.execute(REHOME_MESSAGES, (conversation_id, user_id, channel))


def remove_thread_messages(session, user_id, conversation_id):
    return session.execute(REMOVE_THREAD_MESSAGES, (user_id, conversation_id, conversation_id))


def replace_intent_message(session, user_id, message_id, conversation_id, text, event):
    return session.execute(REPLACE_INTENT_MESSAGE, (text, event, user_id, message_id, conversation_id))


def forget_shared_messages(session, user_id, message_ids):
    return session.execute(FORGET_SHARED_MESSAGES, (user_id, message_ids))


def list_conversations(session, user_id, channel):
    return session.query_all(LIST_CONVERSATIONS, (user_id, channel, user_id))


def save_auto_title(session, user_id, conversation_id, title):
    return session.execute(SAVE_AUTO_TITLE, (title, user_id, conversation_id))
