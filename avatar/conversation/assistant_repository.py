"""Assistant parent and child conversation persistence."""
from avatar.contracts.db import StatementSpec


_CLEAR_TARGET = StatementSpec('assistant.clear_target', """
    UPDATE chat_conversations SET selected_aic=NULL WHERE user_id=%s AND id=%s AND caller_id=%s
""")
_EXISTING_CHILD = StatementSpec('assistant.existing_child', """
    SELECT id FROM chat_conversations WHERE user_id=%s AND parent_id=%s AND caller_id=%s
      AND channel='assistant' AND platform='dingdang' AND target_aic=%s ORDER BY created_at LIMIT 1
""")
_CHILD_EXISTS = StatementSpec('assistant.child_exists', """
    SELECT 1 FROM chat_conversations WHERE user_id=%s AND id=%s
""")
_BIND_PARENT = StatementSpec('assistant.bind_parent', """
    UPDATE chat_conversations SET parent_id=%s WHERE user_id=%s AND id=%s AND caller_id=%s
""")
_SELECT_TARGET = StatementSpec('assistant.select_target', """
    UPDATE chat_conversations SET selected_aic=%s,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND caller_id=%s
""")


def clear_target(db, caller_id, parent_id):
    db.execute(_CLEAR_TARGET, (caller_id, parent_id, caller_id))


def find_child(db, caller_id, parent_id, aic, candidate):
    existing = db.query_one(_EXISTING_CHILD, (caller_id, parent_id, caller_id, aic))
    if existing:
        return existing['id'], True
    return candidate, db.query_one(_CHILD_EXISTS, (caller_id, candidate)) is not None


def bind_target(db, caller_id, parent_id, child_id, aic):
    db.execute(_BIND_PARENT, (parent_id, caller_id, child_id, caller_id))
    db.execute(_SELECT_TARGET, (aic, caller_id, parent_id, caller_id))
