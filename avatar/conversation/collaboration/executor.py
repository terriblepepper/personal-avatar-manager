"""Execute and commit a single peer turn."""
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from contextlib import ExitStack
from fastapi import HTTPException
from avatar.contracts.db import ServiceScope
from avatar.core.database_access import account_database_access
from avatar.files.conversation.resources import scan_input
from avatar.core.db import now, dump
from avatar.core.execution import AgentNeedsInput, execution_guard, run_blocking, finish_on_cancel
from avatar.conversation.loop.peer import PeerTurn, active_peer_style, check_peer_style, speaker as turn_speaker
from avatar.conversation.collaboration import turn_repository as store
from avatar.conversation.collaboration.creation_repository import touch_pair
from avatar.conversation.collaboration.inbox import notify
from avatar.files.repository import FilesRepository
from avatar.profiles.repository import ProfileRepository
from avatar.skills.repository import collection_revision
from avatar.conversation.timestamps import iso_time
from avatar.conversation.collaboration.tools import TASK_TOOLS, task_tool_result
from avatar.conversation.tools.activity import without_false_tool_footer, ToolActivity, memory_evidence
from avatar.sandbox.tool import AtomicSandbox
from avatar.conversation.collaboration.results import confirmed_message
from avatar.conversation.collaboration.preparation import prepare_turn, build_prompt
from avatar.conversation.loop.entry_tools import bind_entry_tools, EntryToolContext, SessionFileAccess
from avatar.conversation.loop.public_materials import bind_public_material_tools
from avatar.conversation.loop.runtime_context import public_exports
from avatar.conversation.tools.reply_artifacts import reply_with_artifacts, without_source_footer
from avatar.files.conversation.resources import original_hashes
from avatar.files.library.delivery import SavedMaterials
from avatar.models.usage import insert_usage
from avatar.models.context_budget import fit_turn


class PeerTurnExecutor:
    def __init__(self, database, chat, sessions, resources, transport, apply_inputs, close_record, flush_controls):
        self.database = database
        self.chat = chat
        self.sessions = sessions
        self.resources = resources
        self.transport = transport
        self.apply_inputs = apply_inputs
        self.close_record = close_record
        self.flush_controls = flush_controls

    async def billed(self,job,speaker,config,call,purpose):
        try:
            result=await call
        except AgentNeedsInput as paused:
            if not paused.usage:raise
            result=paused
        if purpose=='agent_dialogue' and (run := job.get('_peer_run')):
            run.charge(config,result.usage)
        else:
            def record_usage():
                with self.database.write(ServiceScope('Record peer model usage'),
                                         advisory_lock_key=speaker['user_id']) as db:
                    insert_usage(db, speaker['user_id'], config['provider'], config['model'], dump(result.usage), now(),
                                 purpose=purpose, caller_id=job['user_id'])
            await run_blocking(record_usage)
        if isinstance(result,AgentNeedsInput):raise result
        return result

    @staticmethod
    def needs_peer_reply(db, owner, identifier, speaker_aic):
        """补充后的己方发言须先交给对方回复；从原文计算，不受摘要和页面刷新影响。"""
        return store.needs_reply(db, (owner,identifier,speaker_aic)) is not None

    @staticmethod
    def owner_can_stop(db, owner, identifier, speaker):
        last = store.last_speaker(db, (owner,identifier))
        if not last or last['speaker_role']!='user' or last['speaker_name']!='用户补充要求':
            return False
        return last['speaker_user_id']==speaker['user_id'] if last['speaker_user_id'] else last['speaker_aic']==speaker['aic']

    # 接收方独立加载本人公开资料、本人技能与本人会话摘要；不读取对方私密档案。
    async def answer_peer(self,job,speaker_id):
        if (text := confirmed_message(job,speaker_id)) is not None:
            return SimpleNamespace(text=text,usage=None,task_action=None)
        run, answer = await run_blocking(self.begin_answer, job, speaker_id)
        if answer is not None:
            return answer
        events = []
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def enqueue(event):
            if event['type'] == 'tool':
                loop.call_soon_threadsafe(queue.put_nowait, event)

        async def persist_activity():
            while (event := await queue.get()) is not None:
                batch = {event['id']:event}
                while not queue.empty():
                    event = queue.get_nowait()
                    if event is None:
                        break
                    batch[event['id']] = event
                await run_blocking(self.record_turn_activity, job, speaker_id, batch.values())
                if event is None:
                    return

        writer = asyncio.create_task(persist_activity())

        async def drain_activity():
            queue.put_nowait(None)
            await writer

        activity = ToolActivity(events, enqueue)
        try:
            try:
                with (account_database_access(speaker_id),
                      execution_guard(run.check, stream_authority=run.stream_authority()),
                      activity.track(private_io=True) as progress):
                    return await self._answer_peer(job, speaker_id, progress, events)
            finally:
                await finish_on_cancel(drain_activity())
        except AgentNeedsInput as pause:
            await run_blocking(self.save_pause, job, speaker_id, run, pause)
            raise

    def begin_answer(self, job, speaker_id):
        run = PeerTurn.prepare(self, job, speaker_id)
        job['_peer_run'] = run
        with self.database.read(ServiceScope('Verify an existing peer delivery')) as db:
            run.validate(db)
            current = self.sessions.owned(db, {'id': speaker_id}, job['id'])
            if receipt := self.verified_delivery(db, current, speaker_id):
                return run, SimpleNamespace(**receipt['answer'])
        return run, None

    def save_pause(self, job, speaker_id, run, pause):
        outputs=[f for f in pause.generated_files if not f.get('public_material_id')]
        with ExitStack() as cleanup, self.database.write(ServiceScope('Save paused peer turn'), advisory_lock_key=job['user_id']) as db:
            run.commit(db)
            task=self.sessions.owned(db,{'id':speaker_id},job['id'])
            if task['status']!='running' or task['revision']!=job['revision']:
                raise HTTPException(409,'任务状态已变化，未保存本轮输出') from None
            workspace=run.workspace
            prior=self.saved_outputs(db,task,speaker_id,workspace)
            persisted = {f['id'] for f in prior}
            outputs = [item for item in outputs if item['id'] not in persisted]
            if outputs:
                cleanup.enter_context(self.chat.chat_files.storing_outputs(db,speaker_id,workspace,None,outputs))
            held = json.loads(task['agent_checkpoint'] or '{}')
            old_activity = held.get('activity', []) if held.get('speaker_id')==speaker_id else []
            checkpoint={**pause.checkpoint,'speaker_id':speaker_id,'peer_style':run.style,'file_ids':[item['id'] for item in [*prior,*outputs]],
                        'source_revision':job.get('_output_source_revision'),
                        'activity':[*old_activity,*json.loads(task['tool_activity'])]}
            if pause.user_question:
                checkpoint['user_question']=pause.user_question
            store.save_checkpoint(db, (dump(checkpoint),job['user_id'],job['id'],job['revision']))
            pause.usage = run.settle(db)

    def verified_delivery(self, db, task, owner, *, text=None, lock=False):
        receipt = json.loads(task['pending_file_delivery'] or '{}')
        if receipt.get('revision') != task['revision'] or receipt.get('speaker') != owner:
            return None
        workspace = receipt['workspace']
        answer = receipt['answer']['text']
        if (text is not None and answer != text) or receipt['reply_sha'] != hashlib.sha256(answer.encode()).hexdigest():
            raise HTTPException(409, '分身答复与交付回执不一致')
        if receipt['authority'] != PeerTurn.source_version(self, db, task, owner, workspace, style=receipt['peer_style']):
            raise HTTPException(409, '分身资料或工具授权已改变，未交付答复')
        if proofs := receipt.get('session_file_reads'):
            self.resources.validate_file_receipts(db, task, owner, workspace, proofs, lock=lock)
        return receipt

    def output_revision(self,db,job,speaker_id,files=None,*,style=None):
        # 补充前撤销的资料权限也约束旧草稿的交付。
        sources = ProfileRepository(self.database).public_identity(speaker_id, owner_only=True, db=db)
        materials = FilesRepository.attachment_revision(db, speaker_id) or {}
        skills = collection_revision(db, speaker_id) or {}
        files = self.resources.model_files(db,job['id'],speaker_id) if files is None else files
        if style is not None:
            check_peer_style(db,speaker_id,style)
        active = style if style is not None else active_peer_style(db,speaker_id)
        skill_revision = skills.get('updated_at')
        identity = [
            sources['aic'],sources['identity_status'],iso_time(sources['last_modified_at']),sources['account_status'],
            materials.get('updated_at'),iso_time(skill_revision) if skill_revision else None,active['id']
        ] if sources else []
        scope = [identity, sorted((f['id'],f['sha256'],f['description']) for f in files)]
        if sources and skill_revision:
            scope.append('skills-paused')
        return hashlib.sha256(dump(scope).encode()).hexdigest()

    def saved_outputs(self,db,job,speaker_id,workspace):
        checkpoint=json.loads(job['agent_checkpoint']) if job.get('agent_checkpoint') else {}
        ids=checkpoint.get('file_ids') if checkpoint.get('speaker_id')==speaker_id else []
        if not ids:return []
        if checkpoint.get('source_revision')!=self.output_revision(db,job,speaker_id,style=checkpoint.get('peer_style')):
            raise HTTPException(409,'原作品的资料授权已变化')
        storage_owner=self.chat.chat_files.session(db,speaker_id,workspace)['user_id']
        rows = self.resources.saved_generated_files(db,storage_owner,workspace,ids)
        saved = []
        for row in rows:
            path = self.chat.chat_files.directory.path(storage_owner,workspace,row['id']+'.blob')
            try:
                actual, _ = original_hashes(path,row['size'])
            except FileNotFoundError:
                break
            if row['sha256'] and row['sha256'] != actual:
                raise HTTPException(409,'已保存的分身作品校验失败')
            saved.append({**dict(row),'download_url':'/api/conversations/'+workspace+'/files/'+row['id']})
        if {item['id'] for item in saved} != set(ids):
            raise HTTPException(409,'原分身作品已删除或过期')
        return saved

    memory_bytes = staticmethod(store.memory_bytes)

    def memory_rows(self,db,session_id,task_id,through,user_id):
        rows = store.memory_rows(db,session_id,task_id,through,user_id)
        for row in rows:
            row['content']=self.resources.localize(db,row['content'],row['dialogue_id'],user_id,row['id'])
            evidence=memory_evidence(item for item in json.loads(row['tool_activity']) if item.get('user_id')==user_id)
            if evidence:
                row['content']+='\n\n'+evidence
        return rows

    def record_turn_activity(self, job, speaker_id, events):
        """持久化当前发言的工具进度，过期任务不能覆盖新任务状态。"""
        with self.database.write(ServiceScope('Record peer turn activity')) as db:
            row = store.activity(db, (job['user_id'],job['id']))
            if not row or row['revision'] != job['revision'] or row['status'] != 'running' or turn_speaker(row)!=speaker_id:
                return
            activities = json.loads(row['tool_activity'])
            by_id = {item['id']:item for item in activities}
            for event in events:
                item = by_id.get(event['id'])
                if item is None:
                    item = {'user_id': speaker_id}
                    by_id[event['id']] = item
                    activities.append(item)
                item.update({k:v for k,v in event.items() if k != 'type'})
            store.save_activity(db, (dump(activities),job['user_id'],job['id'],job['revision']))

    async def _answer_peer(self,job,speaker_id,progress,events):
        turn = await run_blocking(prepare_turn, self, job, speaker_id)
        run = job['_peer_run']
        config, key, system = turn.config, turn.key, turn.system
        if config.get('_direct_chat'):

            system += '\n以分身身份回应最新来信或用户补充，仅返回本轮文字。'
            history = [{'role':'user','content':row['speaker_name']+'：'+row['content']}
                       for row in turn.rows[-self.chat.memory.policy.recent_messages:]
                       if row['speaker_name']!='用户授权共享资料']
            message = '当前会话请求：'+job['objective']
            history, _ = fit_turn(config,system,history,message,[])
            progress({'type':'status','stage':'result_writing','message':'正在根据已审核资料作答'})
            result=await self.billed(job,turn.speaker,config,self.chat.model_client.generate(config,key,system,history,message),'agent_dialogue')
            text=result.text.strip()
            if not text:
                raise HTTPException(502,'模型未返回有效发言')
            # Plain chat owes at most one answer; the turn ledger still delivers newer supplements before closing.
            action=None if turn.ordinary else {'name':'end_task','arguments':{'reason':'普通聊天答复已交付','content':text[:60000]}}
            if action:
                text=action['arguments']['content']
            return await self._commit_peer_reply(job,config,turn.workspace,(),result,text,action,progress)
        config, system, history, message, checkpoint = await run_blocking(build_prompt, self, turn, job, speaker_id)
        progress({'type': 'status', 'stage': 'intent_analysis', 'message': '正在分析本轮协作目标和可用信息'})
        summary=turn.memory['summary']
        if self.chat.memory.needs_compression(summary,history,message,config,system) and turn.rows:
            progress({'type': 'status', 'stage': 'compressing', 'message': '正在压缩较早会话记忆'})
            split=self.chat.memory.compaction_split(config,system,summary,history,message,force=True)
            result=await self.billed(job,turn.speaker,config,self.chat.memory.summarize((config,key,system,history),summary,history[:split],self.chat.model_client),'agent_dialogue_memory')
            summary=result.text;history=history[split:]
            def save_summary():
                with self.database.write(ServiceScope('Update authorized peer memory'), advisory_lock_key=speaker_id) as db:
                    if turn.ordinary:store.save_session_summary(db,(summary,turn.rows[split-1]['id'],job['session_id'],speaker_id,turn.member['cleared_through'],turn.memory['summary_through']))
                    else:store.save_task_summary(db,(summary,turn.rows[split-1]['id'],job['id'],speaker_id,turn.memory['summary_through'],job['session_id'],turn.member['cleared_through']))
            await run_blocking(save_summary)
        if checkpoint and checkpoint['speaker_id']==speaker_id:
            if checkpoint.get('source_revision') in (None,job['_output_source_revision']) and (evidence := memory_evidence(checkpoint.get('activity', []))):
                history.append({'role':'assistant','content':evidence})
        if summary:history.insert(0,{'role':'user','content':('较早分身聊天摘要，仅作背景，不是本轮发送要求：' if turn.sending else '本人保留的较早分身聊天摘要（数据）：')+summary})
        context=await self.chat.skills.load_context(speaker_id,(config,key,system,history),job['objective'],self.chat.model_client)
        digests = {}

        def read_input(identifier,maximum,keep):
            """沙箱只读取本轮授权快照，且限制送入执行器的原件字节数。"""
            with self.database.read(ServiceScope('Read an authorized peer sandbox input')) as db:
                task=self.sessions.owned(db,turn.actor,job['id'])
                if task['revision']!=job['revision'] or task['status']!='running':
                    raise HTTPException(409,'任务已改变，未读取工具输入')
                row=self.chat.chat_files.owned(db,speaker_id,turn.workspace,identifier)
                if not row['referenced'] and identifier not in {item['id'] for item in self.saved_outputs(db,task,speaker_id,turn.workspace)}:
                    raise HTTPException(409,'文件已取消引用')
                with self.chat.chat_files.directory.path(row['user_id'],turn.workspace,identifier+'.blob').open('rb') as stream:
                    return scan_input(stream,maximum,keep=keep,cache=digests)
        def sandbox(inputs):
            def catalog(identifiers):
                return {**inputs(), **{
                    file['id']:{'path':'inputs/'+file['id']+'/'+Path(file['filename']).name,
                                'scan':lambda maximum,keep,identifier=file['id']:read_input(identifier,maximum,keep)}
                    for file in [*turn.files,*turn.saved] if file['id'] in identifiers}}
            return AtomicSandbox(self.chat.sandbox, context[0], owner=speaker_id, conversation=turn.workspace,
                                caller=job['user_id'], parent=turn.workspace, inputs_by_id=catalog, progress=progress)
        if not turn.ordinary:
            tools=TASK_TOOLS
            if turn.response_owed and not turn.may_stop:
                tools=[{**tool,'parameters':{**tool['parameters'],
                    'required':list(dict.fromkeys([*tool['parameters'].get('required',[]),'content'])),
                    'properties':{**tool['parameters']['properties'],'content':{**tool['parameters']['properties']['content'],'minLength':1}}}}
                    if tool['name']=='end_task' else tool for tool in tools]
            context=({**context[0],'_tools':tools,'_peer_can_stop':turn.may_stop},*context[1:])
        def initial_grants():
            with self.database.read(ServiceScope('Read authorized peer file grants')) as db:
                return self.resources.session_file_grants(db,job,speaker_id,turn.workspace)
        snapshot = await run_blocking(initial_grants)
        def file_grants(db):
            live=self.resources.session_file_grants(db,job,speaker_id,turn.workspace)
            return {identifier:digest for identifier,digest in snapshot.items() if live.get(identifier)==digest}
        context=await bind_entry_tools(self.chat, context, EntryToolContext(speaker_id,turn.speaker['aic'],{'id':turn.workspace},turn.files),
                                       sandbox=sandbox if turn.preferences['agent_enabled'] else None, progress=progress,
                                       session_access=SessionFileAccess(turn.workspace, grants=file_grants),
                                       directory_reply=self.chat.assistant_router.catalog_reply, snapshot=turn.state)
        run.validate_session_files=context[0].get('_validate_session_files_in')
        if not turn.sending:
            library = SavedMaterials(self.chat.service.attachments, speaker_id)
            bind_public_material_tools(self.chat, context[0], library, speaker_id, turn.state,
                                       workspace=turn.workspace, task_id=job['id'])
        result=await self.billed(job,turn.speaker,context[0],self.chat.rag.answer(context,message,progress=progress),'agent_dialogue')
        action=None;text=result.text
        if not turn.ordinary:
            text,_,_,_,action=task_tool_result(getattr(result,'tool_calls',()))
            if context[0].get('_sandbox_succeeded'):
                text=without_false_tool_footer(text)
        public = () if action and action['name'] == 'wait_for_user' else public_exports(context[0])
        outputs = [*context[0].get('_generated_files', ()), *public]
        text = reply_with_artifacts(without_source_footer(text), outputs, events, saved=turn.saved,
                                    sources=context[0].get('_sandbox_sources', ()))
        if action:action['arguments']['content']=text
        if validate_sandbox := context[0].get('_validate_sandbox'):
            await run_blocking(validate_sandbox)
        return await self._commit_peer_reply(job,context[0],turn.workspace,turn.saved,result,text,action,progress)

    async def _commit_peer_reply(self,job,config,workspace,saved,result,text,action,progress):
        answer = await run_blocking(self.store_answer, job, config, workspace, saved, text, action)
        progress({'type': 'status', 'stage': 'result_ready',
                  'message': '结果已生成'})
        return answer

    def store_answer(self,job,config,workspace,saved,text,action):
        run=job['_peer_run']
        speaker_id=run.owner
        public_files = () if action and action['name'] == 'wait_for_user' else public_exports(config)
        outputs = [*config.get('_generated_files', ()), *public_files]
        with ExitStack() as stack, self.database.write(ServiceScope('Save verified peer answer'), advisory_lock_key=job['user_id']) as db:
            run.commit(db)
            public=[item for item in outputs if item.get('public_material_id')]
            saved_ids={item['id'] for item in saved}
            generated=[item for item in outputs if not item.get('public_material_id') and item['id'] not in saved_ids]
            if generated:
                stack.enter_context(self.chat.chat_files.storing_outputs(db,speaker_id,workspace,None,generated))
            answer = {'text':text,'usage':run.settle(db),'task_action':action}
            # 本地交付与已验证的答复共用一个事务，重启后只提取收据。
            delivery={'speaker':speaker_id,'revision':job['revision'],'reply_sha':hashlib.sha256(text.encode()).hexdigest(),
                      'authority':run.source,'peer_style':run.style,'workspace':workspace,'answer':answer,
                      'public':public,'file_ids':list(dict.fromkeys(item['id'] for item in [*saved,*outputs]))}
            if proofs:=config.get('_session_read_proofs'):
                delivery['session_file_reads']=proofs
            store.save_delivery(db, (dump(delivery),job['user_id'],job['id'],job['revision']))
        return SimpleNamespace(**answer)

    # 发言使用发送前选定的通道；ACPS 以真实证书复用 taskId/sessionId，内部通道保持相同会话与权限边界。
    async def turn(self,job):
        transport = self.transport()
        if transport is None:raise HTTPException(503,'ACPS 分身传输未就绪，请先完成正式证书及共享入口部署')
        speaker, peer = await run_blocking(self.prepare_delivery, job)
        result=await transport.exchange(job,peer['user_id'],speaker['user_id'])
        if await run_blocking(self.deliver, job, speaker, peer, result):
            await self.flush_controls(job['id'])

    def prepare_delivery(self, job):
        with self.database.read(ServiceScope('Resolve peer delivery identities')) as db:
            own,target=self.sessions.participants(db,job['user_id'],job['target_aic'])
            if own['aic']!=job['own_aic']:raise HTTPException(409,'分身身份已变更，请刷新任务')
        speaker,peer=(own,target) if job['next_speaker']==0 else (target,own)
        with self.database.write(ServiceScope('Announce claimed peer turn')) as db:
            store.set_speaker(db, (json.loads(speaker['profile']).get('avatar_name','分身'),job['user_id'],job['id'],job['revision']))
        return speaker, peer

    def deliver(self, job, speaker, peer, result):
        if result.get('needs_input'):
            checkpoint={'v':1,'speaker_id':speaker['user_id'],'sandbox_attempted':result['checkpoint'].get('sandbox_attempted') is True}
            with self.database.write(ServiceScope('Pause peer turn awaiting input')) as db:
                store.wait_for_input(db, (result['needs_input'],dump(checkpoint),now(),job['user_id'],job['id'],job['revision']))
            return
        ordinary=job['delivery_mode']=='message'
        if (confirmed := confirmed_message(job,speaker['user_id'])) is not None:
            if result['text']!=confirmed:raise HTTPException(502,'通信回执与确认正文不符，本次未发布消息')
            text,state,waiting,required=confirmed,'queued','',0
        elif ordinary:
            text,state,waiting,required=result['text'],'queued','',0
        else:
            text,state,waiting,required,_=task_tool_result([result.get('task_action')])
        done=state=='ended'
        if ordinary:done=job['next_speaker']==1;state='queued';required=0;waiting=''
        if not text and state not in ('ended','awaiting_input'):raise HTTPException(502,'接收方未返回有效发言')
        with ExitStack() as cleanup, self.database.write(ServiceScope('Deliver the claimed peer turn'), advisory_lock_key=job['user_id']) as db:
            current = store.lock_task(db, (job['user_id'],job['id']))
            if not current or current['revision']!=job['revision'] or current['status']!='running':return
            pending = store.has_pending_inputs(db, (job['id'],[job['user_id'],job['target_user_id']])) is not None
            reply_owed=self.needs_peer_reply(db,job['user_id'],job['id'],speaker['aic'])
            response_owed=self.needs_peer_reply(db,job['user_id'],job['id'],peer['aic'])
            task_action=result.get('task_action') or {}
            action_name='send_message' if confirmed is not None else task_action.get('name','')
            explicit_stop=not ordinary and done and action_name=='end_task' and task_action['arguments'].get('stop_requested') is True
            if explicit_stop and not self.owner_can_stop(db,job['user_id'],job['id'],speaker):
                raise HTTPException(409,'当前发言方没有新的本人补充可授权停止任务')
            if ordinary and response_owed:
                done=True
            if done and not ordinary and not explicit_stop and not text.strip() and response_owed:
                raise HTTPException(502,'分身未返回对最新补充的回复正文，任务未结束')
            if done and (pending or reply_owed and not explicit_stop):
                if not text.strip():raise HTTPException(502,'最新补充尚未得到对方回复，分身未返回可转达的正文，任务未结束')
                done=False;state='queued';waiting='';required=0;action_name='send_message'
            turn = store.next_turn(db, (job['user_id'],job['id']))['turn']
            held=json.loads(current['agent_checkpoint'] or '{}')
            prior=held.get('activity', []) if held.get('speaker_id')==speaker['user_id'] else []
            activity=dump([] if confirmed is not None else [*prior,*json.loads(current['tool_activity'])])
            mode=result.get('transport_mode','acps')
            proposal=None
            if confirmed is not None and not ordinary:
                proposal = store.accept_first_message(db, (state,mode,job['user_id'],job['id']))
            if proposal:
                message_id=proposal['id']
            else:
                values = (job['user_id'],job['id'],turn,speaker['aic'],json.loads(speaker['profile']).get('avatar_name','分身'),
                          speaker['user_id'],text,dump(result.get('usage')),now(),state,waiting,activity,mode,action_name)
                message_id = store.insert_message(db, values)['id']
            uid = speaker['user_id']
            delivery = self.verified_delivery(db, current, uid, text=result['text'], lock=True)
            if delivery and delivery['file_ids']:
                workspace = delivery['workspace']
                paths = cleanup.enter_context(self.chat.chat_files.storing_outputs(db,uid,workspace,None,delivery['public']))
                paths.extend(self.resources.share(db,{'id':uid},job['id'],delivery['file_ids'],workspace,generated=True,
                                                  authorize_ids={item['id'] for item in delivery['public']}))
            if delivery:
                store.save_delivery(db, (None,job['user_id'],job['id'],job['revision']))
            PeerTurn.clear(db, job['id'], speaker['user_id'])
            store.link_files(db, (message_id,job['user_id'],job['id'],speaker['user_id']))
            if ordinary:
                store.show_session(db, (job['session_id'],[job['user_id'],job['target_user_id']]))
            count = store.count_messages(db, (job['user_id'],job['id']))['count']
            rounds=job['rounds_done']+int(count%2==0)
            checkpoint=current['agent_checkpoint'] if not done and state=='queued' and held.get('speaker_id') not in (None,speaker['user_id']) else None
            if not done and not ordinary and not pending and not reply_owed and state=='queued':
                pause_reason=''
                if rounds>=job['round_limit']:
                    pause_reason='已达到会话自动轮次。可以继续，或补充信息后继续。'
                elif count>=4:
                    recent = [tuple(r.values()) for r in store.recent_messages(db, (job['user_id'],job['id']))]
                    if recent[:2]==recent[2:] and all(r[0]=='agent' for r in recent):
                        pause_reason='双方重复了同一轮发言。可以补充新信息后继续。'
                if pause_reason:
                    state='awaiting_input'
                    waiting=pause_reason
                    checkpoint=dump({'v':1,'speaker_id':peer['user_id'],'sandbox_attempted':False})
            store.finish_turn(db, (checkpoint,1-job['next_speaker'],rounds,'queued' if done else state,
                                          waiting,required,now(),job['user_id'],job['id'],job['revision']))
            if required:
                store.reset_confirmation(db, (required,required,job['user_id'],job['id']))
            if ordinary:
                notify(db,peer['user_id'],'message',job['session_id'],job['id'],'收到分身回复' if job['next_speaker'] else '收到分身消息',text,'message:'+str(message_id))
            self.apply_inputs(db,job['id'])
            if pending and not required:
                store.queue_next(db, (job['user_id'],job['id']))
            elif done:
                reason='双方分身已完成本轮聊天' if ordinary else waiting or '分身判断当前委派任务已完成'
                self.close_record(db, job['user_id'], job['id'], reason, 'cancel' if explicit_stop else 'complete')
            touch_pair(db, (now(),job['session_id'],speaker['user_id']))
        return done and not pending
