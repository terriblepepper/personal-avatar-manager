"""Conversation-scoped tool settings and skill access."""
from avatar.contracts.db import StatementSpec


_OWNED = StatementSpec('tools.owned_conversation', """
    SELECT * FROM chat_conversations WHERE user_id=%s AND id=%s
      AND platform='web' AND parent_id IS NULL
""")
_UPDATE = StatementSpec('tools.save_settings', """
    UPDATE chat_conversations SET tools_config=%s,
        tools_updated_at=CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE tools_updated_at END
    WHERE user_id=%s AND id=%s
""")


def owned(db, user_id, conversation_id):
    return db.query_one(_OWNED, (user_id, conversation_id))


def save(db, owner, conversation_id, config, *, update_stamp):
    db.execute(_UPDATE, (config, update_stamp, owner, conversation_id))
