"""独立消息收件箱；已读和删除只改变本人消息条目，不删除会话、任务或对方数据。"""
import json
from contextlib import contextmanager
from fastapi import HTTPException
from avatar.accounts.repository import AccountRepository
from avatar.accounts.roles import ADMIN_ROLES
from avatar.contracts.db import AccountScope
from avatar.conversation.collaboration import inbox_repository as store
from avatar.core.performance import measure
from avatar.conversation.collaboration.inbox_repository import notify


SOUL_COMPLETIONS = ('soul 构建完成', 'soul 草案等待本人确认', 'soul 构建完成，等待审核')


# 页面标识来自固定业务映射，不允许审计文本提供外部链接或任意导航目标。
def activity_page(action,management):
    if not management and ('soul' in action or '知识库' in action):return 'knowledge'
    rules=(('教师注册','accounts'),('权限','users'),('审核','reviews'),('任务','jobs'),('身份','agents'),('分身','agents'),('平台 URL','settings')) if management else (
        ('审核','history'),('申请','history'),('模型','models'),('附件','files'),('资料文件','files'),('资料','profile'),('分身','avatar'),('账户','account'),('认证','account'))
    return next((page for word,page in rules if word in action),'')


# 从审计增量生成个人动态；角色变化时重新投影，幂等键保留已读/删除状态，降权立即隐藏管理动态。
def sync_activity(db, user_id, *, check_only=False):
    admin = AccountRepository.role(db, user_id) in ADMIN_ROLES
    state = store.cursor(db, user_id, admin)
    previous = state['previous']
    if previous is not None and not store.changed(db, user_id, admin, previous):
        return admin
    if check_only:
        return None
    rows = store.events(db, user_id, admin, previous)
    projected = []
    soul_results = store.soul_results(db, user_id, admin, SOUL_COMPLETIONS) if any(
        row['action'] in SOUL_COMPLETIONS for row in rows
    ) else set()
    for row in rows:
        action = row['action']
        management = row['user_id'] != user_id
        pending_review = admin and management and row['processing_request']
        if action in ('上传资料附件','上传知识库素材'):
            try:
                if isinstance(json.loads(row['detail']),dict) and json.loads(row['detail']).get('upload_batch_id'):continue
            except (ValueError,TypeError):pass
        title=action
        if 'soul' in action.lower() or '知识库' in action:
            if pending_review:pass
            elif action in ('开始构建 soul','提交 soul 构建'):title='开始构建 soul'
            elif action in SOUL_COMPLETIONS:
                key = (row['user_id'], row['detail'])
                if key in soul_results:
                    continue
                soul_results.add(key)
                title='soul 构建完成'
            else:continue
        category='notification' if any(word in action for word in ('通知','审核','失败','权限','维护','登录')) else 'activity'
        if pending_review:category='request'
        page='reviews' if category=='request' else activity_page(action,management)
        content=row['actor']+' · '+row['detail']
        if action=='统一认证登录':
            try:
                device=json.loads(row['detail'])
                if isinstance(device,dict) and all(key in device for key in ('os','webview','ip')):
                    content='新设备登录提醒\nOS：'+str(device['os'])+'\n浏览器：'+str(device.get('browser','未知'))+'\nWebView / 引擎：'+str(device['webview'])+'\nIP：'+str(device['ip'])
            except (ValueError,TypeError):pass
        projected.append((user_id,title,content,row['created_at'],'event:'+str(row['id']),category,page,management))
    store.save_projection(db, user_id, admin, state['current'], projected)
    return admin


# 本人可分页读、标记或隐藏通知；管理员身份不授予其他人的收件箱权限。
class AgentInbox:
    def __init__(self,database):self.database=database

    @contextmanager
    def _synced_inbox(self, user_id):
        # 角色、动态游标和可见消息必须来自同一快照。
        with self.database.read(AccountScope(user_id), repeatable_read=True) as db:
            with measure('inbox_check'):
                admin = sync_activity(db, user_id, check_only=True)
            if admin is not None:
                yield db, admin
                return
        # A concurrent reader of this inbox must not overwrite a newer projection.
        with self.database.write(AccountScope(user_id)) as db:
            with measure('inbox_project'):
                admin = sync_activity(db, user_id)
            yield db, admin

    def unread_count(self, user_id):
        with self._synced_inbox(user_id) as (db, admin):
            with measure('inbox_visible'):
                return store.unread(db, user_id, admin)

    def list(self,user_id,offset=0,unread=False,status='all',category='all',search=''):
        if not 0<=offset<=2**63-1:raise HTTPException(422,'分页偏移无效')
        if status not in ('all','read','unread'):raise HTTPException(422,'消息筛选无效')
        if category not in ('all','chat','request','notification','activity') or len(search)>200:raise HTTPException(422,'消息分类或搜索无效')
        with self._synced_inbox(user_id) as (db, admin):
            with measure('inbox_visible'):
                result = store.page(db, user_id, admin, offset, 'unread' if unread else status, category, search)
        return {'items':result['items'],'total':result['total'],'unread':result['unread'],'offset':result['page_offset'],'limit':10}

    def change(self,user_id,identifier,action):
        self.change_many(user_id,[identifier],action)
        return {'updated':True}

    # 批量操作先核验所有条目归属；混入他人或已删除消息时整批拒绝，不产生部分修改。
    def change_many(self,user_id,identifiers,action):
        if action not in ('read','unread','delete'):raise HTTPException(422,'消息操作无效')
        identifiers=list(dict.fromkeys(identifiers))
        if not 1<=len(identifiers)<=100 or any(type(i) is not int or i<=0 for i in identifiers):raise HTTPException(422,'请选择 1～100 条有效消息')
        with self.database.write(AccountScope(user_id)) as db:
            admin = AccountRepository.role(db, user_id) in ADMIN_ROLES
            if store.selected_count(db, user_id, admin, identifiers) != len(identifiers):
                raise HTTPException(404,'消息不存在或无权操作')
            store.change(db, user_id, identifiers, action)
        return {'updated':len(identifiers)}


    def delete_all(self,user_id):
        with self.database.write(AccountScope(user_id)) as db:
            admin=sync_activity(db,user_id)
            count = store.delete_visible(db, user_id, admin)
        return {'deleted':count}
