"""独立消息收件箱；已读和删除只改变本人消息条目，不删除会话、任务或对方数据。"""
import json
from contextlib import contextmanager
from fastapi import HTTPException
from avatar.accounts.roles import ADMIN_ROLES
from avatar.core.db import now
from avatar.core.performance import measure
from avatar.core.activity_visibility import event_scope, notification_scope, REVIEW_REQUEST


# 旧版逐条发言/暂停提醒也从收件箱隐藏；保留会话原文与单独发送消息的收件提醒。
PEER_NOTIFICATION_VISIBILITY = (
    "NOT (kind IN ('message','paused') AND COALESCE(task_id IN (SELECT avatar_inbox_hidden_tasks(?)),false))"
)


SOUL_COMPLETIONS=('soul 构建完成','soul 草案等待本人确认','soul 构建完成，等待审核')
SOUL_NOTIFICATION_VISIBILITY="(kind!='activity' OR (strpos(lower(title),'soul')=0 AND strpos(title,'知识库')=0) OR title IN ('开始构建 soul','提交 soul 构建','soul 构建完成','soul 草案等待本人确认','soul 构建完成，等待审核'))"


# 页面标识来自固定业务映射，不允许审计文本提供外部链接或任意导航目标。
def activity_page(action,management):
    if not management and ('soul' in action or '知识库' in action):return 'knowledge'
    rules=(('教师注册','accounts'),('权限','users'),('审核','reviews'),('任务','jobs'),('身份','agents'),('分身','agents'),('平台 URL','settings')) if management else (
        ('审核','history'),('申请','history'),('模型','models'),('附件','files'),('资料文件','files'),('资料','profile'),('分身','avatar'),('账户','account'),('认证','account'))
    return next((page for word,page in rules if word in action),'')


# 只在原业务事务中写通知，以幂等键防止任务重试产生重复提醒。
def notify(db,user_id,kind,session_id,task_id,title,content,key):
    db.execute('INSERT OR IGNORE INTO agent_notifications(user_id,kind,session_id,task_id,title,content,created_at,dedupe_key,category) VALUES(?,?,?,?,?,?,?,?,?)',
               (user_id,kind,session_id,task_id,title[:160],content[:1000],now(),key,'request' if kind=='request' else 'chat'))


# 从审计增量生成个人动态；角色变化时重新投影，幂等键保留已读/删除状态，降权立即隐藏管理动态。
def sync_activity(db,user_id,*,check_only=False):
    state = db.execute("""
        WITH cursor_state AS MATERIALIZED (
            SELECT *,pg_current_snapshot()::text AS current FROM avatar_activity_cursor(?)
        )
        SELECT is_admin,current,CASE WHEN is_admin=(cursor_admin<>0) THEN activity_snapshot::text END AS previous,
               CASE WHEN is_admin=(cursor_admin<>0) AND activity_snapshot IS NOT NULL THEN NOT EXISTS(
                   SELECT FROM avatar_audit_locations(?,is_admin,activity_snapshot)
               ) ELSE false END AS unchanged
        FROM cursor_state
    """, (user_id,user_id)).fetchone()
    admin, previous = state['is_admin'], state['previous']
    if state['unchanged']:
        return admin
    if check_only:
        return None
    scope, values = event_scope(user_id, admin)
    rows = db.execute(
        'SELECT e.*,' + (REVIEW_REQUEST if admin else 'false') + ' AS processing_request '
        'FROM avatar_audit_event_rows(?,?<>0,?::pg_snapshot) e '
        'WHERE ' + scope + " AND NOT EXISTS (SELECT FROM agent_notifications n "
        "WHERE n.user_id=? AND n.dedupe_key='event:'||e.id) ORDER BY e.id",
        (user_id, admin, previous, *values, user_id),
    ).fetchall()
    projected, soul_results = [], set()
    if any(row['action'] in SOUL_COMPLETIONS for row in rows):
        soul_results.update(tuple(row) for row in db.execute("""
            SELECT DISTINCT e.user_id,e.detail FROM avatar_audit_event_rows(?,?<>0,NULL::pg_snapshot) e
            JOIN agent_notifications n ON n.user_id=? AND n.dedupe_key='event:'||e.id
            WHERE e.user_id IS NOT NULL AND e.action IN (?,?,?)
        """, (user_id, admin, user_id, *SOUL_COMPLETIONS)))
    for row in rows:
        action=row['action'];management=row['user_id']!=user_id
        if action in ('上传资料附件','上传知识库素材'):
            try:
                if isinstance(json.loads(row['detail']),dict) and json.loads(row['detail']).get('upload_batch_id'):continue
            except (ValueError,TypeError):pass
        title=action
        if 'soul' in action.lower() or '知识库' in action:
            if admin and management and row['processing_request']:pass
            elif action in ('开始构建 soul','提交 soul 构建'):title='开始构建 soul'
            elif action in SOUL_COMPLETIONS:
                key = (row['user_id'], row['detail'])
                if key in soul_results:
                    continue
                soul_results.add(key)
                title='soul 构建完成'
            else:continue
        category='notification' if any(word in action for word in ('通知','审核','失败','权限','维护','登录')) else 'activity'
        if admin and management and row['processing_request']:category='request'
        page='reviews' if category=='request' else activity_page(action,management)
        content=row['actor']+' · '+row['detail']
        if action=='统一认证登录':
            try:
                device=json.loads(row['detail'])
                if isinstance(device,dict) and all(key in device for key in ('os','webview','ip')):
                    content='新设备登录提醒\nOS：'+str(device['os'])+'\n浏览器：'+str(device.get('browser','未知'))+'\nWebView / 引擎：'+str(device['webview'])+'\nIP：'+str(device['ip'])
            except (ValueError,TypeError):pass
        projected.append((user_id,title,content,row['created_at'],'event:'+str(row['id']),category,page,int(management)))
    if projected:
        db.execute("""
            INSERT INTO agent_notifications(user_id,kind,title,content,created_at,dedupe_key,category,target_page,admin_only)
            SELECT user_id,'activity',title,content,created_at,dedupe_key,category,target_page,admin_only
            FROM unnest(?::text[],?::text[],?::text[],?::text[],?::text[],?::text[],?::text[],?::bigint[])
                 WITH ORDINALITY AS item(user_id,title,content,created_at,dedupe_key,category,target_page,admin_only,ordinal)
            ORDER BY ordinal ON CONFLICT DO NOTHING
        """, tuple(list(column) for column in zip(*projected)))
    db.execute("""
        INSERT INTO agent_activity_cursors(user_id,admin,activity_snapshot)
        VALUES(?,?,?::pg_snapshot)
        ON CONFLICT(user_id,id) DO UPDATE SET admin=excluded.admin,activity_snapshot=excluded.activity_snapshot
    """, (user_id, int(admin), state['current']))
    return admin


def visible_notifications(user_id, admin):
    activity, values = notification_scope(user_id, admin)
    condition = ('user_id=? AND deleted_at IS NULL AND ' + PEER_NOTIFICATION_VISIBILITY
                 + ' AND ' + SOUL_NOTIFICATION_VISIBILITY + ' AND ' + activity)
    if not admin:
        condition += ' AND admin_only=0'
    return condition, (user_id, user_id, *values)


def count_unread(db, condition, values):
    return db.execute('SELECT COUNT(*) FROM agent_notifications WHERE ' + condition
                      + ' AND read_at IS NULL', values).fetchone()[0]


# 本人可分页读、标记或隐藏通知；管理员身份不授予其他人的收件箱权限。
class AgentInbox:
    def __init__(self,database):self.database=database

    @contextmanager
    def _synced_inbox(self, user_id):
        with self.database.connect() as db:
            # 角色、动态游标和可见消息必须来自同一快照。
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            with measure('inbox_check'):
                admin = sync_activity(db, user_id, check_only=True)
            if admin is not None:
                yield db, admin
                return
        # A concurrent reader of this inbox must not overwrite a newer projection.
        with self.database.connect(write=True, account_scope=user_id) as db:
            with measure('inbox_project'):
                admin = sync_activity(db, user_id)
            yield db, admin

    def unread_count(self, user_id):
        with self._synced_inbox(user_id) as (db, admin):
            with measure('inbox_visible'):
                return count_unread(db, *visible_notifications(user_id, admin))

    def list(self,user_id,offset=0,unread=False,status='all',category='all',search=''):
        if not 0<=offset<=2**63-1:raise HTTPException(422,'分页偏移无效')
        if status not in ('all','read','unread'):raise HTTPException(422,'消息筛选无效')
        if category not in ('all','chat','request','notification','activity') or len(search)>200:raise HTTPException(422,'消息分类或搜索无效')
        with self._synced_inbox(user_id) as (db, admin):
            base,base_values=visible_notifications(user_id,admin)
            filters, values = [], []
            if unread or status=='unread':
                filters.append('read_at IS NULL')
            elif status=='read':
                filters.append('read_at IS NOT NULL')
            if category!='all':
                filters.append('category=?')
                values.append(category)
            if search:
                filters.append("strpos(lower(title||' '||content),lower(?))>0")
                values.append(search)
            with measure('inbox_visible'):
                result = db.execute("""
                    WITH visible AS MATERIALIZED (
                        SELECT id,kind,category,target_page,admin_only,session_id,task_id,title,content,created_at,read_at,
                               user_id, """ + (' AND '.join(filters) or 'true') + """ AS matched
                        FROM agent_notifications WHERE """ + base + """
                    ), counts AS (
                        SELECT count(*) FILTER (WHERE matched) AS total,count(*) FILTER (WHERE read_at IS NULL) AS unread
                        FROM visible
                    ), page AS (
                        SELECT total,unread,least(?,(greatest(total,1)-1)/10*10) AS page_offset FROM counts
                    )
                    SELECT total,unread,page_offset,coalesce((
                        SELECT jsonb_agg(to_jsonb(item) ORDER BY avatar_utc_time(item.created_at) DESC,item.id DESC)
                        FROM (
                            SELECT id,kind,category,target_page,admin_only,session_id,task_id,title,content,created_at,read_at,
                                   CASE WHEN kind='request' THEN avatar_inbox_task_state(task_id,user_id) END AS task_request_state
                            FROM visible WHERE matched ORDER BY avatar_utc_time(created_at) DESC,id DESC
                            LIMIT 10 OFFSET (SELECT page_offset FROM page)
                        ) item
                    ),'[]'::jsonb) AS items FROM page
                """, (*values, *base_values, offset)).fetchone()
        return {'items':result['items'],'total':result['total'],'unread':result['unread'],'offset':result['page_offset'],'limit':10}

    def change(self,user_id,identifier,action):
        self.change_many(user_id,[identifier],action)
        return {'updated':True}

    # 批量操作先核验所有条目归属；混入他人或已删除消息时整批拒绝，不产生部分修改。
    def change_many(self,user_id,identifiers,action):
        if action not in ('read','unread','delete'):raise HTTPException(422,'消息操作无效')
        identifiers=list(dict.fromkeys(identifiers))
        if not 1<=len(identifiers)<=100 or any(type(i) is not int or i<=0 for i in identifiers):raise HTTPException(422,'请选择 1～100 条有效消息')
        slots=','.join('?' for _ in identifiers)
        with self.database.connect(write=True, account_scope=user_id) as db:
            admin=bool(db.execute("SELECT role IN (?,?) FROM users WHERE id=?",(*ADMIN_ROLES,user_id)).fetchone()[0])
            visible,values=visible_notifications(user_id,admin)
            if db.execute(f'SELECT COUNT(*) FROM agent_notifications WHERE {visible} AND id IN ({slots})',(*values,*identifiers)).fetchone()[0]!=len(identifiers):raise HTTPException(404,'消息不存在或无权操作')
            field='deleted_at' if action=='delete' else 'read_at'
            db.execute(f'UPDATE agent_notifications SET {field}=? WHERE user_id=? AND id IN ({slots})',(None if action=='unread' else now(),user_id,*identifiers))
        return {'updated':len(identifiers)}


    def delete_all(self,user_id):
        with self.database.connect(write=True, account_scope=user_id) as db:
            admin=sync_activity(db,user_id)
            visible,values=visible_notifications(user_id,admin)
            count=db.execute('UPDATE agent_notifications SET deleted_at=? WHERE '+visible,(now(),*values)).rowcount
        return {'deleted':count}
