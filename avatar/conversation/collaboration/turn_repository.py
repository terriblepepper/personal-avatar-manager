"""Task-owned messages, execution state and delivery receipts."""
from avatar.contracts.db import StatementSpec

NEEDS_REPLY = StatementSpec('peer.needs_reply', """
    SELECT 1 FROM agent_dialogue_messages u WHERE u.user_id=%s AND u.dialogue_id=%s
      AND u.speaker_role='user' AND u.speaker_name<>'用户授权共享资料'
      AND NOT EXISTS (SELECT FROM agent_dialogue_messages a
        WHERE a.user_id=u.user_id AND a.dialogue_id=u.dialogue_id AND a.speaker_role='agent'
          AND a.speaker_aic<>%s AND a.id>u.id)
    LIMIT 1
""")
LAST_SPEAKER = StatementSpec('peer.last_speaker', """
    SELECT speaker_user_id,speaker_aic,speaker_role,speaker_name FROM agent_dialogue_messages
    WHERE user_id=%s AND dialogue_id=%s ORDER BY id DESC LIMIT 1
""")
SAVE_CHECKPOINT = StatementSpec('peer.save_checkpoint', """
    UPDATE agent_dialogues SET agent_checkpoint=%s WHERE user_id=%s AND id=%s AND revision=%s
""")
_MEMORY = """
    FROM agent_dialogues d JOIN agent_dialogue_messages m ON m.user_id=d.user_id AND m.dialogue_id=d.id
    WHERE (%s::text IS NOT NULL AND d.id=%s OR %s::text IS NULL AND d.session_id=%s AND d.delivery_mode='message')
      AND %s IN (d.user_id,d.target_user_id) AND m.id>%s
      AND NOT EXISTS (SELECT FROM agent_task_members t WHERE t.task_id=d.id AND t.user_id=%s AND t.hidden)
"""
MEMORY_ROWS = StatementSpec('peer.memory_rows', 'SELECT m.*,d.objective AS task_title ' + _MEMORY + ' ORDER BY m.id')
MEMORY_BYTES = StatementSpec('peer.memory_bytes', """
    SELECT coalesce(sum((octet_length(m.speaker_name||'：'||m.content)
      + CASE WHEN m.speaker_user_id=%s THEN octet_length(m.tool_activity) ELSE 0 END + 2)/3 + 16),0) AS bytes
""" + _MEMORY)
ACTIVITY = StatementSpec('peer.lock_turn_activity', """
    SELECT tool_activity,revision,status,next_speaker,user_id,target_user_id
    FROM agent_dialogues WHERE user_id=%s AND id=%s FOR UPDATE
""")
SAVE_ACTIVITY = StatementSpec('peer.save_turn_activity', """
    UPDATE agent_dialogues SET tool_activity=%s WHERE user_id=%s AND id=%s AND revision=%s AND status='running'
""")
SAVE_DELIVERY = StatementSpec('peer.save_delivery', """
    UPDATE agent_dialogues SET pending_file_delivery=%s WHERE user_id=%s AND id=%s AND revision=%s
""")
SET_SPEAKER = StatementSpec('peer.set_speaker', """
    UPDATE agent_dialogues SET active_speaker=%s,tool_activity='[]'
    WHERE user_id=%s AND id=%s AND revision=%s AND status='running'
""")
WAIT_FOR_INPUT = StatementSpec('peer.wait_for_input', """
    UPDATE agent_dialogues SET status='awaiting_input',waiting_reason=%s,agent_checkpoint=coalesce(agent_checkpoint,%s),
        revision=revision+1,confirmation_required=0,active_speaker='',error='',updated_at=%s
    WHERE user_id=%s AND id=%s AND revision=%s AND status='running'
""")
LOCK_TASK = StatementSpec('peer.lock_task', """
    SELECT * FROM agent_dialogues WHERE user_id=%s AND id=%s FOR UPDATE
""")
HAS_PENDING_INPUTS = StatementSpec('peer.has_pending_inputs', """
    SELECT 1 FROM agent_pending_inputs WHERE task_id=%s AND user_id=ANY(%s::text[]) AND NOT applied
      AND (message<>'' OR skill_commands<>'' OR removed_skills='[]') LIMIT 1
""")
NEXT_TURN = StatementSpec('peer.next_turn', """
    SELECT coalesce(max(turn),0)+1 AS turn FROM agent_dialogue_messages WHERE user_id=%s AND dialogue_id=%s
""")
ACCEPT_FIRST_MESSAGE = StatementSpec('peer.accept_first_message', """
    UPDATE agent_dialogue_messages SET state=%s,transport_mode=%s
    WHERE user_id=%s AND dialogue_id=%s AND turn=1 AND state='awaiting_acceptance' RETURNING id
""")
INSERT_MESSAGE = StatementSpec('peer.insert_message', """
    INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,speaker_user_id,content,
        usage,created_at,state,state_detail,tool_activity,transport_mode,task_action)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
""")
LINK_FILES = StatementSpec('peer.link_result_files', """
    UPDATE agent_task_files SET message_id=%s WHERE user_id=%s AND task_id=%s AND source_user_id=%s AND message_id IS NULL
""")
SHOW_SESSION = StatementSpec('peer.show_session_for_participants', """
    UPDATE agent_session_members SET hidden=FALSE WHERE session_id=%s AND user_id=ANY(%s::text[]) AND hidden
""")
COUNT_MESSAGES = StatementSpec('peer.count_turn_messages', """
    SELECT count(*) AS count FROM agent_dialogue_messages WHERE user_id=%s AND dialogue_id=%s AND speaker_role='agent'
""")
RECENT_MESSAGES = StatementSpec('peer.recent_turn_messages', """
    SELECT speaker_role,speaker_aic,content FROM agent_dialogue_messages
    WHERE user_id=%s AND dialogue_id=%s ORDER BY turn DESC LIMIT 4
""")
FINISH_TURN = StatementSpec('peer.finish_turn', """
    UPDATE agent_dialogues SET agent_checkpoint=%s,revision=revision+1,next_speaker=%s,rounds_done=%s,status=%s,
        waiting_reason=%s,confirmation_required=%s,message_prepared=FALSE,active_speaker='',error='',
        retry_until=to_timestamp(0),updated_at=%s WHERE user_id=%s AND id=%s AND revision=%s
""")
RESET_CONFIRMATION = StatementSpec('peer.reset_confirmation', """
    UPDATE agent_dialogues SET initiator_confirmed=CASE WHEN (%s::smallint&1)<>0 THEN FALSE ELSE initiator_confirmed END,
        target_confirmed=CASE WHEN (%s::smallint&2)<>0 THEN FALSE ELSE target_confirmed END WHERE user_id=%s AND id=%s
""")
QUEUE_NEXT = StatementSpec('peer.queue_next_turn', """
    UPDATE agent_dialogues SET status='queued',rounds_done=0 WHERE user_id=%s AND id=%s
""")
SAVE_SESSION_SUMMARY = StatementSpec('peer.save_session_summary', """
    UPDATE agent_session_members SET summary=%s,summary_through=%s WHERE session_id=%s AND user_id=%s
      AND cleared_through=%s AND summary_through=%s
""")
SAVE_TASK_SUMMARY = StatementSpec('peer.save_task_summary', """
    UPDATE agent_task_members t SET summary=%s,summary_through=%s WHERE t.task_id=%s AND t.user_id=%s
      AND NOT t.hidden AND t.summary_through=%s AND EXISTS(
        SELECT FROM agent_session_members m WHERE m.session_id=%s AND m.user_id=t.user_id AND m.cleared_through=%s
      )
""")
MESSAGE_INPUT = StatementSpec('peer.last_input_id', """
    SELECT max(id) AS last FROM agent_dialogue_messages WHERE user_id=%s AND dialogue_id=%s AND speaker_role='user'
""")
SUPPLEMENTS = StatementSpec('peer.applied_supplements', """
    SELECT message FROM agent_pending_inputs WHERE task_id=%s AND user_id=%s AND applied AND message<>'' ORDER BY id
""")
MEMBER = StatementSpec('peer.turn_member', """
    SELECT * FROM agent_session_members WHERE session_id=%s AND user_id=%s
""")
TASK_MEMBER = StatementSpec('peer.turn_task_member', """
    SELECT * FROM agent_task_members WHERE task_id=%s AND user_id=%s AND NOT hidden
""")
RESET_ACTIVITY = StatementSpec('peer.reset_activity', """
    UPDATE agent_dialogues SET tool_activity='[]',waiting_reason='',pending_file_delivery=NULL
    WHERE user_id=%s AND id=%s AND revision=%s
""")


def memory_values(session_id, task_id, through, owner):
    return task_id, task_id, task_id, session_id, owner, through, owner


def memory_rows(db, session_id, task_id, through, owner):
    return db.query_all(MEMORY_ROWS, memory_values(session_id,task_id,through,owner))


def memory_bytes(db, session_id, task_id, through, owner):
    return db.query_one(MEMORY_BYTES, (owner, *memory_values(session_id,task_id,through,owner)))['bytes']


def needs_reply(db, values):
    return db.query_one(NEEDS_REPLY, values)


def last_speaker(db, values):
    return db.query_one(LAST_SPEAKER, values)


def save_checkpoint(db, values):
    return db.execute(SAVE_CHECKPOINT, values)




def activity(db, values):
    return db.query_one(ACTIVITY, values)


def save_activity(db, values):
    return db.execute(SAVE_ACTIVITY, values)


def save_session_summary(db, values):
    return db.execute(SAVE_SESSION_SUMMARY, values)


def save_task_summary(db, values):
    return db.execute(SAVE_TASK_SUMMARY, values)


def save_delivery(db, values):
    return db.execute(SAVE_DELIVERY, values)


def set_speaker(db, values):
    return db.execute(SET_SPEAKER, values)


def wait_for_input(db, values):
    return db.execute(WAIT_FOR_INPUT, values)


def lock_task(db, values):
    return db.query_one(LOCK_TASK, values)


def has_pending_inputs(db, values):
    return db.query_one(HAS_PENDING_INPUTS, values)


def next_turn(db, values):
    return db.query_one(NEXT_TURN, values)


def accept_first_message(db, values):
    return db.query_one(ACCEPT_FIRST_MESSAGE, values)


def insert_message(db, values):
    return db.query_one(INSERT_MESSAGE, values)


def link_files(db, values):
    return db.execute(LINK_FILES, values)


def show_session(db, values):
    return db.execute(SHOW_SESSION, values)


def count_messages(db, values):
    return db.query_one(COUNT_MESSAGES, values)


def recent_messages(db, values):
    return db.query_all(RECENT_MESSAGES, values)


def finish_turn(db, values):
    return db.execute(FINISH_TURN, values)


def reset_confirmation(db, values):
    return db.execute(RESET_CONFIRMATION, values)


def queue_next(db, values):
    return db.execute(QUEUE_NEXT, values)


def member(db, values):
    return db.query_one(MEMBER, values)


def task_member(db, values):
    return db.query_one(TASK_MEMBER, values)




def reset_activity(db, values):
    return db.execute(RESET_ACTIVITY, values)


def message_input(db, values):
    return db.query_one(MESSAGE_INPUT, values)


def supplements(db, values):
    return db.query_all(SUPPLEMENTS, values)
