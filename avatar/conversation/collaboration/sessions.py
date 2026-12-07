"""Read and authorize paired conversations and their task history."""
from contextlib import contextmanager
import hashlib
import json
import time
from fastapi import HTTPException
from avatar.contracts.db import AccountScope, PairAccountScope
from avatar.core.db import dump
from avatar.conversation.timestamps import iso_time, lease_time
from avatar.files.conversation.peer import workspace_expired
from avatar.conversation.tools.activity import had_successful_sandbox, without_false_tool_footer, ToolActivity
from avatar.conversation.collaboration import session_repository as store
from avatar.conversation.collaboration.results import confirmed_message
from avatar.conversation.collaboration.transport import current_protocol
from avatar.conversation.collaboration.session_page import full_page
from avatar.models.embedding import EmbeddingSettings


class PeerSessions:
    def __init__(self, database, resources, transport):
        self.database = database
        self.resources = resources
        self.transport = transport

    # 双方账户和 AIC 只从业务库获取；请求正文不能指定本方或冒充另一账户。
    def participants(self,db,user_id,target_aic):
        rows = store.active_pair(db, user_id, target_aic)
        if len(rows) != 2:
            raise HTTPException(409,'双方均需有已创建且可用的分身')
        if rows[0]['user_id'] == rows[1]['user_id']:
            raise HTTPException(422,'请选择其他分身')
        return rows

    def preferences(self, user_id, value=None):
        scope = AccountScope(user_id)
        with (self.database.write(scope) if value is not None else self.database.read(scope)) as db:
            if value is not None:
                if isinstance(value,bool) or not isinstance(value,int) or not 1<=value<=1000:
                    raise HTTPException(422,'最大轮次需为 1～1000')
                store.save_preferences(db, user_id, value)
            result = store.preferences(db, user_id)
        return {'max_rounds': result}

    auto_accept_enabled = staticmethod(store.auto_accept_enabled)
    auto_accept_available = staticmethod(store.auto_accept_available)

    def auto_accept(self, user, session_id, enabled):
        owner = user['id']
        with self.database.write(AccountScope(owner)) as db:
            session = self.member(db,user,session_id,hidden=True)
            peer = session['right_user_id'] if session['left_user_id']==owner else session['left_user_id']
            if enabled and not self.auto_accept_available(db, owner, session_id):
                raise HTTPException(409,'发送一条消息或任务后可开启自动同意')
            store.set_auto_accept(db, owner, peer, enabled)
        return {'auto_accept': enabled}

    def member(self, db, user, identifier, hidden=False):
        row = store.member(db, user['id'], identifier)
        if not row or row['hidden'] and not hidden:
            raise HTTPException(404,'分身会话不存在')
        return row

    def owned(self, db, user, identifier):
        row = store.task(db, user['id'], identifier)
        if not row:
            raise HTTPException(404,'任务不存在')
        ordinary = row['delivery_mode']=='message'
        member = self.member(db,user,row['session_id'],hidden=not ordinary)
        if not store.task_member(db, user['id'], identifier):
            raise HTTPException(404,'本方任务记录已删除')
        if (ordinary and row['status']=='ended' and member['cleared_at']
                and (row['ended_at'] or row['updated_at']) <= member['cleared_at']
                and not store.has_messages_after(db, row['user_id'], identifier, member['cleared_through'])):
            raise HTTPException(404,'本方任务记忆已清理')
        return row

    def record_page(self, db, user, offset, search):
        page = store.record_page(db,user['id'],offset,search)
        return {'items':self.views(db,page['items'],user),'total':page['total'],'offset':page['page_offset'],'limit':10}

    def view(self,row,user):
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            return self.views(db, [row], user)[0]

    def views(self, db, rows, user, *, workspace=None):
        if not rows:
            return []
        details = {r['id']: r for r in store.details(db, user['id'], list({row['id'] for row in rows}))}
        cards = self.resources.metadata_many(db, rows, user['id'], workspace=workspace)
        return [self.task_view(dict(row),user,details.get(row['id']),cards[row['id']]) for row in rows]

    def task_view(self,row,user,detail,cards):
        result={k:row[k] for k in ['id','session_id','own_aic','target_aic','objective','status','active_speaker','error','created_at','updated_at','revision','ended_at','end_reason','round_limit','rounds_done','task_kind','delivery_mode','transport_mode','waiting_reason']}
        for field in ('created_at', 'updated_at', 'ended_at'):
            result[field] = iso_time(row[field]) if row[field] is not None else None
        expired=workspace_expired(row)
        result['files']=cards
        result['tool_activity']=self.visible_tools(row['tool_activity'],user['id'])
        result['active_speaker_is_own'] = (row['next_speaker'] == 0) == (row['user_id'] == user['id'])
        result.update(is_initiator=row['user_id']==user['id'],confirmed_by_me=bool(row['confirmation_acknowledged']&(1 if row['user_id']==user['id'] else 2)),expires_at=iso_time(row['expires_at']) if row['expires_at'] and row['delivery_mode']!='message' and row['status']=='ended' else None,
                      workspace_expired=expired,other_deleted=False)
        result['message_delivered']=bool(row['delivery_mode']=='message' and row['status']=='ended' and detail and detail['action']=='complete')
        result['skill_commands']=''
        result['excluded_skills']=[]
        result.update(self.retry_status(row,user['id'],bool(detail and detail['retried'])))
        result['returned_summary']=(detail['content'] or '') if detail else ''
        result.update(self.task_state(row,user['id']))
        return result

    @staticmethod
    def task_state(row,user_id):
        result={key:row[key] for key in ('id','delivery_mode','status','error','waiting_reason','end_reason')}
        result['rejected']=bool(row['rejected'])
        result['sending_prepared']=confirmed_message(row,row['user_id']) is not None and row['status'] in ('queued','running')
        bit=1 if row['user_id']==user_id else 2
        result['can_accept']=row['delivery_mode']!='message' and row['status']=='awaiting_acceptance' and row['target_user_id']==user_id
        result['needs_confirmation']=row['delivery_mode']!='message' and row['status']=='awaiting_input' and bool(row['confirmation_required']&bit)
        result['waiting_for_other']=row['status'] in ('awaiting_acceptance','awaiting_input') and not (result['can_accept'] or result['needs_confirmation'])
        if row['status']=='awaiting_input':
            checkpoint=json.loads(row['agent_checkpoint'] or '{}')
            if checkpoint and not row['confirmation_required']:
                mine=checkpoint['speaker_id']==user_id
                question=checkpoint.get('user_question')
                result.update(can_supplement=mine,waiting_for_other=not mine)
                result['waiting_label']=('等待本人补充信息' if mine else '等待对方补充信息') if question else ('等待本人继续或结束' if mine else '等待对方处理')
                if mine and question:
                    result['user_question']=question
                elif not mine:
                    result['waiting_reason']=''
            elif row['confirmation_required']:
                result['waiting_label']='等待双方确认' if row['confirmation_required']==3 else ('等待本人确认' if result['needs_confirmation'] else '等待对方确认')
        return result

    @staticmethod
    def retry_state(db,row,user_id):
        return PeerSessions.retry_status(row,user_id,store.already_retried(db, user_id, row['id']))

    @staticmethod
    def retry_status(row,user_id,retried):
        deadline=lease_time(row['retry_until']) or 0
        return {'retry_until':deadline,'auto_retrying':row['status']=='awaiting_identity' or row['status']=='running' and bool(deadline),
                'can_retry':row['user_id']==user_id and row['status']=='failed' and 0<deadline<=time.time() and not retried}

    @staticmethod
    def visible_tools(raw,user_id):
        """公开工具状态，脚本输入与结果详情只向执行方本人显示。"""
        names = {group:name for group,name in ToolActivity.GROUPS.values()}
        names.update(sandbox='运行沙箱',notice='需要会话工具')
        visible = []
        for item in json.loads(raw):
            group = item.get('group')
            if group == 'agent_receipt':
                continue
            if item.get('user_id')==user_id:
                visible.append(item)
            elif group in names and (group!='notice' or item.get('status')=='required'):
                visible.append({'id':item['id'],'group':group,'name':names[group],'status':item.get('status')})
        return visible

    def summary(self,user,identifier):
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            row=self.owned(db,user,identifier)
            retry=self.retry_status(row,user['id'],False)
            if retry['can_retry']:
                retry=self.retry_state(db,row,user['id'])
        return {'session_id':row['session_id'],'task':{**self.task_state(row,user['id']),**retry}}

    def get(self,user,identifier,before=None,after=None,*,task_paging=None,window=False):
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:row=self.owned(db,user,identifier)
        task_id=None if window and row['delivery_mode']=='message' else identifier
        snapshot=self.session(user,row['session_id'],before,after,task_id=task_id,task_paging=task_paging,window=window)
        if task_id is None:
            return snapshot
        task=snapshot.get('task') or next((item for item in snapshot['tasks'] if item['id']==identifier),None)
        return {**snapshot,'task':task or self.view(row,user),'id':identifier}

    @contextmanager
    def workspace_transaction(self, owner, scope, key, *, create_shared=True):
        write_scope = AccountScope(owner)
        if create_shared:
            with self.database.read(write_scope) as db:
                if scope == 'task':
                    pair = self.owned(db,{'id':owner},key)
                    peer = pair['target_user_id'] if pair['user_id']==owner else pair['user_id']
                else:
                    pair = self.member(db,{'id':owner},key)
                    peer = pair['right_user_id'] if pair['left_user_id']==owner else pair['left_user_id']
            # Either participant can initialize the shared workspace. Both use the same ordered locks.
            write_scope = PairAccountScope(owner,peer)
        with self.database.write(write_scope) as db:
            yield db

    def session(self,user,identifier,before=None,after=None,task_id=None,*,task_paging=None,window=False):
        if before is not None and after is not None or any(v is not None and not 0<=v<=2**63-1 for v in [before,after]):raise HTTPException(422,'消息游标无效')
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            task=self.owned(db,user,task_id) if task_id else None
            separate=bool(task and task['delivery_mode']!='message')
            if not window:
                self.member(db,user,identifier,hidden=separate)
            settings = store.task_member(db,user['id'],task_id) if separate else store.member(db,user['id'],identifier)
            if settings is None or settings.get('hidden'):
                raise HTTPException(404,'分身会话不存在')
            settings_id = settings['resource_conversation_id']
            workspace=self.resources.shared_id(db,identifier,task_id if separate else None)
        if separate and workspace_expired(task):
            workspace=settings_id=None
        elif not workspace or not settings_id and not (separate and task['status']=='ended'):
            scope, key = ('task',task_id) if separate else ('session',identifier)
            with self.workspace_transaction(user['id'],scope,key,create_shared=not workspace) as db:
                self.member(db,user,identifier,hidden=separate)
                current=self.owned(db,user,task_id) if separate else None
                if not workspace_expired(current):
                    workspace=self.resources.workspace(db,user['id'],identifier,task_id,create=not workspace)
                    if workspace and (not current or current['status']!='ended'):
                        settings_id=self.resources.settings_workspace(db,user['id'],identifier,task_id)
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            pair=self.member(db,user,identifier,hidden=separate)
            snapshot={}
            if window or task_paging is not None:
                hidden = store.hidden_tasks(db, user['id'], identifier)
                # Read the viewer's visibility revision before messages so a concurrent deletion forces a fresh tail.
                scope = [user['id'], pair['cleared_through'], iso_time(pair['cleared_at']), *hidden]
                snapshot['history_revision'] = hashlib.sha256(dump(scope).encode()).hexdigest()
            memory = store.task_member(db,user['id'],task_id) if separate else pair
            through = memory['summary_through'] if memory else 0
            snapshot['summary_through'] = through if separate or through>pair['cleared_through'] else 0
            rows = store.page_messages(db, user['id'], identifier, 0 if separate else pair['cleared_through'],
                                       task_id, before=before, after=after)
            tasks = [] if window else store.recent_tasks(db, user['id'], identifier, pair)
            message_tasks = store.message_tasks(db, user['id'], identifier, list({r['dialogue_id'] for r in rows}))
            peer=pair['right_user_id'] if pair['left_user_id']==user['id'] else pair['left_user_id']
            auto_accept=self.auto_accept_enabled(db,user['id'],peer)
            auto_accept_available=bool(rows) or self.auto_accept_available(db,user['id'],identifier)
            embedding_status={'configured':EmbeddingSettings.configured(db,user['id']),'peerConfigured':EmbeddingSettings.configured(db,peer)}
            avatars = store.identities(db, (peer, user['id']))
            avatar,own=avatars.get(peer),avatars.get(user['id'])
            acps=getattr(self.transport(),'acps',None)
            protocol=current_protocol(own['aic'],avatar['aic'],ready=bool(acps and acps.ready(user['id'],peer))) if own and avatar else ''
            chat=None
            if not (window and separate):
                chat = store.latest_chat(db, user['id'], identifier, pair['cleared_at'])
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            known_workspace=workspace if window else None
            messages=self.project_messages(db,rows,user,{r['id'] for r in message_tasks if workspace_expired(r)},
                                           workspace=known_workspace)
            all_tasks = {r['id']:r for r in [*tasks,*message_tasks,*([chat] if chat else [])]}
            if window and task is not None:
                all_tasks[task['id']]=task
            projected = {t['id']:t for t in self.views(db,list(all_tasks.values()),user,workspace=known_workspace)}
        if after is None:messages.reverse()
        page={'items':[],'total':0}
        if not window or task_paging is not None:
            page=self.task_page(user,identifier,*(task_paging or (0,'')),from_task=separate,
                                include_items=task_paging is not None)
        if task_paging is not None:snapshot['task_page']=page
        shown=projected.get(task_id)
        can_accept=bool(shown and shown['can_accept']) if window else bool(task_id and any(
            t['id']==task_id and t['target_user_id']==user['id'] and t['status']=='awaiting_acceptance' for t in tasks))
        if window and shown is not None:snapshot['task']=shown
        return {'auto_accept':auto_accept,'auto_accept_available':auto_accept_available,'current_transport_mode':protocol,'embedding_status':embedding_status,'viewer_user_id':user['id'],'session_id':identifier,'id':identifier,'resource_conversation_id':workspace,'settings_conversation_id':settings_id,'accepted':bool(pair['accepted']),'can_accept':can_accept,
                'peer_name':json.loads(avatar['profile']).get('avatar_name','分身') if avatar else '分身','peer_aic':avatar['aic'] if avatar else '',
                'messages':messages,'has_more':len(rows)==10,'chat':projected[chat['id']] if chat else None,'message_tasks':[projected[r['id']] for r in message_tasks],
                'tasks':page['items'] if window else [projected[r['id']] for r in tasks],'task_total':page['total'],**snapshot}

    def project_messages(self, db, rows, user, expired, *, workspace=None):
        authors = {}
        if any(r['speaker_role']=='user' and r['speaker_name']=='用户补充要求' for r in rows):
            users = {uid for r in rows for uid in (r['speaker_user_id'],r['initiator_id'],r['recipient_id']) if uid}
            authors = store.authors(db, users)
        messages=[]
        for r in rows:
            item=dict(r)
            item['created_at'] = iso_time(item['created_at'])
            legacy = item.pop('legacy_display_content')
            if legacy is not None:
                item['content'] = legacy
            if r['speaker_role']=='agent' and had_successful_sandbox(json.loads(r['tool_activity'])):
                item['content']=without_false_tool_footer(item['content'])
            author_id=r['speaker_user_id'] or (r['initiator_id'] if r['speaker_aic']==r['initiator_aic'] else r['recipient_id'] if r['speaker_aic']==r['recipient_aic'] else None)
            item.update(is_own=author_id==user['id'],turn=r['id'],usage=json.loads(r['usage']),content=self.resources.localize(db,item['content'],r['dialogue_id'],user['id'],r['id'],
                expired=r['dialogue_id'] in expired,workspace=workspace),tool_activity=self.visible_tools(r['tool_activity'],user['id']))
            if item['speaker_role']=='user' and item['speaker_name']=='用户补充要求':
                if author_id in authors:item['speaker_name']=authors[author_id]
            messages.append(item)
        return messages

    def task_page(self,user,identifier,offset=0,search='',*,from_task=False,include_items=True):
        if not 0<=offset<=2**63-1:raise HTTPException(422,'任务分页偏移无效')
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            member=self.member(db,user,identifier,hidden=from_task)
            total, offset, rows = store.task_page(db,user['id'],identifier,member,offset,search,include_items)
            if not include_items:
                return {'total': total}
            items = self.views(db, rows, user)
        return {'items':items,'total':total,'offset':offset}

    def sessions(self,user,offset=0,search='',*,summary=False):
        if not 0<=offset<=2**63-1 or len(search)>200:raise HTTPException(422,'分页或搜索无效')
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            total,offset,rows = store.sessions_page(db,user['id'],offset,search,summary)
            if summary:
                items = []
                for row in rows:
                    previews = []
                    if row['dialogue_id']:
                        content = self.resources.localize(db,row['content'],row['dialogue_id'],user['id'],row['message_id'])
                        previews.append({'speaker_role':'agent','content':content})
                    items.append({'session_id':row['id'],'peer_name':json.loads(row['profile']).get('avatar_name','分身'),'messages':previews})
                return {'items':items,'total':total,'offset':offset}
            items = full_page(self,db,user,[r['id'] for r in rows])
        missing = [item for item in items if not item['resource_conversation_id'] or not item['settings_conversation_id']]
        for item in missing:
            create_shared = not item['resource_conversation_id']
            with self.workspace_transaction(user['id'],'session',item['id'],create_shared=create_shared) as db:
                item['resource_conversation_id'] = self.resources.workspace(db,user['id'],item['id'],create=create_shared)
                item['settings_conversation_id'] = self.resources.settings_workspace(db,user['id'],item['id'])
        return {'items':items,'total':total,'offset':offset}

    def list(self,user,offset=0):
        return self.sessions(user,offset)['items']
