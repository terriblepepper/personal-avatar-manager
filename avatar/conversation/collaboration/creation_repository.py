"""Persist task submissions and replay receipts within their owning transaction."""
from avatar.contracts.db import StatementSpec

REMEMBER = StatementSpec('peer.remember_request', """
    INSERT INTO agent_request_receipts(user_id,scope,request_id,fingerprint,task_id) VALUES (%s,%s,%s,%s,%s)
""")
CAPACITY = StatementSpec('peer.queue_capacity', """
    SELECT count(*) AS total, count(*) FILTER (WHERE user_id=%s) AS owned
    FROM agent_dialogues WHERE status NOT IN ('ended','failed')
""")
PREVIOUS = StatementSpec('peer.previous_request', """
    SELECT id FROM agent_dialogues WHERE user_id=%s AND request_id=%s
""")
PAIRED = StatementSpec('peer.pair_for_users', """
    SELECT id FROM agent_peer_sessions WHERE left_user_id=%s AND right_user_id=%s
""")
CREATE_PAIR = StatementSpec('peer.insert_pair', """
    INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,created_at,updated_at)
    VALUES (%s,%s,%s,%s,%s,%s)
""")
ADD_MEMBER = StatementSpec('peer.add_session_member', """
    INSERT INTO agent_session_members(session_id,user_id) VALUES (%s,%s)
    ON CONFLICT (session_id,user_id) DO NOTHING
""")
SHOW_MEMBERS = StatementSpec('peer.show_session_members', """
    UPDATE agent_session_members SET hidden=FALSE WHERE session_id=%s AND user_id=ANY(%s::text[]) AND hidden
""")
SET_ORIGIN = StatementSpec('peer.attach_origin', """
    UPDATE agent_session_members SET source_conversation_id=%s WHERE session_id=%s AND user_id=%s
""")
LIMITS = StatementSpec('peer.participants_limits', """
    SELECT user_id,max_rounds FROM agent_dialogue_preferences WHERE user_id=ANY(%s::text[])
""")
ADD_TASK = StatementSpec('peer.insert_task', """
    INSERT INTO agent_dialogues(
        id,user_id,own_aic,target_user_id,target_aic,objective,request_id,created_at,updated_at,
        status,session_id,round_limit,task_kind,shared_content,source_conversation_id,delivery_mode,accepted,message_prepared
    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
""")
TASK_MEMBER = StatementSpec('peer.add_task_member', """
    INSERT INTO agent_task_members(task_id,user_id) VALUES (%s,%s)
""")
WORKSPACE_BUSY = StatementSpec('peer.workspace_is_used', """
    SELECT 1 FROM (
        SELECT resource_conversation_id FROM agent_task_members WHERE user_id=%s AND resource_conversation_id=%s
        UNION ALL
        SELECT resource_conversation_id FROM agent_session_members WHERE user_id=%s AND resource_conversation_id=%s
    ) scopes LIMIT 1
""")
PRIVATE_DRAFT = StatementSpec('peer.private_draft', """
    SELECT 1 FROM chat_conversations WHERE id=%s AND user_id=%s AND channel='peer'
""")
LINK_WORKSPACE = StatementSpec('peer.link_draft_workspace', """
    UPDATE agent_task_members SET resource_conversation_id=%s WHERE task_id=%s AND user_id=%s
""")
FIRST_MESSAGE = StatementSpec('peer.insert_first_message', """
    INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,speaker_user_id,
        speaker_role,content,usage,created_at,state,task_action)
    VALUES (%s,%s,1,%s,%s,%s,%s,%s,'null',%s,%s,%s) RETURNING id
""")
TOUCH_PAIR = StatementSpec('peer.touch_pair', """
    UPDATE agent_peer_sessions SET updated_at=%s WHERE id=%s AND %s IN (left_user_id,right_user_id)
""")
ATTACH_FIRST_MESSAGE = StatementSpec('peer.attach_first_message', """
    UPDATE agent_task_files SET message_id=%s WHERE user_id=%s AND task_id=%s AND source_user_id=%s AND message_id IS NULL
""")
CONFIRM_DRAFT = StatementSpec('peer.confirm_draft', """
    UPDATE agent_intents SET status='confirmed',task_id=%s,document=%s WHERE user_id=%s AND id=%s
""")
TASK_SESSION = StatementSpec('peer.task_session', """
    SELECT session_id FROM agent_dialogues WHERE user_id=%s AND id=%s
""")
DRAFT_FOR_RETRY = StatementSpec('peer.draft_for_retry', """
    SELECT * FROM agent_intents WHERE user_id=%s AND status='editing' AND document::jsonb->>'retry_of'=%s
    ORDER BY created_at DESC LIMIT 1
""")
DRAFT = StatementSpec('peer.draft', """SELECT * FROM agent_intents WHERE user_id=%s AND id=%s""")
FROM_INTENT = StatementSpec('peer.task_from_intent', """
    SELECT 1 FROM agent_request_receipts WHERE user_id=%s AND task_id=%s AND scope='intent' LIMIT 1
""")
ADD_DRAFT = StatementSpec('peer.add_task_draft', """
    INSERT INTO agent_intents(id,user_id,conversation_id,document,created_at,status) VALUES (%s,%s,%s,%s,%s,'editing')
""")
UPDATE_DRAFT = StatementSpec('peer.update_task_draft', """
    UPDATE agent_intents SET document=%s WHERE user_id=%s AND id=%s
""")


def remember(db, values):
    return db.execute(REMEMBER, values)


def capacity(db, values):
    return db.query_one(CAPACITY, values)


def previous(db, values):
    return db.query_one(PREVIOUS, values)


def paired(db, values):
    return db.query_one(PAIRED, values)


def create_pair(db, values):
    return db.execute(CREATE_PAIR, values)


def add_member(db, values):
    return db.executemany(ADD_MEMBER, values)


def show_members(db, values):
    return db.execute(SHOW_MEMBERS, values)


def set_origin(db, values):
    return db.execute(SET_ORIGIN, values)


def limits(db, values):
    return db.query_all(LIMITS, values)


def add_task(db, values):
    return db.execute(ADD_TASK, values)


def task_member(db, values):
    return db.executemany(TASK_MEMBER, values)


def workspace_busy(db, values):
    return db.query_one(WORKSPACE_BUSY, values)


def private_draft(db, values):
    return db.query_one(PRIVATE_DRAFT, values)


def link_workspace(db, values):
    return db.execute(LINK_WORKSPACE, values)


def first_message(db, values):
    return db.query_one(FIRST_MESSAGE, values)


def touch_pair(db, values):
    return db.execute(TOUCH_PAIR, values)


def attach_first_message(db, values):
    return db.execute(ATTACH_FIRST_MESSAGE, values)


def confirm_draft(db, values):
    return db.execute(CONFIRM_DRAFT, values)


def task_session(db, values):
    return db.query_one(TASK_SESSION, values)


def draft_for_retry(db, values):
    return db.query_one(DRAFT_FOR_RETRY, values)


def draft(db, values):
    return db.query_one(DRAFT, values)




def from_intent(db, values):
    return db.query_one(FROM_INTENT, values)


def add_draft(db, values):
    return db.execute(ADD_DRAFT, values)


def update_draft(db, values):
    return db.execute(UPDATE_DRAFT, values)


_ADMISSION_LOCK = StatementSpec('peer.admission_lock', """
    SELECT pg_advisory_xact_lock(hashtextextended(current_schema()||':peer-task-admission',0))
""")


def lock_admission(db):
    db.query_one(_ADMISSION_LOCK)
