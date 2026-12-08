"""Native PostgreSQL persistence for account-scoped inbox projections."""
from avatar.contracts.db import StatementSpec

# Index inference would require reading the recipient's notification under RLS.
_NOTIFY = StatementSpec('inbox.notify', """
    INSERT INTO agent_notifications(user_id,kind,session_id,task_id,title,content,created_at,dedupe_key,category)
    VALUES (%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,%s,%s)
    ON CONFLICT DO NOTHING
""")
_CURSOR = StatementSpec('inbox.cursor', """
    SELECT pg_current_snapshot()::text AS current, (
      SELECT activity_snapshot::text FROM agent_activity_cursors WHERE user_id=%s AND admin=%s
    ) AS previous
""")
_CHANGED = StatementSpec('inbox.changed', """
    SELECT EXISTS(SELECT 1 FROM avatar_audit_event_rows(%s,%s,%s::pg_snapshot)) AS changed
""")
_EVENTS = StatementSpec('inbox.events', """
    SELECT e.* FROM avatar_audit_event_rows(%s,%s,%s::pg_snapshot) e
    WHERE NOT EXISTS (
        SELECT FROM agent_notifications n WHERE n.user_id=%s AND n.dedupe_key='event:'||e.id
    ) ORDER BY e.id
""")
_SOUL_RESULTS = StatementSpec('inbox.soul_results', """
    SELECT DISTINCT e.user_id,e.detail FROM avatar_audit_event_rows(%s,%s,NULL::pg_snapshot) e
    JOIN agent_notifications n ON n.user_id=%s AND n.dedupe_key='event:'||e.id
    WHERE e.user_id IS NOT NULL AND e.action=ANY(%s::text[])
""")
_PROJECT = StatementSpec('inbox.project', """
    INSERT INTO agent_notifications(user_id,kind,title,content,created_at,dedupe_key,category,target_page,admin_only)
    SELECT user_id,'activity',title,content,created_at,dedupe_key,category,target_page,admin_only
    FROM unnest(%s::text[],%s::text[],%s::text[],%s::timestamptz[],%s::text[],%s::text[],%s::text[],%s::boolean[])
         WITH ORDINALITY AS item(user_id,title,content,created_at,dedupe_key,category,target_page,admin_only,ordinal)
    ORDER BY ordinal ON CONFLICT (user_id,dedupe_key) DO NOTHING
""")
_SAVE_CURSOR = StatementSpec('inbox.save_cursor', """
    INSERT INTO agent_activity_cursors(user_id,admin,activity_snapshot) VALUES (%s,%s,%s::pg_snapshot)
    ON CONFLICT (user_id) DO UPDATE SET admin=excluded.admin,activity_snapshot=excluded.activity_snapshot
""")
_VISIBLE = """
    n.user_id=%s AND n.deleted_at IS NULL AND (%s OR NOT n.admin_only)
    AND NOT (n.kind IN ('message','paused') AND EXISTS (
        SELECT FROM agent_dialogues d WHERE d.id=n.task_id AND n.user_id IN (d.user_id,d.target_user_id)
           AND d.delivery_mode<>'message'
    ))
    AND (n.kind<>'activity' OR (
        (strpos(lower(n.title),'soul')=0 AND strpos(n.title,'知识库')=0)
        OR n.title IN ('开始构建 soul','提交 soul 构建','soul 构建完成','soul 草案等待本人确认','soul 构建完成，等待审核')
    ))
    AND (n.kind<>'activity' OR n.dedupe_key IN (
        SELECT 'event:'||e.id FROM avatar_audit_event_rows(%s,%s,NULL::pg_snapshot) e
    ))
"""
_UNREAD = StatementSpec('inbox.unread', f"""
    SELECT count(*) AS total FROM agent_notifications n WHERE {_VISIBLE} AND n.read_at IS NULL
""")
_PAGE = StatementSpec('inbox.page', f"""
    WITH visible AS MATERIALIZED (
        SELECT n.id,n.kind,n.category,n.target_page,n.admin_only,n.session_id,n.task_id,
               n.title,n.content,n.created_at,n.read_at,n.user_id,
               ((%s<>'unread' OR n.read_at IS NULL) AND (%s<>'read' OR n.read_at IS NOT NULL)
                AND (%s='all' OR n.category=%s)
                AND (%s='' OR strpos(lower(n.title||' '||n.content),lower(%s))>0)) AS matched
        FROM agent_notifications n WHERE {_VISIBLE}
    ), counts AS (
        SELECT count(*) FILTER (WHERE matched) AS total,count(*) FILTER (WHERE read_at IS NULL) AS unread
        FROM visible
    ), page AS (
        SELECT total,unread,least(%s,(greatest(total,1)-1)/10*10) AS page_offset FROM counts
    )
    SELECT total,unread,page_offset,coalesce((
        SELECT jsonb_agg(to_jsonb(item) ORDER BY item.created_at DESC,item.id DESC)
        FROM (
            SELECT n.id,n.kind,n.category,n.target_page,n.admin_only,n.session_id,n.task_id,
                   n.title,n.content,n.created_at,n.read_at,
                   CASE WHEN d.rejected THEN 'rejected' WHEN d.accepted THEN 'accepted'
                        WHEN d.status='awaiting_acceptance' THEN 'pending' END AS task_request_state
            FROM visible n
            LEFT JOIN agent_dialogues d ON n.kind='request' AND d.id=n.task_id AND d.target_user_id=n.user_id
                AND d.delivery_mode<>'message' AND EXISTS (
                    SELECT FROM agent_task_members m WHERE m.task_id=d.id AND m.user_id=n.user_id AND NOT m.hidden
                )
            WHERE n.matched ORDER BY n.created_at DESC,n.id DESC
            LIMIT 10 OFFSET (SELECT page_offset FROM page)
        ) item
    ),'[]'::jsonb) AS items FROM page
""")
_SELECTED = StatementSpec('inbox.selected', f"""
    SELECT count(*) AS total FROM agent_notifications n WHERE {_VISIBLE} AND n.id=ANY(%s::bigint[])
""")
_MARK_READ = StatementSpec('inbox.mark_read', """
    UPDATE agent_notifications SET read_at=CASE WHEN %s THEN CURRENT_TIMESTAMP END
    WHERE user_id=%s AND id=ANY(%s::bigint[])
""")
_DELETE = StatementSpec('inbox.delete_selected', """
    UPDATE agent_notifications SET deleted_at=CURRENT_TIMESTAMP WHERE user_id=%s AND id=ANY(%s::bigint[])
""")
_DELETE_VISIBLE = StatementSpec('inbox.delete_visible', f"""
    UPDATE agent_notifications n SET deleted_at=CURRENT_TIMESTAMP WHERE {_VISIBLE}
""")


def notify(db, user_id, kind, session_id, task_id, title, content, key):
    db.execute(_NOTIFY, (user_id, kind, session_id, task_id, title[:160], content[:1000],
                         key, 'request' if kind == 'request' else 'chat'))


def cursor(db, user_id, admin):
    return db.query_one(_CURSOR, (user_id, admin))


def changed(db, user_id, admin, previous):
    return db.query_one(_CHANGED, (user_id, admin, previous))['changed']


def events(db, user_id, admin, previous):
    return db.query_all(_EVENTS, (user_id, admin, previous, user_id))


def soul_results(db, user_id, admin, actions):
    return {(r['user_id'], r['detail']) for r in db.query_all(_SOUL_RESULTS, (user_id, admin, user_id, list(actions)))}


def save_projection(db, user_id, admin, current, items):
    if items:
        db.execute(_PROJECT, tuple(map(list, zip(*items))))
    db.execute(_SAVE_CURSOR, (user_id, admin, current))


def unread(db, user_id, admin):
    return db.query_one(_UNREAD, (user_id, admin, user_id, admin))['total']


def page(db, user_id, admin, offset, status, category, search):
    return db.query_one(_PAGE, (status, status, category, category, search, search,
                               user_id, admin, user_id, admin, offset))


def selected_count(db, user_id, admin, identifiers):
    return db.query_one(_SELECTED, (user_id, admin, user_id, admin, identifiers))['total']


def change(db, user_id, identifiers, action):
    if action == 'delete':
        db.execute(_DELETE, (user_id, identifiers))
    else:
        db.execute(_MARK_READ, (action == 'read', user_id, identifiers))


def delete_visible(db, user_id, admin):
    return db.execute(_DELETE_VISIBLE, (user_id, admin, user_id, admin))
