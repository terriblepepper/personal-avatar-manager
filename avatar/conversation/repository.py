"""Queries for caller-owned conversation metadata."""
from avatar.contracts.db import StatementSpec


SELECTED_TARGETS = StatementSpec('conversation_selected_targets', """
    SELECT a.* FROM unnest(%s::text[]) AS choices(aic)
    JOIN LATERAL avatar_public_identity(choices.aic,false) a ON a.aic=choices.aic
    WHERE a.account_status='active'
""")
CHILD_REVISIONS = StatementSpec('conversation_child_revisions', """
    SELECT parent_id,target_aic,summary_through,summary_profile_modified_at,compression_count
    FROM chat_conversations WHERE user_id=%s AND caller_id=%s AND platform='dingdang'
      AND parent_id=ANY(%s::text[])
""")
RENAME = StatementSpec('conversation_rename', """
    UPDATE chat_conversations SET title=%s,title_source='manual'
    WHERE user_id=%s AND id=%s AND caller_id=%s AND platform='web' AND parent_id IS NULL
""")

RELEASE_LEASE = StatementSpec('conversation_release_lease', """
    UPDATE chat_conversations SET lease_until=to_timestamp(0)
    WHERE user_id=%s AND id=%s AND lease_until=to_timestamp(%s)
""")

CHECK_LEASE = StatementSpec('conversation_check_lease', """
    SELECT 1 FROM chat_conversations WHERE user_id=%s AND id=%s AND lease_until=to_timestamp(%s)
""")
CLAIM_LEASE = StatementSpec('conversation_claim_lease', """
    UPDATE chat_conversations SET lease_until=to_timestamp(%s) WHERE user_id=%s AND id=%s AND lease_until<to_timestamp(%s)
""")
RENEW_LEASE = StatementSpec('conversation_renew_lease', """
    UPDATE chat_conversations SET lease_until=to_timestamp(%s) WHERE user_id=%s AND id=%s AND lease_until=to_timestamp(%s)
""")
QUEUE_DEPTHS = StatementSpec('conversation_queue_depths', """
    SELECT 'chat' AS queue, count(*) FILTER (WHERE state='queued') AS queued,
           count(*) FILTER (WHERE state='running') AS running
    FROM chat_generation_jobs WHERE state IN ('queued','running')
    UNION ALL
    SELECT 'peer', count(*) FILTER (WHERE status='queued'), count(*) FILTER (WHERE status='running')
    FROM agent_dialogues WHERE status IN ('queued','running')
    UNION ALL
    SELECT 'controls', count(*) FILTER (WHERE status='queued'), count(*) FILTER (WHERE status='running')
    FROM agent_protocol_controls WHERE status IN ('queued','running')
""")
EXPIRED_GUEST_CONVERSATIONS = StatementSpec('conversation_expired_guests', """
    SELECT id,user_id FROM chat_conversations
    WHERE platform='town-guest' AND updated_at<%s AND lease_until<to_timestamp(%s)
    ORDER BY updated_at,id LIMIT %s
""")


class ConversationRepository:
    @staticmethod
    def selected_targets(session, target_aics):
        return session.query_all(SELECTED_TARGETS, (target_aics,))

    @staticmethod
    def child_revisions(session, user_id, parent_ids):
        return session.query_all(CHILD_REVISIONS, (user_id, user_id, parent_ids))

    @staticmethod
    def rename(session, user_id, conversation_id, title):
        return session.execute(RENAME, (title, user_id, conversation_id, user_id))

    @staticmethod
    def release_lease(session, user_id, conversation_id, deadline):
        return session.execute(RELEASE_LEASE, (user_id, conversation_id, deadline))

    @staticmethod
    def has_lease(session, user_id, conversation_id, deadline):
        return bool(session.query_one(CHECK_LEASE, (user_id, conversation_id, deadline)))

    @staticmethod
    def claim_lease(session, user_id, conversation_id, until, current):
        return session.execute(CLAIM_LEASE, (until, user_id, conversation_id, current))

    @staticmethod
    def renew_lease(session, user_id, conversation_id, until, previous):
        return session.execute(RENEW_LEASE, (until, user_id, conversation_id, previous))

    @staticmethod
    def expired_guests(session, cutoff, epoch_now, limit):
        return session.query_all(EXPIRED_GUEST_CONVERSATIONS, (cutoff, epoch_now, limit))


def queue_depths(session):
    return {row['queue']: {'queued': row['queued'], 'running': row['running']}
            for row in session.query_all(QUEUE_DEPTHS)}


FIND_CONVERSATION = StatementSpec('conversation_find_owner',
    'SELECT * FROM chat_conversations WHERE user_id=%s AND id=%s')
COUNT_PLATFORM_CONVERSATIONS = StatementSpec('conversation_count_platform', """
    SELECT count(*) AS total FROM chat_conversations WHERE user_id=%s AND channel<>'peer' AND platform=%s
""")
CREATE_CONVERSATION = StatementSpec('conversation_create', """
    INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,caller_user_id,platform,
                                  title,title_source,created_at,updated_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)
    RETURNING *
""")
ACQUIRE_LEASE = StatementSpec('conversation_acquire_lease', """
    UPDATE chat_conversations SET lease_until=to_timestamp(%s)
    WHERE user_id=%s AND id=%s AND lease_until<to_timestamp(%s)
    RETURNING extract(epoch FROM lease_until)::double precision AS lease
""")
FORGET_LEASE = StatementSpec('conversation_forget_lease', """
    UPDATE chat_conversations SET lease_until=to_timestamp(0) WHERE user_id=%s AND id=%s
""")
SAVE_COMPACTION = StatementSpec('conversation_save_compaction', """
    UPDATE chat_conversations SET summary=%s,summary_profile_modified_at=%s,summary_through=%s,
        compression_count=compression_count+1,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s
""")


WEB_CONVERSATION_CHANNEL = StatementSpec('conversation_web_channel', """
    SELECT channel FROM chat_conversations WHERE user_id=%s AND id=%s AND platform='web' AND parent_id IS NULL
""")
THREAD_INTENTS = StatementSpec('conversation_thread_intents', """
    SELECT id,conversation_id,status,task_id,message_id,document
    FROM agent_intents WHERE user_id=%s AND conversation_id=%s AND message_id=ANY(%s::bigint[])
""")
THREAD_TASK_STATES = StatementSpec('conversation_thread_task_states', """
    SELECT d.id,d.user_id,d.status,d.error,d.session_id,d.delivery_mode,d.waiting_reason,d.end_reason,d.retry_until,
           EXISTS(SELECT 1 FROM agent_intents i WHERE i.user_id=d.user_id AND i.status='confirmed'
                  AND i.document::jsonb->>'retry_of'=d.id) AS retried
    FROM agent_dialogues d WHERE d.user_id=%s AND d.id=ANY(%s::text[])
""")
TASK_MEMORIES = StatementSpec('conversation_recent_task_memories', """
    SELECT content FROM agent_task_memories WHERE user_id=%s ORDER BY created_at DESC LIMIT 10
""")
COMPRESSION_COUNT = StatementSpec('conversation_compression_count',
    'SELECT compression_count FROM chat_conversations WHERE user_id=%s AND id=%s')
CONVERSATION_SETTINGS_REVISION = StatementSpec('conversation_settings_revision',
    'SELECT skills_updated_at,tools_updated_at FROM chat_conversations WHERE user_id=%s AND id=%s')
MEMORY_DESTINATION = StatementSpec('conversation_task_memory_destination', """
    SELECT id FROM chat_conversations
    WHERE user_id=%s AND platform='web' AND parent_id IS NULL AND channel<>'peer'
      AND (id=%s OR channel='assistant')
    ORDER BY CASE WHEN id=%s THEN 0 ELSE 1 END,updated_at DESC LIMIT 1
""")
TOUCH_CONVERSATION = StatementSpec('conversation_touch', """
    UPDATE chat_conversations SET updated_at=coalesce(%s::timestamptz,CURRENT_TIMESTAMP)
    WHERE user_id=%s AND id=%s
""")
SET_INTENT_MESSAGE = StatementSpec('conversation_bind_intent_message',
    'UPDATE agent_intents SET message_id=%s WHERE user_id=%s AND id=%s')


def web_channel(session, user_id, conversation_id):
    return session.query_one(WEB_CONVERSATION_CHANNEL, (user_id, conversation_id))


def thread_intents(session, user_id, conversation_id, message_ids):
    return session.query_all(THREAD_INTENTS, (user_id, conversation_id, message_ids))


def thread_task_states(session, user_id, task_ids):
    return session.query_all(THREAD_TASK_STATES, (user_id, task_ids))


def recent_task_memories(session, user_id):
    return session.query_all(TASK_MEMORIES, (user_id,))


def compression_count(session, user_id, conversation_id):
    return session.query_one(COMPRESSION_COUNT, (user_id, conversation_id))['compression_count']


def settings_revision(session, user_id, conversation_id):
    return session.query_one(CONVERSATION_SETTINGS_REVISION, (user_id, conversation_id))


def memory_destination(session, user_id, source_id):
    return session.query_one(MEMORY_DESTINATION, (user_id, source_id, source_id))


def touch_conversation(session, user_id, conversation_id, *, stamp=None):
    return session.execute(TOUCH_CONVERSATION, (stamp, user_id, conversation_id))


def bind_intent_message(session, user_id, intent_id, message_id):
    return session.execute(SET_INTENT_MESSAGE, (message_id, user_id, intent_id))


def conversation(session, user_id, conversation_id):
    return session.query_one(FIND_CONVERSATION, (user_id, conversation_id))


_LOCK_THREAD = StatementSpec('conversation.lock_thread', """
    SELECT lease_until,platform,updated_at FROM chat_conversations
    WHERE user_id=%s AND id=%s FOR UPDATE
""")
_ACTIVE_GENERATION = StatementSpec('conversation.active_generation', """
    SELECT 1 FROM chat_generation_jobs WHERE user_id=%s AND conversation_id=%s
    AND state IN ('queued','running')
""")
_CHILD_LEASE = StatementSpec('conversation.child_lease', """
    SELECT 1 FROM chat_conversations WHERE user_id=%s AND parent_id=%s AND lease_until>to_timestamp(%s)
""")
_CHILDREN = StatementSpec('conversation.children', """
    SELECT id FROM chat_conversations WHERE user_id=%s AND parent_id=%s
""")
_REMOVE_INTENTS = StatementSpec('conversation.remove_thread_intents', """
    DELETE FROM agent_intents WHERE user_id=%s AND conversation_id=ANY(%s::text[])
""")
_DELETE_CHILDREN = StatementSpec('conversation.remove_children', """
    DELETE FROM chat_conversations WHERE user_id=%s AND parent_id=%s
""")
_RETIRE_GENERATIONS = StatementSpec('conversation.retire_generations', """
    UPDATE chat_generation_jobs SET conversation_id=NULL,payload='{}',"authorization"='{}',
        state='cancelled',snapshot=%s WHERE user_id=%s AND conversation_id=%s
""")
_REMOVE_PAUSES = StatementSpec('conversation.remove_pauses', """
    DELETE FROM chat_agent_pauses WHERE user_id=%s AND conversation_id=%s
""")
_CLEAR_PARENT = StatementSpec('conversation.clear_parent', """
    UPDATE chat_conversations SET summary='',summary_through=0,
        summary_profile_modified_at='',compression_count=0,selected_aic=NULL,updated_at=%s
    WHERE user_id=%s AND id=%s
""")
_DELETE_PARENT = StatementSpec('conversation.remove_parent', """
    DELETE FROM chat_conversations WHERE user_id=%s AND id=%s
""")


def platform_conversation_count(db, owner, platform):
    return db.query_one(COUNT_PLATFORM_CONVERSATIONS, (owner, platform))['total']


def create_conversation(db, values):
    return db.query_one(CREATE_CONVERSATION, values)


def acquire_lease(db, owner, conversation, until, current):
    return db.query_one(ACQUIRE_LEASE, (until, owner, conversation, current))


def forget_lease(db, owner, conversation):
    db.execute(FORGET_LEASE, (owner, conversation))


def lock_thread(db, owner, conversation):
    return db.query_one(_LOCK_THREAD, (owner, conversation))


def active_generation(db, owner, conversation):
    return db.query_one(_ACTIVE_GENERATION, (owner, conversation))


def child_lease(db, owner, conversation, epoch):
    return db.query_one(_CHILD_LEASE, (owner, conversation, epoch))


def children(db, owner, conversation):
    return [row['id'] for row in db.query_all(_CHILDREN, (owner, conversation))]


def remove_intents(db, owner, conversations):
    db.execute(_REMOVE_INTENTS, (owner, conversations))


def remove_children(db, owner, conversation):
    db.execute(_DELETE_CHILDREN, (owner, conversation))


def clear_thread(db, owner, conversation, snapshot, stamp):
    db.execute(_RETIRE_GENERATIONS, (snapshot, owner, conversation))
    db.execute(_REMOVE_PAUSES, (owner, conversation))
    db.execute(_CLEAR_PARENT, (stamp, owner, conversation))


def remove_parent(db, owner, conversation):
    db.execute(_DELETE_PARENT, (owner, conversation))


def save_compaction(db, text, revision, through, owner, conversation):
    db.execute(SAVE_COMPACTION, (text, revision, through, owner, conversation))
