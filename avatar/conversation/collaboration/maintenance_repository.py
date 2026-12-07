"""Bounded peer recovery and expired workspace queries."""
from avatar.contracts.db import StatementSpec


_STALE_WORKSPACES = StatementSpec('peer.stale_workspaces', """
    SELECT c.id,c.user_id FROM chat_conversations c
    JOIN agent_intents i ON i.user_id=c.user_id AND i.conversation_id=c.id
    WHERE i.task_id IS NULL AND i.document::jsonb->>'origin'='peer_task_draft'
      AND i.created_at<CURRENT_TIMESTAMP - interval '7 days'
      AND NOT EXISTS (SELECT FROM agent_task_members m
                      WHERE m.user_id=c.user_id AND m.resource_conversation_id=c.id)
      AND NOT EXISTS (SELECT FROM agent_session_members m
                      WHERE m.user_id=c.user_id AND m.resource_conversation_id=c.id)
    ORDER BY i.created_at,c.user_id,c.id LIMIT 64 FOR UPDATE OF c SKIP LOCKED
""")
_DROP_INTENTS = StatementSpec('peer.cleanup_stale_intents', """
    WITH stale AS (
        SELECT user_id,id FROM agent_intents
        WHERE created_at<CURRENT_TIMESTAMP - interval '1 day' AND message_id IS NULL AND status='pending'
        ORDER BY created_at,user_id,id LIMIT 128 FOR UPDATE SKIP LOCKED
    )
    DELETE FROM agent_intents i USING stale s WHERE (i.user_id,i.id)=(s.user_id,s.id)
""")
_DROP_MESSAGES = StatementSpec('peer.cleanup_dismissed_messages', """
    WITH dismissed AS (
        SELECT m.user_id,m.id FROM agent_dialogue_messages m
        JOIN agent_dialogues d ON d.user_id=m.user_id AND d.id=m.dialogue_id
        WHERE (d.delivery_mode='message' AND m.id<=(
                  SELECT MIN(cleared_through) FROM agent_session_members WHERE session_id=d.session_id))
           OR (d.status='ended' AND 2=(SELECT count(*) FROM agent_task_members WHERE task_id=d.id AND hidden))
        ORDER BY m.id LIMIT 256 FOR UPDATE OF m SKIP LOCKED
    )
    DELETE FROM agent_dialogue_messages m USING dismissed d WHERE (m.user_id,m.id)=(d.user_id,d.id)
""")
_CLOSED_TASKS = StatementSpec('peer.historical_completed_tasks', """
    SELECT d.user_id,d.id,m.state_detail FROM agent_dialogues d
    JOIN LATERAL (
        SELECT state,state_detail,task_action,legacy_display_content FROM agent_dialogue_messages
        WHERE user_id=d.user_id AND dialogue_id=d.id ORDER BY id DESC LIMIT 1
    ) m ON true
    WHERE d.delivery_mode<>'message' AND d.status IN ('queued','paused','awaiting_identity')
      AND m.legacy_display_content IS NOT NULL AND m.state='ended' AND m.task_action='end_task'
      AND NOT EXISTS(SELECT FROM agent_pending_inputs WHERE task_id=d.id AND NOT applied)
    ORDER BY d.user_id,d.id FOR UPDATE OF d
""")
_RUNNING_TASKS = StatementSpec('peer.interrupted_tasks', """
    SELECT * FROM agent_dialogues WHERE status='running' ORDER BY user_id,id FOR UPDATE
""")
_RECOVER_TASK = StatementSpec('peer.restore_interrupted_task', """
    UPDATE agent_dialogues SET status=%s,agent_checkpoint=%s,active_speaker='',error=%s,
        resume_wire=%s,unconfirmed_wire=%s
    WHERE user_id=%s AND id=%s AND status='running'
""")
_RECOVER_CONTROLS = StatementSpec('peer.restore_interrupted_controls', """
    UPDATE agent_protocol_controls SET status='queued' WHERE status='running'
""")


def stale_workspaces(db):
    return db.query_all(_STALE_WORKSPACES)


def prune(db):
    db.execute(_DROP_INTENTS)
    db.execute(_DROP_MESSAGES)


def historical_completed_tasks(db):
    return db.query_all(_CLOSED_TASKS)


def running_tasks(db):
    return db.query_all(_RUNNING_TASKS)


def recover_task(db, owner, task_id, status, checkpoint, error, resume_wire, unconfirmed_wire):
    db.execute(_RECOVER_TASK, (status, checkpoint, error, resume_wire, unconfirmed_wire, owner, task_id))


def recover_controls(db):
    db.execute(_RECOVER_CONTROLS)
