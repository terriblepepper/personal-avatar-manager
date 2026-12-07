"""Peer task and control queue persistence."""
from avatar.contracts.db import StatementSpec


_BUSY_SESSION = """
    SELECT 1 FROM agent_dialogues working
    WHERE working.session_id=d.session_id AND working.status='running'
"""
_JOB_READY = f"""
    d.status IN ('queued','awaiting_identity')
    AND (d.accepted OR d.delivery_mode='message')
    AND (d.status='queued' OR (
        d.updated_at<=CURRENT_TIMESTAMP - interval '30 seconds'
        AND d.retry_until>to_timestamp(%s)
    ))
    AND d.id<>ALL(%s::text[])
    AND NOT EXISTS ({_BUSY_SESSION})
"""
_TIMER_DUE = "status='awaiting_identity' AND retry_until<=to_timestamp(%s)"
PEER_WORK_READY = StatementSpec('peer_work_ready', f"""
    SELECT 1 FROM (
        (SELECT 1 FROM agent_dialogues WHERE {_TIMER_DUE} LIMIT 1)
        UNION ALL
        (SELECT 1 FROM agent_dialogues d WHERE {_JOB_READY} LIMIT 1)
    ) AS candidates LIMIT 1
""")
RETRY_TIMERS = StatementSpec('peer_update_due_timers', f"""
    WITH due AS (
        SELECT user_id,id,retry_until FROM agent_dialogues WHERE {_TIMER_DUE}
        ORDER BY retry_until, id LIMIT 64 FOR UPDATE SKIP LOCKED
    )
    UPDATE agent_dialogues d SET
        retry_until=CASE WHEN due.retry_until=to_timestamp(0) THEN to_timestamp(%s) ELSE d.retry_until END,
        status=CASE WHEN due.retry_until=to_timestamp(0) THEN d.status ELSE 'failed' END,
        active_speaker=CASE WHEN due.retry_until=to_timestamp(0) THEN d.active_speaker ELSE '' END,
        error=CASE WHEN due.retry_until=to_timestamp(0) THEN d.error ELSE %s END,
        updated_at=CASE WHEN due.retry_until=to_timestamp(0) THEN d.updated_at ELSE %s END
    FROM due WHERE (d.user_id,d.id)=(due.user_id,due.id)
""")
LOCK_NEXT_TASK = StatementSpec('peer_lock_next_task', f"""
    SELECT d.* FROM agent_dialogues d JOIN agent_peer_sessions s ON s.id=d.session_id
    WHERE {_JOB_READY}
    ORDER BY d.updated_at,d.created_at,d.id LIMIT 1 FOR UPDATE OF d,s SKIP LOCKED
""")
START_TASK = StatementSpec('peer_start_task', f"""
    UPDATE agent_dialogues d SET status='running',updated_at=%s
    WHERE d.user_id=%s AND d.id=%s AND NOT EXISTS ({_BUSY_SESSION})
""")
TASK_FAILURE = StatementSpec('peer_record_task_failure', """
    UPDATE agent_dialogues SET status=%s,active_speaker='',error=%s,retry_until=to_timestamp(%s),updated_at=%s
    WHERE user_id=%s AND id=%s AND status='running' AND revision=%s
""")
_CONTROL_READY = "c.status='queued' AND c.next_attempt<=to_timestamp(%s) AND (%s::text IS NULL OR c.task_id=%s)"
CONTROL_READY = StatementSpec('peer_control_ready', f"""
    SELECT 1 FROM agent_protocol_controls c WHERE {_CONTROL_READY} LIMIT 1
""")
LOCK_NEXT_CONTROL = StatementSpec('peer_lock_next_control', f"""
    SELECT d.*,c.task_id,c.action FROM agent_protocol_controls c JOIN agent_dialogues d ON d.id=c.task_id
    WHERE {_CONTROL_READY}
    ORDER BY c.next_attempt,c.task_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED
""")
START_CONTROL = StatementSpec('peer_start_control', """
    UPDATE agent_protocol_controls SET status='running' WHERE task_id=%s AND status='queued'
""")
COMPLETE_CONTROL = StatementSpec('peer_complete_control', """
    UPDATE agent_protocol_controls SET status='done',error='' WHERE task_id=%s
""")
RETRY_CONTROL = StatementSpec('peer_retry_control', """
    UPDATE agent_protocol_controls SET status='queued',next_attempt=to_timestamp(%s),error=%s
    WHERE task_id=%s AND status='running'
""")
CLAIM_XID = StatementSpec('peer_claim_xid', 'SELECT pg_current_xact_id()::text AS xid')
CLAIM_STATUS = StatementSpec('peer_claim_xid_status', 'SELECT pg_xact_status(%s::xid8) AS status')


PROTOCOL_TASK = StatementSpec('peer_protocol_task', """
    SELECT * FROM agent_dialogues WHERE id=%s AND session_id=%s
      AND (%s::text IS NULL OR %s IN (user_id,target_user_id))
""")
PROTOCOL_PAIR = StatementSpec('peer_protocol_pair', """
    SELECT left_user_id,right_user_id FROM agent_peer_sessions WHERE id=%s
""")
WIRE_MESSAGE_COUNT = StatementSpec('peer_wire_message_count', """
    SELECT count(*) AS count FROM agent_dialogue_messages
    WHERE user_id=coalesce(%s::text, (SELECT user_id FROM agent_dialogues WHERE id=%s)) AND dialogue_id=%s
""")


def protocol_task(session, task_id, session_id, user_id=None):
    return session.query_one(PROTOCOL_TASK, (task_id, session_id, user_id, user_id))


def protocol_pair(session, session_id):
    return session.query_one(PROTOCOL_PAIR, (session_id,))


def wire_message_count(session, task_id, user_id=None):
    return session.query_one(WIRE_MESSAGE_COUNT, (user_id, task_id, task_id))['count']


CLOSE_TASK = StatementSpec('peer_close_task', """
    UPDATE agent_dialogues SET status='ended',agent_checkpoint=NULL,pending_file_delivery=NULL,
        ended_at=CURRENT_TIMESTAMP,end_reason=%s,
        expires_at=CASE WHEN delivery_mode='message' THEN NULL ELSE CURRENT_TIMESTAMP+interval '7 days' END,
        active_speaker='',error='',waiting_reason='',confirmation_required=0,rejected=%s,updated_at=CURRENT_TIMESTAMP
    WHERE id=%s AND status<>'ended' RETURNING *
""")
REQUEST_CONTROL = StatementSpec('peer_request_control', """
    INSERT INTO agent_protocol_controls(user_id,task_id,action)
    VALUES(%s,%s,%s) ON CONFLICT(task_id) DO NOTHING
""")
TASK_EXPIRED_CARD = StatementSpec('peer_update_task_expired_card', """
    UPDATE agent_task_members SET expired_files=%s WHERE task_id=%s AND user_id=%s
""")
SESSION_MEMBERS = StatementSpec('peer_session_members_for_delivery', """
    SELECT user_id,cleared_through,source_conversation_id FROM agent_session_members WHERE session_id=%s
""")
TASK_CONCLUSION = StatementSpec('peer_task_last_conclusion', """
    SELECT coalesce(m.legacy_display_content,m.content) AS content,
           (m.speaker_aic=%s AND m.speaker_role='agent') AS own_conclusion
    FROM agent_dialogue_messages m
    WHERE m.user_id=%s AND m.dialogue_id=%s AND m.id>%s
    ORDER BY own_conclusion DESC,m.id DESC LIMIT 1
""")
MEMORY_DESTINATION = StatementSpec('peer_memory_destination', """
    SELECT id FROM chat_conversations
    WHERE user_id=%s AND platform='web' AND parent_id IS NULL AND channel<>'peer'
      AND (id=%s OR channel='assistant')
    ORDER BY CASE WHEN id=%s THEN 0 ELSE 1 END,updated_at DESC LIMIT 1
""")
MEMORY_RESPONDER = StatementSpec('peer_memory_responder', """
    SELECT aic,profile,last_modified_at FROM avatar_public_identity(%s,true)
""")
TOUCH_DESTINATION = StatementSpec('peer_touch_memory_destination', """
    UPDATE chat_conversations SET updated_at=CURRENT_TIMESTAMP WHERE user_id=%s AND id=%s
""")
SAVE_TASK_MEMORY = StatementSpec('peer_save_task_memory', """
    INSERT INTO agent_task_memories(user_id,session_id,task_id,content,created_at,source_message_id)
    VALUES(%s,%s,%s,%s,CURRENT_TIMESTAMP,%s)
    ON CONFLICT(user_id,task_id) DO UPDATE SET session_id=excluded.session_id,content=excluded.content,
        created_at=excluded.created_at,source_message_id=excluded.source_message_id
""")


REQUEST_RECEIPT = StatementSpec('peer_request_receipt', """
    SELECT task_id,fingerprint FROM agent_request_receipts WHERE user_id=%s AND scope=%s AND request_id=%s
""")
AWAITING_ACCEPTANCE = StatementSpec('peer_next_acceptance', """
    SELECT * FROM agent_dialogues WHERE session_id=%s AND target_user_id=%s AND status='awaiting_acceptance'
    ORDER BY created_at,id LIMIT 1 FOR UPDATE
""")
ACCEPT_TASK = StatementSpec('peer_accept_task', """
    UPDATE agent_dialogues SET accepted=true,status='queued',next_speaker=0,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND status='awaiting_acceptance'
""")
ACCEPT_SESSION = StatementSpec('peer_accept_session', """
    UPDATE agent_peer_sessions SET accepted=true,updated_at=CURRENT_TIMESTAMP WHERE id=%s
""")
READ_TASK_REQUEST = StatementSpec('peer_mark_task_request_read', """
    UPDATE agent_notifications SET read_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND task_id=%s AND kind='request' AND read_at IS NULL
""")
LOCK_TASK = StatementSpec('peer_lock_task',
    'SELECT * FROM agent_dialogues WHERE id=%s FOR UPDATE')
PENDING_TASK_INPUTS = StatementSpec('peer_pending_task_inputs', """
    SELECT id,user_id,message FROM agent_pending_inputs
    WHERE task_id=%s AND user_id IN (%s,%s) AND NOT applied ORDER BY id
""")
NEXT_TASK_TURN = StatementSpec('peer_next_task_turn', """
    SELECT COALESCE(MAX(turn),0)+1 AS turn FROM agent_dialogue_messages WHERE user_id=%s AND dialogue_id=%s
""")
INSERT_TASK_INPUT = StatementSpec('peer_insert_task_input', """
    INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,
        speaker_user_id,speaker_role,content,usage,created_at)
    VALUES(%s,%s,%s,%s,'用户补充要求',%s,'user',%s,'null',CURRENT_TIMESTAMP)
""")
ADVANCE_INPUT_TURN = StatementSpec('peer_advance_input_turn', """
    UPDATE agent_dialogues SET next_speaker=%s,
        initiator_confirmed=CASE WHEN task_kind='booking' THEN false ELSE initiator_confirmed END,
        target_confirmed=CASE WHEN task_kind='booking' THEN false ELSE target_confirmed END
    WHERE user_id=%s AND id=%s
""")
MARK_INPUT_APPLIED = StatementSpec('peer_mark_input_applied', """
    UPDATE agent_pending_inputs SET applied=true WHERE user_id=%s AND id=%s
""")


_ANSWER_TASK_QUESTION = StatementSpec('peer.answer_task_question', """UPDATE agent_dialogues SET agent_checkpoint=%s,status='queued',revision=revision+1,
                    waiting_reason='',error='',rounds_done=0,updated_at=%s
                    WHERE id=%s AND revision=%s AND status='awaiting_input' AND user_id=%s""")


_BUMP_TASK = StatementSpec('peer.bump_task', 'UPDATE agent_dialogues SET revision=revision+1 WHERE id=%s AND user_id=%s')


_CLEAR_MESSAGE_TASK_SUMMARIES = StatementSpec('peer.clear_message_task_summaries', "UPDATE agent_task_members SET summary='',summary_through=%s WHERE user_id=%s AND task_id IN (SELECT id FROM agent_dialogues WHERE session_id=%s AND delivery_mode='message')")


_CLEAR_SESSION_MEMBER = StatementSpec('peer.clear_session_member', "UPDATE agent_session_members SET hidden=%s,cleared_through=%s,summary='',summary_through=%s,cleared_at=%s WHERE session_id=%s AND user_id=%s")


_CLEAR_SESSION_MEMORIES = StatementSpec('peer.clear_session_memories', 'DELETE FROM agent_task_memories WHERE session_id=%s AND user_id=%s')


_DETACH_TASK_WORKSPACE = StatementSpec('peer.detach_task_workspace', 'UPDATE agent_task_members SET resource_conversation_id=NULL WHERE task_id=%s AND user_id=%s')


_DETACH_TASK_WORKSPACES = StatementSpec('peer.detach_task_workspaces', 'UPDATE agent_task_members SET resource_conversation_id=NULL WHERE user_id=%s AND task_id=ANY(%s::text[])')


_DROP_TASK_INPUTS = StatementSpec('peer.drop_task_inputs', 'DELETE FROM agent_pending_inputs WHERE task_id=%s AND user_id IN (%s,%s) AND NOT applied')


_HIDE_COMPLETED_SESSIONS = StatementSpec('peer.hide_completed_sessions', """UPDATE agent_session_members AS s SET hidden=true,summary='',cleared_at=%s,
                cleared_through=(SELECT coalesce(max(m.id),0) FROM agent_dialogue_messages m
                    JOIN agent_dialogues d ON d.user_id=m.user_id AND d.id=m.dialogue_id WHERE d.session_id=s.session_id),
                summary_through=0 WHERE user_id=%s AND NOT hidden
                AND NOT EXISTS(SELECT FROM agent_dialogues d WHERE d.session_id=s.session_id AND d.status<>'ended')
                RETURNING session_id,resource_conversation_id""")


_HIDE_COMPLETED_TASKS = StatementSpec('peer.hide_completed_tasks', """UPDATE agent_task_members SET hidden=true,summary='',summary_through=0,expired_files='[]'
            WHERE user_id=%s AND NOT hidden AND task_id IN (
                SELECT d.id FROM agent_dialogues d WHERE d.status='ended' AND (%s::text IS NULL OR d.session_id=%s))
            RETURNING task_id,resource_conversation_id""")


_HIDE_TASK_MEMBER = StatementSpec('peer.hide_task_member', "UPDATE agent_task_members SET hidden=true,summary='',summary_through=0,expired_files='[]' WHERE task_id=%s AND user_id=%s RETURNING resource_conversation_id")


_HIDE_TASK_NOTIFICATIONS = StatementSpec('peer.hide_task_notifications', 'UPDATE agent_notifications SET deleted_at=%s WHERE task_id=%s AND user_id=%s')


_LATEST_SESSION_MESSAGE = StatementSpec('peer.latest_session_message', 'SELECT COALESCE(MAX(m.id),0) AS last_id FROM agent_dialogue_messages m JOIN agent_dialogues d ON d.user_id=m.user_id AND d.id=m.dialogue_id WHERE d.session_id=%s')


_LEGACY_INPUT_REQUEST = StatementSpec('peer.legacy_input_request', 'SELECT task_id FROM agent_pending_inputs WHERE task_id=%s AND user_id=%s AND request_id=%s')


_LEGACY_SESSION_REQUEST = StatementSpec('peer.legacy_session_request', 'SELECT id FROM agent_dialogues WHERE user_id=%s AND request_id=%s UNION ALL SELECT p.task_id FROM agent_pending_inputs p JOIN agent_dialogues d ON d.id=p.task_id WHERE d.session_id=%s AND p.user_id=%s AND p.request_id=%s LIMIT 1')


_LOCKED_TRANSPORT_TASK = StatementSpec('peer.locked_transport_task', 'SELECT * FROM agent_dialogues WHERE id=%s AND user_id=%s AND session_id=%s FOR UPDATE')


_MEMORY_SOURCES = StatementSpec('peer.memory_sources', """SELECT source_message_id FROM agent_task_memories
                WHERE session_id=%s AND user_id=%s AND source_message_id IS NOT NULL""")


_ONGOING_TASK = StatementSpec('peer.ongoing_task', "SELECT id FROM agent_dialogues WHERE session_id=%s AND delivery_mode!='message' AND status NOT IN ('ended','failed') ORDER BY created_at,id LIMIT 1")


_PAIR_ROUND_LIMITS = StatementSpec('peer.pair_round_limits', 'SELECT * FROM agent_dialogue_preferences WHERE user_id IN (%s,%s)')


_PAUSE_TASK = StatementSpec('peer.pause_task', "UPDATE agent_dialogues SET status='paused',agent_checkpoint=%s,tool_activity='[]',revision=revision+1,active_speaker='',updated_at=%s WHERE id=%s AND user_id=%s")


_PEER_AIC = StatementSpec('peer.peer_aic', 'SELECT aic FROM avatar_public_identity(%s,true)')


_QUEUE_INPUT = StatementSpec('peer.queue_input', 'INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES(%s,%s,%s,%s)')


_RECORD_CONFIRMATION = StatementSpec('peer.record_confirmation', 'UPDATE agent_dialogues SET confirmation_required=confirmation_required&%s,confirmation_acknowledged=confirmation_acknowledged|%s WHERE id=%s AND user_id=%s')


_RELEASE_CONFIRMATION = StatementSpec('peer.release_confirmation', "UPDATE agent_dialogues SET status='queued',confirmation_required=0,waiting_reason='',rounds_done=0,updated_at=%s WHERE id=%s AND user_id=%s")


_REMAINING_CONFIRMATION = StatementSpec('peer.remaining_confirmation', 'SELECT confirmation_required FROM agent_dialogues WHERE id=%s AND user_id=%s')


_REPLACE_SESSION_SUMMARY = StatementSpec('peer.replace_session_summary', 'UPDATE agent_session_members SET summary=%s,summary_through=%s WHERE session_id=%s AND user_id=%s AND hidden=false AND cleared_through=%s AND summary_through=%s')


_REPLACE_TASK_SUMMARY = StatementSpec('peer.replace_task_summary', 'UPDATE agent_task_members SET summary=%s,summary_through=%s WHERE task_id=%s AND user_id=%s AND hidden=false AND summary_through=%s')


_REQUEUE_TASK = StatementSpec('peer.requeue_task', "UPDATE agent_dialogues SET status=%s,rounds_done=0,error='',revision=revision+1,updated_at=%s WHERE id=%s AND user_id=%s")


_SET_BOOKING = StatementSpec('peer.set_booking', "UPDATE agent_dialogues SET task_kind='booking',initiator_confirmed=false,target_confirmed=false WHERE id=%s AND user_id=%s")


_SET_ROUND_LIMIT = StatementSpec('peer.set_round_limit', 'UPDATE agent_dialogues SET round_limit=%s WHERE id=%s AND user_id=%s')


_SET_TRANSPORT = StatementSpec('peer.set_transport', "UPDATE agent_dialogues SET transport_mode=%s,error='' WHERE id=%s AND user_id=%s")


_TASK_SUMMARY = StatementSpec('peer.task_summary', 'SELECT * FROM agent_task_members WHERE task_id=%s AND user_id=%s AND hidden=false')


_TOUCH_PAIR = StatementSpec('peer.touch_pair', 'UPDATE agent_peer_sessions SET updated_at=%s WHERE id=%s')


_TRANSPORT_PAIR = StatementSpec('peer.transport_pair', 'SELECT * FROM agent_peer_sessions WHERE id=%s')


_UNFINISHED_MESSAGES = StatementSpec('peer.unfinished_messages', "SELECT 1 FROM agent_dialogues WHERE session_id=%s AND delivery_mode='message' AND status NOT IN ('ended','failed')")


def accept_session(db, params):
    return db.execute(ACCEPT_SESSION, params)


def accept_task(db, params):
    return db.execute(ACCEPT_TASK, params)


def advance_input_turn(db, params):
    return db.execute(ADVANCE_INPUT_TURN, params)


def answer_task_question(db, params):
    return db.execute(_ANSWER_TASK_QUESTION, params)


def awaiting_acceptance(db, params):
    return db.query_one(AWAITING_ACCEPTANCE, params)


def bump_task(db, params):
    return db.execute(_BUMP_TASK, params)


def clear_message_task_summaries(db, params):
    return db.execute(_CLEAR_MESSAGE_TASK_SUMMARIES, params)


def clear_session_member(db, params):
    return db.execute(_CLEAR_SESSION_MEMBER, params)


def clear_session_memories(db, params):
    return db.execute(_CLEAR_SESSION_MEMORIES, params)


def close_task(db, params):
    return db.query_one(CLOSE_TASK, params)


def detach_task_workspace(db, params):
    return db.execute(_DETACH_TASK_WORKSPACE, params)


def detach_task_workspaces(db, params):
    return db.execute(_DETACH_TASK_WORKSPACES, params)


def drop_task_inputs(db, params):
    return db.execute(_DROP_TASK_INPUTS, params)


def hide_completed_sessions(db, params):
    return db.query_all(_HIDE_COMPLETED_SESSIONS, params)


def hide_completed_tasks(db, params):
    return db.query_all(_HIDE_COMPLETED_TASKS, params)


def hide_task_member(db, params):
    return db.query_one(_HIDE_TASK_MEMBER, params)


def hide_task_notifications(db, params):
    return db.execute(_HIDE_TASK_NOTIFICATIONS, params)


def insert_task_input(db, params):
    return db.execute(INSERT_TASK_INPUT, params)


def latest_session_message(db, params):
    return db.query_one(_LATEST_SESSION_MESSAGE, params)


def legacy_input_request(db, params):
    return db.query_one(_LEGACY_INPUT_REQUEST, params)


def legacy_session_request(db, params):
    return db.query_one(_LEGACY_SESSION_REQUEST, params)


def lock_task(db, params):
    return db.query_one(LOCK_TASK, params)


def locked_transport_task(db, params):
    return db.query_one(_LOCKED_TRANSPORT_TASK, params)


def mark_input_applied(db, params):
    return db.execute(MARK_INPUT_APPLIED, params)


def memory_destination(db, params):
    return db.query_one(MEMORY_DESTINATION, params)


def memory_responder(db, params):
    return db.query_one(MEMORY_RESPONDER, params)


def memory_sources(db, params):
    return db.query_all(_MEMORY_SOURCES, params)


def next_task_turn(db, params):
    return db.query_one(NEXT_TASK_TURN, params)


def ongoing_task(db, params):
    return db.query_one(_ONGOING_TASK, params)


def pair_round_limits(db, params):
    return db.query_all(_PAIR_ROUND_LIMITS, params)


def pause_task(db, params):
    return db.execute(_PAUSE_TASK, params)


def peer_aic(db, params):
    return db.query_one(_PEER_AIC, params)


def pending_task_inputs(db, params):
    return db.query_all(PENDING_TASK_INPUTS, params)


def queue_input(db, params):
    return db.execute(_QUEUE_INPUT, params)


def read_task_request(db, params):
    return db.execute(READ_TASK_REQUEST, params)


def record_confirmation(db, params):
    return db.execute(_RECORD_CONFIRMATION, params)


def release_confirmation(db, params):
    return db.execute(_RELEASE_CONFIRMATION, params)


def remaining_confirmation(db, params):
    return db.query_one(_REMAINING_CONFIRMATION, params)


def replace_session_summary(db, params):
    return db.execute(_REPLACE_SESSION_SUMMARY, params)


def replace_task_summary(db, params):
    return db.execute(_REPLACE_TASK_SUMMARY, params)


def request_control(db, params):
    return db.execute(REQUEST_CONTROL, params)


def request_receipt(db, params):
    return db.query_one(REQUEST_RECEIPT, params)


def requeue_task(db, params):
    return db.execute(_REQUEUE_TASK, params)


def save_task_memory(db, params):
    return db.execute(SAVE_TASK_MEMORY, params)


def session_members(db, params):
    return db.query_all(SESSION_MEMBERS, params)


def set_booking(db, params):
    return db.execute(_SET_BOOKING, params)


def set_round_limit(db, params):
    return db.execute(_SET_ROUND_LIMIT, params)


def set_transport(db, params):
    return db.execute(_SET_TRANSPORT, params)


def task_conclusion(db, params):
    return db.query_one(TASK_CONCLUSION, params)


def task_expired_card(db, params):
    return db.execute(TASK_EXPIRED_CARD, params)


def task_summary(db, params):
    return db.query_one(_TASK_SUMMARY, params)


def touch_destination(db, params):
    return db.execute(TOUCH_DESTINATION, params)


def touch_pair(db, params):
    return db.execute(_TOUCH_PAIR, params)


def transport_pair(db, params):
    return db.query_one(_TRANSPORT_PAIR, params)


def unfinished_messages(db, params):
    return db.query_one(_UNFINISHED_MESSAGES, params)


def claimed_transaction(db):
    return db.query_one(CLAIM_XID)['xid']


def claim_status(db, xid):
    return db.query_one(CLAIM_STATUS, (xid,))['status']


def peer_work_ready(db, current, running):
    return db.query_one(PEER_WORK_READY, (current, current, running)) is not None


def claim_peer_task(db, current, running, *, retry_window, timeout_message, timestamp):
    db.execute(RETRY_TIMERS, (current, current + retry_window, timeout_message, timestamp))
    row = db.query_one(LOCK_NEXT_TASK, (current, running))
    if row and db.execute(START_TASK, (timestamp, row['user_id'], row['id'])):
        return row


def record_task_failure(db, task, status, error, deadline, timestamp):
    db.execute(TASK_FAILURE, (status, error, deadline, timestamp, task['user_id'],
                             task['id'], task['revision']))


def peer_control_ready(db, current, identifier):
    return db.query_one(CONTROL_READY, (current, identifier, identifier)) is not None


def claim_peer_control(db, current, identifier):
    row = db.query_one(LOCK_NEXT_CONTROL, (current, identifier, identifier))
    if row and db.execute(START_CONTROL, (row['task_id'],)):
        return row


def complete_peer_control(db, task_id):
    db.execute(COMPLETE_CONTROL, (task_id,))


def retry_peer_control(db, task_id, error, timestamp):
    db.execute(RETRY_CONTROL, (timestamp, error, task_id))
