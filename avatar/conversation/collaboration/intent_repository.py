"""Owner-scoped communication drafts and their parent conversations."""
from avatar.contracts.db import StatementSpec


_SAVE = StatementSpec('peer.intent.save', """
    INSERT INTO agent_intents(id,user_id,conversation_id,document,message_id,created_at)
    VALUES (%s,%s,%s,%s,%s,%s)
""")
_LOAD = StatementSpec('peer.intent.load', """
    SELECT i.*,c.channel FROM agent_intents i
    JOIN chat_conversations c ON c.user_id=i.user_id AND c.id=i.conversation_id
    WHERE i.user_id=%s AND i.id=%s
""")
_EDIT = StatementSpec('peer.intent.edit', """
    UPDATE agent_intents SET status='editing',document=%s WHERE user_id=%s AND id=%s
""")
_CANCEL = StatementSpec('peer.intent.cancel', """
    UPDATE agent_intents SET status='cancelled' WHERE user_id=%s AND id=%s
""")
_TOUCH = StatementSpec('peer.intent.touch_conversation', """
    UPDATE chat_conversations SET updated_at=%s WHERE user_id=%s AND id=%s
""")


def save(db, identifier, owner, conversation, document, message_id, stamp):
    db.execute(_SAVE, (identifier, owner, conversation, document, message_id, stamp))


def load(db, owner, identifier):
    return db.query_one(_LOAD, (owner, identifier))


def edit(db, owner, identifier, document):
    db.execute(_EDIT, (document, owner, identifier))


def cancel(db, owner, identifier):
    db.execute(_CANCEL, (owner, identifier))


def touch_conversation(db, owner, identifier, stamp):
    db.execute(_TOUCH, (stamp, owner, identifier))
