"""Saved conversational artifacts attached to pauses and responses."""
from avatar.contracts.db import StatementSpec


_OUTPUTS = StatementSpec('pause.available_outputs', """
    SELECT id,filename,size,sha256,animation_metadata::jsonb->>'html_mode' AS html_mode
    FROM chat_files WHERE user_id=%s AND conversation_id=%s AND id=ANY(%s::text[])
      AND generated_message_id IS NULL AND origin='generated'
      AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
""")
_GENERATED = StatementSpec('pause.link_generated', """
    UPDATE chat_files SET generated_message_id=%s WHERE user_id=%s AND conversation_id=%s AND id=%s
""")
_INPUTS = StatementSpec('pause.link_inputs', """
    INSERT INTO chat_file_usages(user_id,message_id,file_id)
      SELECT %s,%s,id FROM unnest(%s::text[]) AS input(id)
    ON CONFLICT(user_id,message_id,file_id) DO NOTHING
""")


def saved_outputs(db, owner, conversation, ids):
    return db.query_all(_OUTPUTS, (owner, conversation, list(ids))) if ids else []


def tag_output(db, owner, conversation, identifier, message_id):
    db.execute(_GENERATED, (message_id, owner, conversation, identifier))


def link_inputs(db, owner, message_id, ids):
    if ids:
        db.execute(_INPUTS, (owner, message_id, list(ids)))
