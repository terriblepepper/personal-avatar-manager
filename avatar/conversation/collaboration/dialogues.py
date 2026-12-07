"""Subagent 风格双分身委派：配对长期会话、独立任务、ACPS 传输及双方独立持久记忆。"""
import asyncio
import json
from weakref import WeakValueDictionary
from types import SimpleNamespace
from contextlib import contextmanager, nullcontext, ExitStack
from fastapi import HTTPException
from avatar.contracts.db import AccountScope, PairAccountScope, ServiceScope
from avatar.conversation.repository import memory_destination, touch_conversation
from avatar.conversation.file_workspace_repository import WorkspaceRepository
from avatar.conversation.message_repository import forget_shared_messages, insert_message
from avatar.core.db import now, dump
from avatar.core.execution import run_blocking
from avatar.models.effort import with_chat_effort
from avatar.conversation.schemas import ChatRequest
from avatar.conversation.loop.peer import PeerTurn, pause_wire, speaker, wire_id
from avatar.conversation.loop.store import RunStore
from avatar.contracts.ports import current_protocol
from avatar.conversation.collaboration.tools import task_tool_result
from avatar.conversation.collaboration.results import confirmed_message
from avatar.conversation.collaboration import creation, repository
from avatar.conversation.collaboration.creation import PeerRequest
from avatar.conversation.collaboration.inbox import AgentInbox, notify
from avatar.conversation.collaboration.intent import DialogueIntent
from avatar.skills.policy import require_skills_enabled
from avatar.conversation.collaboration.executor import PeerTurnExecutor
from avatar.conversation.collaboration.recovery import PeerRecovery
from avatar.conversation.collaboration.sessions import PeerSessions
from avatar.files.conversation.peer import PeerResources



# 调度与生成分离；共享入口就绪走 Partner，否则使用用户授权的同平台内部传输，通道在发起前确定。
class AgentDialogues:
    def __init__(self,database,chat,transport=None):
        self.database,self.chat,self.transport=database,chat,transport
        self.request_locks = WeakValueDictionary()
        self.calls={};self.inbox=AgentInbox(database);self.intent=DialogueIntent(self)
        self.resources=PeerResources(self, workspace_access=WorkspaceRepository)
        transport = lambda: self.transport
        self.session_store = PeerSessions(database, self.resources, transport)
        self.executor = PeerTurnExecutor(
            database, chat, self.session_store, self.resources, transport,
            self.apply_inputs, self.close_record, lambda identifier: self.recovery.flush_controls(identifier),
        )
        self.recovery = PeerRecovery(self.executor, self.calls)

    def targets(self,user,db=None,*,target_aic=None):
        return [{'aic':t['aic'],'name':t['name']} for t in self.chat.assistant_router.catalog(db,target_aic=target_aic)
                if t['row']['user_id']!=user['id'] and t['row']['identity_status']=='active']

    async def trigger(self, user, message, parent):
        return await self.intent.navigate(user, message, parent)


    wire_id = staticmethod(wire_id)
    turn_speaker = staticmethod(speaker)
    confirmed_message = staticmethod(confirmed_message)
    task_tool_result = staticmethod(task_tool_result)

    @staticmethod
    def resume_turn(db, task, owner):
        key = (owner, 'dialogue', task['id'], 'turn')
        state = RunStore.inspect_in(db, *key) or {}
        return PeerTurn.resume_safe(state, initial=not state, read_batch=RunStore.archive_reader_in(db, *key))

    def recoverable_turn(self, db, task):
        return PeerTurn.recoverable(self.executor, db, task)

    @staticmethod
    def protocol_task(db, task_id, session_id, user_id=None):
        return repository.protocol_task(db, task_id, session_id, user_id)

    @staticmethod
    def protocol_pair(db, session_id):
        return repository.protocol_pair(db, session_id)

    def prepare_peer_transport(self, job, leader_id, partner_id, mode, checkpoint):
        with self.database.write(ServiceScope('Prepare transport for claimed peer task')) as db:
            row = repository.locked_transport_task(db, (job['id'], job['user_id'], job['session_id']))
            pair = repository.transport_pair(db, (job['session_id'],))
            if not row or not pair or row['status'] != 'running' or row['revision'] != job['revision']:
                raise HTTPException(409, '分身任务状态已变化，本次未发送')
            own, target = self.session_store.participants(db, row['user_id'], row['target_aic'])
            mode = ('internal' if checkpoint.get('resume_internal') else
                    current_protocol(own['aic'], target['aic'], ready=mode == 'acps'))
            peers = {leader_id, partner_id}
            if (peers != {own['user_id'], target['user_id']} or partner_id != speaker(row)
                    or peers != {pair['left_user_id'], pair['right_user_id']}):
                raise HTTPException(403, '分身通信参与者不匹配')
            if row['delivery_mode'] != 'message' and not row['accepted']:
                raise HTTPException(409, '协商需等待目标本人同意')
            repository.set_transport(db, (mode, row['id'], row['user_id']))
            return mode, dict(row)

    def request_lock(self, user, request):
        # 单 worker 下同键仅执行一次计费意图判断；持久回执在写事务内再次核对。
        return self.request_locks.setdefault((user['id'], request.scope, request.key), asyncio.Lock())

    def replay(self, db, user, request, legacy_task=None):
        row = repository.request_receipt(db, (user['id'], request.scope, request.key))
        if row:
            self.session_store.owned(db, user, row['task_id'])
            if row['fingerprint'] != request.fingerprint:
                raise HTTPException(409, '同一请求标识不能更改内容')
            return row['task_id']
        if legacy_task:
            self.session_store.owned(db, user, legacy_task)
            raise HTTPException(409, '该请求已处理，无法核对原始内容，请查看既有任务')
        return None

    def create(self,user,body,source_conversation_id=None,skills='',db=None,request=None,*,prepared=False):
        return creation.create_dialogue(self,user,body,source_conversation_id,db,request,prepared=prepared)

    # 仅确认弹窗可提交此意图；幂等恢复同一个任务，不重复发送或共享额外内容。
    async def confirm_intent(self,user,identifier,body,*,receipt_only=False):
        request = PeerRequest.from_body('intent', identifier, body)
        async with self.request_lock(user, request):
            return await run_blocking(creation.confirm_submission, self, user, identifier, body, request, receipt_only=receipt_only)

    def retry_draft(self,user,identifier,request_id):
        return creation.retry_draft(self,user,identifier,request_id)

    def task_draft(self,user,identifier,body):
        return creation.task_draft(self,user,identifier,body)

    @contextmanager
    def task_transaction(self, user, identifier, *, session=False, service_reason=None):
        with self.database.read(AccountScope(user['id'])) as db:
            if session:
                pair = self.session_store.member(db, user, identifier, hidden=True)
            else:
                task = self.session_store.owned(db, user, identifier)
        if service_reason:
            key = identifier if session else task['session_id']
            with self.database.write(ServiceScope(service_reason), advisory_lock_key='peer:' + key) as db:
                if not session:
                    repository.lock_task(db, (identifier,))
                yield db
        else:
            scope = (PairAccountScope(pair['left_user_id'], pair['right_user_id']) if session else
                     PairAccountScope(task['user_id'], task['target_user_id']))
            with self.database.write(scope) as db:
                if not session:
                    repository.lock_task(db, (identifier,))
                yield db

    def accept(self,user,identifier,task_id=None,transaction=None):
        """仅目标用户可接受指定任务；普通聊天无需授权，不批量放行其他任务。"""
        with (nullcontext(transaction) if transaction is not None else self.task_transaction(user, identifier, session=True)) as db:
            self.session_store.member(db,user,identifier,hidden=bool(task_id))
            if task_id:row=self.session_store.owned(db,user,task_id)
            else:
                found = repository.awaiting_acceptance(db, (identifier, user['id']))
                if not found:raise HTTPException(409,'没有需要本人同意的任务')
                row=dict(found)
            if row['session_id']!=identifier or row['target_user_id']!=user['id']:raise HTTPException(403,'只有任务接收方可以同意')
            if row['delivery_mode']=='message':raise HTTPException(409,'普通聊天无需同意')
            if row['status']=='ended':raise HTTPException(409,'任务已结束')
            if not row['accepted']:
                if row['status']!='awaiting_acceptance':
                    raise HTTPException(409,'当前任务无需同意')
                self.apply_inputs(db,row['id'])
                if not repository.accept_task(db, (row['user_id'], row['id'])):
                    raise HTTPException(409, '当前任务无需同意')
                repository.accept_session(db, (identifier,))
                notify(db,row['user_id'],'accepted',identifier,row['id'],'对方已确认任务','双方分身将自动开始处理本任务。','accept:'+row['id'])
                self.mark_task_request_read(db,user['id'],row['id'])
        if transaction is None:
            return self.session_store.get(user,row['id'])

    @staticmethod
    def mark_task_request_read(db,user_id,identifier):
        repository.read_task_request(db, (user_id, identifier))

    def reject(self,user,identifier):
        with self.task_transaction(user, identifier, service_reason='Reject authorized peer task') as db:
            row=self.session_store.owned(db,user,identifier)
            if row['target_user_id']!=user['id']:
                raise HTTPException(403,'只有任务接收方可以拒绝')
            if not row['rejected']:
                if row['delivery_mode']=='message' or row['status']!='awaiting_acceptance' or row['accepted']:
                    raise HTTPException(409,'当前任务已处理或无需拒绝')
                self.close_record(db, row['user_id'], identifier, '接收方拒绝了任务请求', 'cancel',
                                  remember=False, rejected=True)
                repository.bump_task(db, (identifier,row["user_id"]))
                repository.drop_task_inputs(db, (identifier,row["user_id"],row["target_user_id"]))
                repository.touch_pair(db, (now(),row['session_id']))
                self.mark_task_request_read(db,user['id'],identifier)
        return self.session_store.get(user,identifier)

    async def approve(self,user,identifier,body=None,initial=False):
        """补充要求与文件先持久入队；仅待确认方可同意，再一起放行给分身。"""
        action = 'accept' if initial else 'confirm'
        request = PeerRequest.from_body(action+':'+identifier, body.request_id, body) if body else None
        def read_approval():
            with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
                row = self.session_store.owned(db, user, identifier)
                previous = request and self.replay(db, user, request)
            return row, previous
        row, previous = await run_blocking(read_approval)
        if previous:
            return await run_blocking(self.session_store.get,user, identifier)
        state=await run_blocking(self.session_store.view,row,user)
        if not state['can_accept' if initial else 'needs_confirmation']:
            if initial and row['target_user_id']==user['id'] and row['accepted']:
                if request:
                    raise HTTPException(409, '任务已接受，无法核对本次请求')
                return await run_blocking(self.session_store.get,user,identifier)
            if not initial and row['status']=='ended':raise HTTPException(409,'任务已结束')
            raise HTTPException(403,'当前无需本人确认，请等待对方')
        if request:
            async with self.request_lock(user, request):
                return await self._resume(user, identifier, body, request, approval=action)
        return await run_blocking(self.accept,user,row['session_id'],identifier) if initial else await run_blocking(self.confirm,user,identifier)

    async def send_session(self,user,identifier,body):
        request = PeerRequest.from_body('session:'+identifier, body.request_id, body)
        async with self.request_lock(user, request):
            return await self._send_session(user, identifier, body, request)

    async def _send_session(self, user, identifier, body, request):
        def read_session():
            with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
                row=self.session_store.member(db,user,identifier)
                legacy = repository.legacy_session_request(db, (user['id'], body.request_id, identifier, user['id'], body.request_id))
                prior = self.replay(db, user, request, legacy["id"] if legacy else None)
                current=repository.ongoing_task(db, (identifier,))
                peer=row['right_user_id'] if row['left_user_id']==user['id'] else row['left_user_id']
                target=repository.peer_aic(db, (peer,))
            return prior, current, target
        prior, current, target = await run_blocking(read_session)
        if prior:
            return await run_blocking(self.session_store.get,user,prior)
        if getattr(body,'delivery_mode','message')!='message' and not getattr(body,'new_task',False):
            if not current:
                raise HTTPException(409,'当前没有可继续的任务，请创建新任务')
            return await self._resume(user,current['id'],body,request)
        if not body.message.strip():raise HTTPException(422,'请填写新的聊天内容或任务')
        mode=getattr(body,'delivery_mode','message')
        booking=mode!='message' and await self.intent.requires_confirmation(user,body.message)
        task_id=await run_blocking(self.create,user,SimpleNamespace(target_aic=target['aic'],objective=body.message,request_id=body.request_id,delivery_mode=mode,kind='booking' if booking else 'chat',file_ids=getattr(body,'file_ids',[])),request=request)
        return await run_blocking(self.session_store.get,user,task_id)

    async def cancel(self,user,identifier):
        def pause():
            # A verified task member can pause the other participant's active protocol command.
            with self.task_transaction(user, identifier, service_reason='Pause authorized peer turn') as db:
                row=self.session_store.owned(db,user,identifier)
                if row['status'] in ('ended','paused') or row['status']=='awaiting_input' and row['agent_checkpoint']:
                    return self.session_store.views(db,[row],user)[0]
                checkpoint=json.loads(row['agent_checkpoint'] or '{}')
                speaker_id=row['user_id'] if row['next_speaker']==0 else row['target_user_id']
                if checkpoint.get('speaker_id')!=speaker_id:
                    checkpoint={'v':1,'speaker_id':speaker_id,'sandbox_attempted':False}
                activity=json.loads(row['tool_activity'])
                checkpoint['activity']=[*checkpoint.get('activity', []), *(a for a in activity if a.get('user_id')==speaker_id)]
                if row['status']=='running' and row['transport_mode']=='acps':
                    pause_wire(db,row,checkpoint)
                repository.pause_task(db, (dump(checkpoint),now(),identifier,row["user_id"]))
        existing = await run_blocking(pause)
        if existing is not None:
            return existing
        await self.interrupt(identifier)
        return await run_blocking(self.session_store.get,user,identifier)

    async def interrupt(self,identifier):
        call=self.calls.get(identifier)
        if call:call.cancel();await asyncio.gather(call,return_exceptions=True)

    # 补充内容先入队；运行中的模型答完后再按顺序插入，不取消/重放本轮已消耗额度的回答。
    async def resume(self,user,identifier,body):
        request = PeerRequest.from_body('task:'+identifier, body.request_id, body)
        async with self.request_lock(user, request):
            return await self._resume(user, identifier, body, request)

    async def _resume(self, user, identifier, body, request, approval=None):
        def read_supplement():
            with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
                initial=self.session_store.owned(db,user,identifier)
                legacy = repository.legacy_input_request(db, (identifier,user['id'],body.request_id))
                previous = self.replay(db, user, request, legacy["task_id"] if legacy else None)
            return initial, previous
        initial, previous = await run_blocking(read_supplement)
        if not previous:
            waiting=self.check_supplement(initial,user,body,body.message)
            asking=waiting and bool(json.loads(initial['agent_checkpoint']).get('user_question'))
            steering=getattr(body,'steer',False)
            message=body.message.strip() if asking or steering else body.message
            removed=getattr(body,'remove_skills',[])
            if removed:
                require_skills_enabled()
            if initial['status']=='awaiting_identity':raise HTTPException(409,'正在自动重试通信入口，超时后可重新编辑并发送')
            if initial['status']=='ended':raise HTTPException(409,'该任务已完成，请在同一分身会话创建新任务')
            booking=not (asking or approval or steering) and bool(message) and initial['delivery_mode']!='message' and await self.intent.requires_confirmation(user,message)
            previous = await run_blocking(self._queue_input, user, identifier, body, request, approval, message, booking)
        if previous != identifier and not request.scope.startswith('session:'):
            return {'id': previous, 'session_id': initial['session_id']}
        return await run_blocking(self.session_store.get,user, previous)

    @staticmethod
    def check_supplement(row,user,body,message):
        expected=getattr(body,'expected_revision',None)
        waiting=bool(row['agent_checkpoint'] and row['status']=='awaiting_input')
        if expected is not None and (expected!=row['revision'] or not (waiting or row['status']=='paused')):
            raise HTTPException(409,'任务状态已改变，请刷新后再补充')
        question=None
        if waiting:
            checkpoint=json.loads(row['agent_checkpoint'])
            if checkpoint['speaker_id']!=user['id']:
                raise HTTPException(403,'请等待当前分身的所有人补充信息')
            question=checkpoint.get('user_question')
        question_id=getattr(body,'question_id',None)
        if question_id and (not question or question_id!=question['id']):
            raise HTTPException(409,'分身提问已改变，请刷新后回答')
        if question and not message.strip():
            raise HTTPException(422,'请填写对分身提问的回答')
        return waiting

    def _queue_input(self, user, identifier, body, request, approval, message, booking):
        with self.task_transaction(user, identifier, service_reason='Queue input from authorized peer participant') as db:
            row=self.session_store.owned(db,user,identifier)
            previous = self.replay(db, user, request)
            if previous:
                return previous
            if row['status']=='ended':raise HTTPException(409,'该任务已完成，请在同一分身会话创建新任务')
            steering=getattr(body,'steer',False)
            if steering:
                if approval or not row['accepted'] or row['status'] not in ('running','queued'):
                    raise HTTPException(409,'本轮已暂停或结束，请刷新后补充')
                if not message or getattr(body,'file_ids',[]) or getattr(body,'question_id',None):
                    raise HTTPException(422,'生成中补充只接收文字')
            if approval == 'accept' and (row['target_user_id'] != user['id'] or row['accepted']):
                raise HTTPException(409, '任务已处理或无需本人接受')
            if approval == 'confirm' and not row['confirmation_required'] & (1 if row['user_id'] == user['id'] else 2):
                raise HTTPException(403, '当前无需本人确认')
            if approval and row['delivery_mode'] == 'message':
                raise HTTPException(409, '普通聊天无需确认')
            waiting=self.check_supplement(row,user,body,message)
            checkpoint=json.loads(row['agent_checkpoint']) if waiting else {}
            if question:=checkpoint.get('user_question'):
                checkpoint.pop('user_question')
                checkpoint['question_answer']={**question,'answer':message}
                updated=repository.answer_task_question(db, (dump(checkpoint),now(),identifier,row["revision"],row["user_id"]))
                if not updated:raise HTTPException(409,'分身提问已改变，请刷新后回答')
                self.resources.share(db,user,identifier,getattr(body,'file_ids',[]))
                request.remember(db,user,identifier)
                return identifier
            if row['delivery_mode']=='message' and message and not (waiting or steering) and row['status']!='paused':
                peer=row['target_aic'] if row['user_id']==user['id'] else row['own_aic']
                task_id=self.create(user,SimpleNamespace(target_aic=peer,objective=body.message,request_id=body.request_id,delivery_mode='message',file_ids=getattr(body,'file_ids',[])),db=db,request=request)
                # 一次消息交付中的补充另发一条，不能把尚未发送的内容写成上一条的送达结果。
                return task_id
            accepted=bool(row['accepted'])
            # 等待接受也能补充草稿，保持待接受状态；不会因补充消息绕过对方授权。
            if repository.legacy_input_request(db, (identifier,user['id'],body.request_id)):
                raise HTTPException(409,'该请求已用于其他操作')
            limits={r['user_id']:r['max_rounds'] for r in repository.pair_round_limits(db, (row['user_id'],row['target_user_id']))}
            repository.set_round_limit(db, (min(limits.get(row["user_id"],10),limits.get(row["target_user_id"],10)),identifier,row["user_id"]))
            repository.queue_input(db, (identifier,user['id'],body.request_id,message))
            self.resources.share(db,user,identifier,getattr(body,'file_ids',[]))
            request.remember(db, user, identifier)
            if booking:
                repository.set_booking(db, (identifier,row["user_id"]))
            if row['status']!='running' and accepted and not (approval or steering and row['message_prepared'] or row['status']=='awaiting_input' and row['confirmation_required']):
                self.apply_inputs(db,identifier)
                repository.requeue_task(db, ('queued' if accepted or row['delivery_mode']=='message' else 'awaiting_acceptance',now(),identifier,row['user_id']))
            if approval == 'accept':
                self.accept(user, row['session_id'], identifier, transaction=db)
            elif approval == 'confirm':
                self.confirm(user, identifier, transaction=db)
        return identifier

    def apply_inputs(self, db, identifier):
        row = repository.lock_task(db, (identifier,))
        if not row:
            raise HTTPException(404, '任务不存在')
        owner = row['user_id']
        inputs = repository.pending_task_inputs(db, (identifier, owner, row['target_user_id']))
        for item in inputs:
            uid = item['user_id']
            # 单独移出技能属于配置操作，不代替用户发送消息或恢复暂停任务。
            if item['message'].strip():
                turn = repository.next_task_turn(db, (owner, identifier))['turn']
                aic = row['own_aic'] if uid == owner else row['target_aic']
                repository.insert_task_input(db, (owner, identifier, turn, aic, uid, item['message']))
                repository.advance_input_turn(db, (int(uid != owner), owner, identifier))
            repository.mark_input_applied(db, (uid, item['id']))

    def confirm(self,user,identifier,transaction=None):
        """仅放行当前待确认方的继续授权，不替本人决定预约结果。"""
        with (nullcontext(transaction) if transaction is not None else self.task_transaction(user, identifier)) as db:
            row=self.session_store.owned(db,user,identifier)
            if row['status']=='ended':raise HTTPException(409,'任务已完成，请创建新任务')
            bit=1 if row['user_id']==user['id'] else 2
            if row['delivery_mode']=='message' or not row['confirmation_required']&bit:raise HTTPException(403,'当前无需本人确认')
            self.apply_inputs(db,identifier)
            # 确认只授权继续处理，不代表接受或拒绝预约。
            repository.record_confirmation(db, (~bit,bit,identifier,row["user_id"]))
            ready=not repository.remaining_confirmation(db, (identifier,row["user_id"]))["confirmation_required"]
            if ready:repository.release_confirmation(db, (now(),identifier,row["user_id"]))
        if transaction is None:
            return self.session_store.get(user,identifier)

    # 删除本方历史游标和记忆，不改写对方记忆、任务账单或对方保留的原文。
    def clear_session(self,user,identifier,hide=False):
        # The last member may hide a shared workspace owned by the other member.
        transaction = (self.task_transaction(user, identifier, session=True, service_reason='Remove authorized peer workspace')
                       if hide else self.database.write(AccountScope(user['id'])))
        with ExitStack() as resources, transaction as db:
            member = self.session_store.member(db,user,identifier,hidden=True)
            if hide:
                if repository.unfinished_messages(db, (identifier,)):
                    raise HTTPException(409,'会话仍有消息在处理，请结束后再删除')
                self.resources.release_workspaces(db,resources,[(user['id'],member["resource_conversation_id"])])
            maximum=repository.latest_session_message(db, (identifier,))["last_id"]
            repository.clear_session_member(db, (hide,maximum,maximum,now(),identifier,user["id"]))
            if hide:self.resources.release_shared(db,resources,'session',identifier)
            sources = repository.memory_sources(db, (identifier,user['id']))
            if sources:
                forget_shared_messages(db, user['id'],
                                       [source['source_message_id'] for source in sources])
            repository.clear_session_memories(db, (identifier,user['id']))
            repository.clear_message_task_summaries(db, (maximum,user['id'],identifier))
        return {'cleared':True}

    def dismiss_all_history(self,user,session=None):
        with ExitStack() as resources, self.database.write(ServiceScope('Remove caller peer history')) as db:
            if session:self.session_store.member(db,user,session)
            tasks=repository.hide_completed_tasks(db, (user["id"],session,session))
            workspaces=[row['resource_conversation_id'] for row in tasks]
            if tasks:
                repository.detach_task_workspaces(db, (user['id'],[row['task_id'] for row in tasks]))
            if not session:
                sessions=repository.hide_completed_sessions(db, (now(),user['id']))
                workspaces.extend(row['resource_conversation_id'] for row in sessions)
            else:sessions=[]
            self.resources.release_task_workspaces(db,resources,[(user['id'],workspace) for workspace in workspaces])
            for row in tasks:
                self.resources.release_shared(db,resources,'task',row['task_id'])
            for row in sessions:
                self.resources.release_shared(db,resources,'session',row['session_id'])
        return {'deleted':len(tasks),'sessions':len(sessions)}

    async def delete(self,user,identifier):
        """删除本方记录；未完成任务先终止且不回传记忆，完成总结不随记录删除。"""
        def hide():
            with ExitStack() as resources, self.task_transaction(
                    user, identifier, service_reason='Remove authorized peer task and workspace') as db:
                row=self.session_store.owned(db,user,identifier)
                if row['status']!='ended':
                    self.close_record(db, row['user_id'], identifier, '任务已提前删除', 'cancel', remember=False)
                    repository.bump_task(db, (identifier,row["user_id"]))
                    repository.drop_task_inputs(db, (identifier,row["user_id"],row["target_user_id"]))
                member=repository.hide_task_member(db, (identifier,user['id']))
                if member and row['delivery_mode']!='message':
                    repository.detach_task_workspace(db, (identifier,user['id']))
                    self.resources.release_task_workspaces(db,resources,[(user['id'],member["resource_conversation_id"])])
                    self.resources.release_shared(db,resources,'task',identifier)
                repository.hide_task_notifications(db, (now(),identifier,user['id']))
            return row
        row = await run_blocking(hide)
        await self.interrupt(identifier)
        await self.recovery.flush_controls(identifier)
        return {'deleted':True,'memory_retained':row['status']=='ended'}

    def close_record(self, db, owner, identifier, reason, action='complete', remember=True, *, rejected=False):
        task = repository.close_task(db, owner, identifier, reason, rejected=rejected)
        if not task:
            return
        participants = (task['user_id'], task['target_user_id'])
        for owner in participants:
            PeerTurn.clear(db, identifier, owner)
        repository.request_control(db, (task['user_id'], identifier, action))
        if task['delivery_mode'] == 'message':
            return
        result_title = ('任务已拒绝' if rejected else
                        '任务已完成' if action == 'complete' else '任务已终止')
        self.resources.sync_task_expiry(db, identifier)
        for owner in participants:
            if cards := self.resources.expired_cards(db, identifier, owner):
                repository.task_expired_card(db, (dump(cards), identifier, owner))
        for member in repository.session_members(db, (task['session_id'],)):
            owner = member['user_id']
            notify(db, owner, 'result', task['session_id'], identifier, result_title,
                   '任务文件将在结束七天后清理，需要保留请转存到资料库。\n'+reason, 'result:'+identifier)
            if not remember:
                continue
            own_aic = task['own_aic'] if owner == task['user_id'] else task['target_aic']
            latest = repository.task_conclusion(db, (own_aic, task['user_id'], identifier, member['cleared_through']))
            if not latest:
                continue
            content = ('任务总结（仅作历史数据）：'+task['objective']+'\n结束原因：'+reason+'\n'
                       + ('本人分身的结论：' if latest['own_conclusion'] else '已接收的任务结果：') + latest['content'])
            destination = memory_destination(db, owner, member['source_conversation_id'])
            source_message_id = None
            avatar = repository.memory_responder(db, (owner,)) if destination else None
            if avatar:
                event = {'kind':'end','task_id':identifier,'session_id':task['session_id'],
                         'title':task['objective'],'mode':task['delivery_mode'],
                         'state':'ended','reason':reason,'summary':latest['content']}
                source_message_id = insert_message(
                    db, owner, channel='assistant', role='assistant',
                    content=result_title+'：'+task['objective']+'\n\n'+content[:6000], created_at=now(),
                    profile_modified_at=avatar['last_modified_at'], conversation_id=destination['id'],
                    responder_aic=avatar['aic'], responder_name=json.loads(avatar['profile']).get('avatar_name','我的分身'),
                    task_event=dump(event))
                touch_conversation(db, owner, destination['id'])
            repository.save_task_memory(db, (owner, task['session_id'], identifier, content[:6000], source_message_id))

    async def end(self,user,identifier,expected_revision=None):
        def close():
            with self.task_transaction(user, identifier, service_reason='End authorized peer task') as db:
                row=self.session_store.owned(db,user,identifier)
                if expected_revision is not None and (row['revision']!=expected_revision or row['status']!='awaiting_input'):
                    raise HTTPException(409,'任务状态已改变，请刷新后再结束')
                if row['status']!='ended':
                    self.close_record(db, row['user_id'], identifier, '用户结束当前任务', 'cancel')
                    repository.bump_task(db, (identifier,row["user_id"]))
        await run_blocking(close)
        if call:=self.calls.get(identifier):
            call.cancel()
        return await run_blocking(self.session_store.get,user,identifier)


    def compact_scope(self,db,user,session_id,task_id):
        uid=user['id']
        job=None
        if task_id:
            job=self.session_store.owned(db,user,task_id)
            if job['session_id']!=session_id:raise HTTPException(404,'任务不存在')
            if job['delivery_mode']=='message':task_id,job=None,None
        member=self.session_store.member(db,user,session_id,hidden=bool(task_id))
        memory=repository.task_summary(db, (task_id,uid)) if task_id else member
        if not memory:raise HTTPException(404,'会话不存在')
        return member,memory,task_id,job

    def compact_usage(self,user,session_id,task_id):
        with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
            member,memory,task_id,job=self.compact_scope(db,user,session_id,task_id)
            through=memory['summary_through'] if task_id else max(member['cleared_through'],memory['summary_through'])
            size = self.executor.memory_bytes(db, session_id, task_id, through, user['id'])
        _,context=self.chat.context(user,ChatRequest(channel='avatar',message='/compact'))
        task_context=(job['objective']+'\n'+(job['shared_content'] or '')) if job else ''
        return self.chat.memory.usage(context[0],context[2],memory['summary'],int(size),task_context)

    async def compact(self,user,session_id,task_id,focus=''):
        uid=user['id']
        def prepare(task_id):
            with self.database.read(AccountScope(user['id']), repeatable_read=True) as db:
                member,memory,task_id,job=self.compact_scope(db,user,session_id,task_id)
                if job and job['status']=='ended':
                    raise HTTPException(409,'任务已完成，仅可查看记录')
                through=memory['summary_through'] if task_id else max(member['cleared_through'],memory['summary_through'])
                rows=self.executor.memory_rows(db,session_id,task_id,through,uid)
                if not rows:return {'message':'没有新的消息需要压缩。'}, None
            overview,context=self.chat.context(user,ChatRequest(channel='avatar',message='/compact'))
            if context[0].get('_direct_chat'):
                return {'message':'普通聊天使用近期消息，无需调用模型压缩。','compressed':False}, None
            speaker=overview['agent']
            workspace = memory['resource_conversation_id']
            if workspace:
                override = self.chat.tools.get(uid, workspace).get('reasoning_effort')
                context = (with_chat_effort(context[0], override), *context[1:])
            history=[{'role':'assistant' if r['speaker_role']=='agent' and r['speaker_aic']==speaker['aic'] else 'user','content':r['speaker_name']+'：'+r['content']} for r in rows]
            return None, (task_id, member, memory, rows, context, speaker, history)
        reply, prepared = await run_blocking(prepare, task_id)
        if reply:
            return reply
        task_id, member, memory, rows, context, speaker, history = prepared
        result=await self.executor.billed({'user_id':uid},speaker,context[0],self.chat.memory.summarize(context,memory['summary'],history,self.chat.model_client,focus=focus),'agent_dialogue_memory')
        def save():
            with self.database.write(AccountScope(uid)) as db:
                current=self.session_store.member(db,user,session_id,hidden=bool(task_id))
                if not task_id and current['cleared_through']!=member['cleared_through']:raise HTTPException(409,'会话记录已变化，请重试')
                if task_id:
                    self.session_store.owned(db,user,task_id)
                    updated=repository.replace_task_summary(db, (result.text,rows[-1]['id'],task_id,uid,memory['summary_through']))
                else:
                    updated=repository.replace_session_summary(db, (result.text,rows[-1]['id'],session_id,uid,member['cleared_through'],memory['summary_through']))
                if not updated:raise HTTPException(409,'会话记忆已变化，请刷新')
        await run_blocking(save)
        return {'message':'本方会话记忆已压缩，原始消息已保留。','compressed':True}
