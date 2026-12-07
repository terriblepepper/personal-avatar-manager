"""Private conversation pauses and their generation checkpoints."""
from avatar.contracts.db import StatementSpec


_PENDING = StatementSpec('pause.pending', """
    SELECT document FROM chat_agent_pauses WHERE user_id=%s AND conversation_id=%s
""")
_PAYER = StatementSpec('pause.billing_owner', """
    SELECT state #>> '{binding,owner}' AS owner FROM agent_loop_runs
    WHERE user_id=%s AND scope='chat' AND scope_id=%s AND run_id=coalesce(
        %s::text,(SELECT document::jsonb->>'run_id' FROM chat_agent_pauses
                  WHERE user_id=%s AND conversation_id=%s))
""")
_SESSION = StatementSpec('pause.session', """
    SELECT * FROM chat_conversations WHERE user_id=%s AND id=%s AND (id=%s OR parent_id=%s)
""")
_WAITERS = StatementSpec('pause.update_waiters', """
    UPDATE chat_generation_jobs SET state=%s,snapshot=((snapshot::jsonb - 'user_question')
        || %s::jsonb)::text,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND conversation_id=%s AND state='awaiting_input'
      AND snapshot::jsonb->>'agent_pause_id'=%s
""")
_DELETE = StatementSpec('pause.delete', """
    DELETE FROM chat_agent_pauses WHERE user_id=%s AND conversation_id=%s AND pause_id=%s
""")
_SAVE = StatementSpec('pause.save', """
    INSERT INTO chat_agent_pauses(conversation_id,user_id,pause_id,document) VALUES (%s,%s,%s,%s)
    ON CONFLICT(user_id,conversation_id) DO UPDATE SET pause_id=excluded.pause_id,document=excluded.document
""")
_TOUCH = StatementSpec('pause.touch_conversation', """
    UPDATE chat_conversations SET updated_at=CURRENT_TIMESTAMP WHERE user_id=%s AND id=%s
""")


def pending(db, owner, conversation):
    return db.query_one(_PENDING, (owner, conversation))


def payer(db, owner, conversation, run_id):
    row = db.query_one(_PAYER, (owner, conversation, run_id, owner, conversation))
    return row['owner'] if row else None


def session(db, owner, identifier, parent):
    return db.query_one(_SESSION, (owner, identifier, parent, parent))


def update_waiters(db, state, change, owner, conversation, pause_id):
    db.execute(_WAITERS, (state, change, owner, conversation, pause_id))


def remove(db, owner, conversation, pause_id):
    db.execute(_DELETE, (owner, conversation, pause_id))


def save(db, owner, conversation, pause_id, document):
    db.execute(_SAVE, (conversation, owner, pause_id, document))


def touch(db, owner, conversation):
    db.execute(_TOUCH, (owner, conversation))
