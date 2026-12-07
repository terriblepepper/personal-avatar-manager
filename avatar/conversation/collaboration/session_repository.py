"""Owner-scoped collaboration reads and member transitions."""
from avatar.contracts.db import StatementSpec


def active_pair(db, owner, aic):
    return db.query_all(_ACTIVE_PAIR, (owner, aic))


_ACTIVE_PAIR = StatementSpec('peer.active_pair', """
    SELECT i.*,u.username FROM (
        SELECT p.*,0 AS side FROM avatar_public_identity(%s,true) p
        UNION ALL SELECT p.*,1 AS side FROM avatar_public_identity(%s,false) p
    ) AS i LEFT JOIN LATERAL avatar_usernames(ARRAY[i.user_id]) u ON true
    WHERE i.identity_status='active' AND i.account_status='active' ORDER BY i.side
""")
_PREFERENCES = StatementSpec('peer.preferences', """
    SELECT max_rounds FROM agent_dialogue_preferences WHERE user_id=%s
""")
_SAVE_PREFERENCES = StatementSpec('peer.save_preferences', """
    INSERT INTO agent_dialogue_preferences(user_id,max_rounds) VALUES (%s,%s)
    ON CONFLICT (user_id) DO UPDATE SET max_rounds=excluded.max_rounds
""")
_LOWER_LIMITS = StatementSpec('peer.lower_limits', """
    UPDATE agent_dialogues SET round_limit=least(round_limit,%s)
    WHERE (user_id=%s OR target_user_id=%s) AND status NOT IN ('ended','failed')
""")
_HAS_AUTO_ACCEPT = StatementSpec('peer.has_auto_accept', """
    SELECT 1 FROM agent_peer_auto_accept WHERE user_id=%s AND peer_user_id=%s
""")
_HAS_TASK = StatementSpec('peer.has_task', """
    SELECT 1 FROM agent_dialogues WHERE session_id=%s AND %s IN (user_id,target_user_id) LIMIT 1
""")
_INSERT_AUTO_ACCEPT = StatementSpec('peer.insert_auto_accept', """
    INSERT INTO agent_peer_auto_accept(user_id,peer_user_id) VALUES (%s,%s)
    ON CONFLICT (user_id,peer_user_id) DO NOTHING
""")
_DELETE_AUTO_ACCEPT = StatementSpec('peer.delete_auto_accept', """
    DELETE FROM agent_peer_auto_accept WHERE user_id=%s AND peer_user_id=%s
""")
_MEMBER = StatementSpec('peer.member', """
    SELECT s.*,m.hidden,m.cleared_through,m.cleared_at,m.summary,m.summary_through,
           m.resource_conversation_id
    FROM agent_session_members m JOIN agent_peer_sessions s ON s.id=m.session_id
    WHERE m.user_id=%s AND m.session_id=%s AND m.user_id IN (s.left_user_id,s.right_user_id)
""")
_TASK = StatementSpec('peer.member_task', """
    SELECT d.* FROM agent_dialogues d WHERE d.id=%s AND %s IN (d.user_id,d.target_user_id)
""")
_TASK_MEMBER = StatementSpec('peer.task_member', """
    SELECT summary_through,resource_conversation_id FROM agent_task_members
    WHERE task_id=%s AND user_id=%s AND NOT hidden
""")
_NEW_MESSAGES = StatementSpec('peer.has_new_messages', """
    SELECT 1 FROM agent_dialogue_messages WHERE user_id=%s AND dialogue_id=%s AND id>%s LIMIT 1
""")
_DETAILS = StatementSpec('peer.task_details', """
    SELECT d.id,c.action,m.content, EXISTS(
      SELECT 1 FROM agent_intents i WHERE i.user_id=%s AND i.status='confirmed' AND (i.document::jsonb->>'retry_of')=d.id
    ) AS retried
    FROM agent_dialogues d LEFT JOIN agent_protocol_controls c ON c.task_id=d.id AND c.user_id=d.user_id
    LEFT JOIN agent_task_memories m ON m.task_id=d.id AND m.user_id=%s
    WHERE d.id=ANY(%s::text[]) AND %s IN (d.user_id,d.target_user_id)
""")
_ALREADY_RETRIED = StatementSpec('peer.already_retried', """
    SELECT 1 FROM agent_intents WHERE user_id=%s AND status='confirmed' AND (document::jsonb->>'retry_of')=%s LIMIT 1
""")
_LOCK_WORKSPACES = StatementSpec('peer.lock_workspaces', """
    SELECT scope_id,conversation_id FROM agent_shared_workspaces w WHERE scope=%s AND scope_id=ANY(%s::text[]) AND
      ((w.scope='session' AND EXISTS (
            SELECT FROM agent_session_members m WHERE m.session_id=w.scope_id AND m.user_id=%s))
       OR (w.scope='task' AND EXISTS (
            SELECT FROM agent_task_members m WHERE m.task_id=w.scope_id AND m.user_id=%s)))
    FOR SHARE
""")
_HIDDEN_TASKS = StatementSpec('peer.hidden_tasks', """
    SELECT m.task_id FROM agent_task_members m JOIN agent_dialogues d ON d.id=m.task_id
    WHERE d.session_id=%s AND m.user_id=%s AND m.hidden ORDER BY m.task_id
""")
_IDENTITIES = StatementSpec('peer.authorized_identities', """
    SELECT p.* FROM unnest(%s::text[]) AS owners(id)
    JOIN LATERAL avatar_public_identity(owners.id,true) p ON true
""")
_AUTHORS = StatementSpec('peer.author_names', """
    SELECT u.id,u.username,p.profile::jsonb->>'name' AS name FROM avatar_usernames(%s::text[]) u
    LEFT JOIN LATERAL avatar_public_identity(u.id,true) p ON true
""")
_PAGE_MESSAGE_BASE = """
    SELECT m.*,d.objective AS task_title,d.user_id AS initiator_id,d.target_user_id AS recipient_id,
           d.own_aic AS initiator_aic,d.target_aic AS recipient_aic
    FROM agent_dialogues d JOIN agent_dialogue_messages m ON m.user_id=d.user_id AND m.dialogue_id=d.id
    WHERE d.session_id=%s AND m.id>%s AND (%s::text IS NULL AND d.delivery_mode='message' OR d.id=%s)
      AND %s IN (d.user_id,d.target_user_id)
      AND NOT EXISTS (SELECT FROM agent_task_members v WHERE v.task_id=d.id AND v.user_id=%s AND v.hidden)
"""
_PAGE_MESSAGES_AFTER = StatementSpec('peer.messages_after', _PAGE_MESSAGE_BASE + ' AND m.id>%s ORDER BY m.id LIMIT 10')
_PAGE_MESSAGES_BEFORE = StatementSpec('peer.messages_before', _PAGE_MESSAGE_BASE + ' AND m.id<%s ORDER BY m.id DESC LIMIT 10')
_PAGE_MESSAGES_TAIL = StatementSpec('peer.messages_tail', _PAGE_MESSAGE_BASE + ' ORDER BY m.id DESC LIMIT 10')
_TASKS = """
    FROM agent_dialogues d WHERE d.session_id=%s AND %s IN (d.user_id,d.target_user_id)
      AND NOT EXISTS (SELECT FROM agent_task_members m WHERE m.task_id=d.id AND m.user_id=%s AND m.hidden)
      AND (d.status<>'ended' OR %s::timestamptz IS NULL OR coalesce(d.ended_at,d.updated_at)>%s
           OR EXISTS (SELECT FROM agent_dialogue_messages m
                      WHERE m.user_id=d.user_id AND m.dialogue_id=d.id AND m.id>%s))
"""
_RECENT_TASKS = StatementSpec('peer.recent_tasks', 'SELECT d.* ' + _TASKS + ' ORDER BY d.created_at DESC,d.id DESC LIMIT 10')
_MESSAGE_TASKS = StatementSpec('peer.message_tasks', """
    SELECT * FROM agent_dialogues WHERE session_id=%s AND id=ANY(%s::text[])
      AND %s IN (user_id,target_user_id)
""")
_LATEST_CHAT = StatementSpec('peer.latest_chat', """
    SELECT d.* FROM agent_dialogues d WHERE d.session_id=%s AND d.delivery_mode='message'
      AND %s IN (d.user_id,d.target_user_id)
      AND NOT EXISTS (SELECT FROM agent_task_members m WHERE m.task_id=d.id AND m.user_id=%s AND m.hidden)
      AND (d.status<>'ended' OR %s::timestamptz IS NULL OR coalesce(d.ended_at,d.updated_at)>%s)
    ORDER BY d.updated_at DESC,d.id DESC LIMIT 1
""")
_TASK_FILTER = _TASKS + """
    AND d.delivery_mode<>'message' AND (%s='' OR strpos(lower(d.objective||' '||d.status),lower(%s))>0)
"""
_TASK_TOTAL = StatementSpec('peer.task_total', 'SELECT count(*) AS total ' + _TASK_FILTER)
_TASK_PAGE = StatementSpec('peer.task_page', 'SELECT d.* ' + _TASK_FILTER + ' ORDER BY d.created_at DESC,d.id DESC LIMIT 10 OFFSET %s')
_SESSIONS = """
    FROM agent_session_members m JOIN agent_peer_sessions s ON s.id=m.session_id
    JOIN LATERAL avatar_public_identity(
        CASE WHEN s.left_user_id=m.user_id THEN s.right_user_id ELSE s.left_user_id END,true
    ) a ON true
    WHERE m.user_id=%s AND NOT m.hidden AND m.user_id IN (s.left_user_id,s.right_user_id)
      AND (%s='' OR strpos(lower(coalesce(a.profile::jsonb->>'avatar_name','') || ' ' ||
          coalesce(a.profile::jsonb->>'name','') || ' ' || a.aic),lower(%s))>0)
"""
_SESSIONS_TOTAL = StatementSpec('peer.sessions_total', 'SELECT count(*) AS total ' + _SESSIONS)
_SESSIONS_PAGE = StatementSpec('peer.sessions_page', 'SELECT s.id ' + _SESSIONS + ' ORDER BY s.updated_at DESC,s.id LIMIT 10 OFFSET %s')
_SESSIONS_SUMMARY = StatementSpec('peer.sessions_summary', f"""
    WITH page AS (
        SELECT s.id,s.updated_at,m.cleared_through,a.profile {_SESSIONS}
        ORDER BY s.updated_at DESC,s.id LIMIT 10 OFFSET %s
    )
    SELECT p.id,p.profile,msg.content,msg.dialogue_id,msg.id AS message_id
    FROM page p LEFT JOIN LATERAL (
        SELECT * FROM (
            SELECT am.id,am.dialogue_id,am.content,am.speaker_role
            FROM agent_dialogues d JOIN agent_dialogue_messages am ON am.user_id=d.user_id AND am.dialogue_id=d.id
            WHERE d.session_id=p.id AND d.delivery_mode='message' AND am.id>p.cleared_through
              AND %s IN (d.user_id,d.target_user_id) AND NOT EXISTS (
                  SELECT FROM agent_task_members tm WHERE tm.user_id=%s AND tm.task_id=d.id AND tm.hidden
              )
            ORDER BY am.id DESC LIMIT 10
        ) recent WHERE speaker_role='agent' ORDER BY id DESC LIMIT 1
    ) msg ON true ORDER BY p.updated_at DESC,p.id
""")


def preferences(db, owner):
    row = db.query_one(_PREFERENCES, (owner,))
    return row['max_rounds'] if row else 10


def save_preferences(db, owner, value):
    db.execute(_SAVE_PREFERENCES, (owner, value))
    db.execute(_LOWER_LIMITS, (value, owner, owner))


def auto_accept_enabled(db, owner, peer):
    return db.query_one(_HAS_AUTO_ACCEPT, (owner, peer)) is not None


def auto_accept_available(db, owner, session_id):
    return db.query_one(_HAS_TASK, (session_id, owner)) is not None


def set_auto_accept(db, owner, peer, enabled):
    db.execute(_INSERT_AUTO_ACCEPT if enabled else _DELETE_AUTO_ACCEPT, (owner, peer))


def member(db, owner, identifier):
    return db.query_one(_MEMBER, (owner, identifier))


def task(db, owner, identifier):
    return db.query_one(_TASK, (identifier, owner))


def task_member(db, owner, identifier):
    return db.query_one(_TASK_MEMBER, (identifier, owner))


def has_messages_after(db, owner, task_id, message_id):
    return db.query_one(_NEW_MESSAGES, (owner, task_id, message_id)) is not None


def details(db, owner, task_ids):
    return db.query_all(_DETAILS, (owner, owner, task_ids, owner))


def already_retried(db, owner, task_id):
    return db.query_one(_ALREADY_RETRIED, (owner, task_id)) is not None


def lock_workspaces(db, owner, scope, identifiers):
    rows = db.query_all(_LOCK_WORKSPACES, (scope, identifiers, owner, owner))
    return {row['scope_id']: row['conversation_id'] for row in rows}


def hidden_tasks(db, owner, session_id):
    return [r['task_id'] for r in db.query_all(_HIDDEN_TASKS, (session_id, owner))]


def identities(db, owners):
    return {r['user_id']: r for r in db.query_all(_IDENTITIES, (list(owners),))}


def authors(db, owners):
    return {r['id']: r['name'] or r['username'] for r in db.query_all(_AUTHORS, (list(owners),))}


def page_messages(db, owner, session_id, lower, task_id, *, before=None, after=None):
    values = (session_id, lower, task_id, task_id, owner, owner)
    if after is not None:
        return db.query_all(_PAGE_MESSAGES_AFTER, (*values, after))
    if before is not None:
        return db.query_all(_PAGE_MESSAGES_BEFORE, (*values, before))
    return db.query_all(_PAGE_MESSAGES_TAIL, values)


def recent_tasks(db, owner, session_id, member):
    return db.query_all(_RECENT_TASKS, (session_id, owner, owner, member['cleared_at'],
                                      member['cleared_at'], member['cleared_through']))


def message_tasks(db, owner, session_id, ids):
    return db.query_all(_MESSAGE_TASKS, (session_id, ids, owner)) if ids else []


def latest_chat(db, owner, session_id, cleared_at):
    return db.query_one(_LATEST_CHAT, (session_id, owner, owner, cleared_at, cleared_at))


def task_page(db, owner, session_id, member, offset, search, include_items):
    values = (session_id, owner, owner, member['cleared_at'], member['cleared_at'],
              member['cleared_through'], search, search)
    total = db.query_one(_TASK_TOTAL, values)['total']
    offset = min(offset, (max(total, 1) - 1) // 10 * 10)
    return total, offset, db.query_all(_TASK_PAGE, (*values, offset)) if include_items else []


def sessions_page(db, owner, offset, search, summary):
    values = (owner, search, search)
    total = db.query_one(_SESSIONS_TOTAL, values)['total']
    offset = min(offset, (max(total, 1) - 1) // 10 * 10)
    if summary:
        return total, offset, db.query_all(_SESSIONS_SUMMARY, (*values, offset, owner, owner))
    return total, offset, db.query_all(_SESSIONS_PAGE, (*values, offset))

_FULL_PAIRS = StatementSpec('peer.full_pairs', """
    SELECT s.id,s.accepted,m.cleared_through,m.summary_through,m.resource_conversation_id AS settings,
           w.conversation_id AS workspace,a.user_id AS peer,a.aic,a.profile,own.aic AS own_aic,
           avatar_embedding_configured(a.user_id) AS embedded,avatar_embedding_configured(m.user_id) AS own_embedded,
           auto.user_id IS NOT NULL AS auto_accept,EXISTS(
               SELECT FROM agent_dialogues d WHERE d.session_id=s.id AND m.user_id IN (d.user_id,d.target_user_id)
           ) AS has_task
    FROM agent_session_members m JOIN agent_peer_sessions s ON s.id=m.session_id
    JOIN LATERAL avatar_public_identity(
        CASE WHEN s.left_user_id=m.user_id THEN s.right_user_id ELSE s.left_user_id END,true
    ) a ON true
    LEFT JOIN LATERAL avatar_public_identity(m.user_id,true) own ON true
    LEFT JOIN agent_shared_workspaces w ON w.scope='session' AND w.scope_id=s.id
    LEFT JOIN agent_peer_auto_accept auto ON auto.user_id=m.user_id AND auto.peer_user_id=a.user_id
    WHERE m.user_id=%s AND NOT m.hidden AND m.user_id IN (s.left_user_id,s.right_user_id)
      AND s.id=ANY(%s::text[]) ORDER BY array_position(%s::text[],s.id)
""")
_FULL_MESSAGES = StatementSpec('peer.full_messages', """
    SELECT tail.* FROM agent_session_members scope CROSS JOIN LATERAL (
        SELECT m.*,d.objective AS task_title,d.user_id AS initiator_id,d.target_user_id AS recipient_id,
               d.own_aic AS initiator_aic,d.target_aic AS recipient_aic
        FROM agent_dialogues d JOIN agent_dialogue_messages m ON m.dialogue_id=d.id AND m.user_id=d.user_id
        WHERE d.session_id=scope.session_id AND scope.user_id IN (d.user_id,d.target_user_id)
          AND d.delivery_mode='message' AND m.id>scope.cleared_through AND NOT EXISTS (
              SELECT FROM agent_task_members tm WHERE tm.task_id=d.id AND tm.user_id=scope.user_id AND tm.hidden
          )
        ORDER BY m.id DESC LIMIT 10
    ) tail WHERE scope.user_id=%s AND NOT scope.hidden AND scope.session_id=ANY(%s::text[])
    ORDER BY tail.id
""")
_FULL_TASKS = StatementSpec('peer.full_tasks', """
    WITH visible AS (
        SELECT d.*, (d.status<>'ended' OR m.cleared_at IS NULL OR coalesce(d.ended_at,d.updated_at)>m.cleared_at) AS fresh,
            m.cleared_through
        FROM agent_dialogues d JOIN agent_session_members m ON m.session_id=d.session_id
        WHERE m.user_id=%s AND m.user_id IN (d.user_id,d.target_user_id)
          AND NOT m.hidden AND d.session_id=ANY(%s::text[]) AND NOT EXISTS(
              SELECT FROM agent_task_members v WHERE v.task_id=d.id AND v.user_id=m.user_id AND v.hidden
          )
    ), listed AS (
        SELECT *,row_number() OVER (PARTITION BY session_id ORDER BY created_at DESC,id DESC) AS rank,
                 count(*) FILTER (WHERE delivery_mode<>'message') OVER (PARTITION BY session_id) AS total
        FROM visible v WHERE fresh OR EXISTS(
            SELECT FROM agent_dialogue_messages m WHERE m.user_id=v.user_id AND m.dialogue_id=v.id AND m.id>v.cleared_through
        )
    ), chat AS (
        SELECT DISTINCT ON (session_id) session_id,id FROM visible WHERE delivery_mode='message' AND fresh
        ORDER BY session_id,updated_at DESC,id DESC
    )
    SELECT v.*,l.rank,l.total,(c.id IS NOT NULL) AS latest_chat FROM visible v
    LEFT JOIN listed l ON l.id=v.id LEFT JOIN chat c ON c.id=v.id
    WHERE l.rank<=10 OR c.id IS NOT NULL OR v.id=ANY(%s::text[]) ORDER BY l.rank,v.id
""")


def full_pairs(db, owner, ids):
    return db.query_all(_FULL_PAIRS, (owner, ids, ids))


def full_messages(db, owner, ids):
    return db.query_all(_FULL_MESSAGES, (owner, ids))


def full_tasks(db, owner, ids, message_ids):
    return db.query_all(_FULL_TASKS, (owner, ids, list(message_ids)))

_RECORD_PAGE = StatementSpec('peer.records_page', """
    WITH membership AS MATERIALIZED (
        SELECT session_id,cleared_through,user_id FROM agent_session_members
        WHERE user_id=%s AND NOT hidden
    ), visible AS MATERIALIZED (
        SELECT d.* FROM membership m JOIN LATERAL (
            SELECT d.* FROM agent_dialogues d WHERE d.session_id=m.session_id
              AND m.user_id IN (d.user_id,d.target_user_id)
              AND (d.status<>'ended' OR EXISTS (
                  SELECT FROM agent_dialogue_messages msg
                  WHERE msg.user_id=d.user_id AND msg.dialogue_id=d.id AND msg.id>m.cleared_through
              ))
              AND (%s='' OR strpos(lower(d.objective||' '||d.status||' '||d.created_at::text),lower(%s))>0)
              OFFSET 0
        ) d ON true
    ), bounds AS (
        SELECT count(*) AS total,least(%s,(greatest(count(*),1)-1)/10*10) AS page_offset FROM visible
    )
    SELECT total,page_offset,coalesce((
        SELECT jsonb_agg(to_jsonb(d) ORDER BY d.created_at DESC,d.id DESC)
        FROM (SELECT * FROM visible ORDER BY created_at DESC,id DESC
              LIMIT 10 OFFSET (SELECT page_offset FROM bounds)) d
    ),'[]'::jsonb) AS items FROM bounds
""")


def record_page(db, owner, offset, search):
    from datetime import datetime

    result = db.query_one(_RECORD_PAGE, (owner, search, search, offset))
    for row in result['items']:
        for field in ('created_at','updated_at','ended_at','expires_at','retry_until'):
            if row[field] is not None:
                row[field] = datetime.fromisoformat(row[field])
    return result
