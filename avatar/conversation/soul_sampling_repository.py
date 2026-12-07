"""Expose only the account's eligible chat evidence to Soul workflows."""
from avatar.contracts.db import StatementSpec


_CONVERSATION = StatementSpec('soul_sample_conversation', """
    SELECT id FROM chat_conversations
    WHERE user_id=%s AND id=%s AND caller_id=user_id AND platform='web' AND parent_id IS NULL
      AND channel IN ('avatar','assistant')
""")
_AVAILABLE = StatementSpec('soul_available_conversations', '''
    SELECT id FROM chat_conversations WHERE user_id=%s AND id=ANY(%s::text[])
      AND caller_id=user_id AND platform='web' AND parent_id IS NULL AND channel IN ('avatar','assistant')
''')
_SAMPLES = StatementSpec('soul_sample_messages', """
    WITH wanted AS MATERIALIZED (
        SELECT c.user_id,c.id,w.after_id FROM unnest(%s::text[],%s::bigint[]) w(id,after_id)
        JOIN chat_conversations c ON c.id=w.id AND c.user_id=%s
        WHERE c.caller_id=c.user_id AND c.platform='web' AND c.parent_id IS NULL
          AND c.channel IN ('avatar','assistant')
    ), sources AS (
        SELECT user_id,id AS parent_id,id AS conversation_id,after_id FROM wanted
        UNION ALL
        SELECT w.user_id,w.id,c.id,w.after_id FROM wanted w JOIN chat_conversations c
          ON (c.user_id,c.parent_id)=(w.user_id,w.id)
        WHERE c.caller_id=c.user_id AND c.platform='web' AND c.channel IN ('avatar','assistant')
    )
    SELECT m.id,m.content,s.parent_id AS conversation_id FROM sources s JOIN chat_messages m
      ON (m.user_id,m.conversation_id)=(s.user_id,s.conversation_id)
    WHERE m.user_id=%s AND m.role='user' AND m.channel IN ('avatar','assistant') AND m.id>s.after_id
      AND (m.task_event::jsonb->>'kind') IS NULL AND m.content ~ '[^[:space:]]'
    ORDER BY m.id LIMIT %s
""")


class SoulSamplingRepository:
    @staticmethod
    def owned_conversation(db, owner, identifier):
        return db.query_one(_CONVERSATION, (owner,identifier))

    @staticmethod
    def available(db, owner, identifiers):
        return {row['id'] for row in db.query_all(_AVAILABLE,(owner,identifiers))}

    @staticmethod
    def samples(db, owner, cursors, limit):
        if not cursors:
            return []
        return db.query_all(_SAMPLES, (list(cursors),list(cursors.values()),owner,owner,limit))
