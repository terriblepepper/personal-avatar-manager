"""Create a paired task and atomically confirm or reopen its submission."""
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
import json
from types import SimpleNamespace
import uuid

from fastapi import HTTPException

from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.db import dump, now
from avatar.conversation.collaboration import creation_repository as store
from avatar.conversation.collaboration.inbox import notify
from avatar.profiles.repository import ProfileRepository
from avatar.models.embedding import EmbeddingSettings


@dataclass(frozen=True)
class PeerRequest:
    scope: str
    key: str
    fingerprint: str

    @classmethod
    def from_body(cls, scope, key, body):
        if isinstance(body, SimpleNamespace):
            payload = {'max_rounds':None, 'kind':'chat', 'file_ids':[], **vars(body)}
            payload.pop('request_id', None)
        else:
            payload = body.model_dump(exclude={'request_id'})
        if payload.get('question_id') is None:
            payload.pop('question_id', None)
        if payload.get('expected_revision') is None:
            payload.pop('expected_revision', None)
        if payload.get('steer') is False:
            payload.pop('steer')
        raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        return cls(scope, key, hashlib.sha256(raw.encode()).hexdigest())

    def remember(self, db, user, task_id):
        store.remember(db, (user['id'], self.scope, self.key, self.fingerprint, task_id))


def check_capacity(db, owner):
    # Admission keeps the count and receipt in the same transaction.
    counts = store.capacity(db, (owner,))
    if counts['owned'] >= 8:
        raise HTTPException(429,'本人已有 8 个进行中或待接收的分身任务，请先处理或结束已有任务')
    if counts['total'] >= 64:
        raise HTTPException(429,'分身任务队列已满，请先处理或结束已有任务')


# 配对唯一约束覆盖正反两个方向；同一对分身只能有一个长期会话，任务可排队多个。
def create_dialogue(dialogues,user,body,source_conversation_id=None,db=None,request=None,*,prepared=False):
    request = request or PeerRequest.from_body('create', body.request_id, body)
    with (nullcontext(db) if db is not None else dialogues.database.write(
            ServiceScope('Admit an authorized peer request'), advisory_lock_key=user['id'])) as db:
        previous = store.previous(db, (user['id'], body.request_id))
        replayed = dialogues.replay(db, user, request, previous['id'] if previous else None)
        if replayed:
            return replayed
        mode=getattr(body,'delivery_mode','negotiation')
        objective = body.objective
        if prepared:
            if not (objective+body.shared_content).strip():
                raise HTTPException(422,'请补充要发送的内容')
        elif not objective.strip():
            raise HTTPException(422,'请补充要发送的内容或任务')
        own,target=dialogues.session_store.participants(db,user['id'],body.target_aic)
        store.lock_admission(db)
        check_capacity(db,user['id'])
        left,right=sorted((own['user_id'],target['user_id']))
        pair = store.paired(db, (left, right))
        sid = pair['id'] if pair else str(uuid.uuid4())
        stamp = now()
        if not pair:
            store.create_pair(db, (sid, left, right, user['id'], stamp, stamp))
        store.add_member(db, [(sid, left), (sid, right)])
        store.show_members(db, (sid, [left, right]))
        if source_conversation_id:
            source=dialogues.chat.chat_files.session(db,user['id'],source_conversation_id)
            if source['channel']!='peer':
                store.set_origin(db, (source_conversation_id, sid, user['id']))
        identifier=str(uuid.uuid4())
        limits = {r['user_id']:r['max_rounds'] for r in store.limits(db, ([left,right],))}
        limit=min(getattr(body,'max_rounds',None) or limits.get(user['id'],10),limits.get(target['user_id'],10))
        kind=getattr(body,'kind','chat');shared=getattr(body,'shared_content','')
        store.add_task(db, (identifier,user['id'],own['aic'],target['user_id'],target['aic'],
                   objective,body.request_id,stamp,stamp,'queued' if mode=='message' else 'awaiting_acceptance',
                   sid,limit,kind,shared,source_conversation_id,mode,mode=='message',prepared))
        store.task_member(db, [(identifier, left), (identifier, right)])
        draft_workspace=getattr(body,'resource_conversation_id',None)
        if draft_workspace and mode!='message':
            if draft_workspace!=source_conversation_id:raise HTTPException(422,'任务草稿工作区不匹配')
            taken = store.workspace_busy(db, (user['id'],draft_workspace,user['id'],draft_workspace))
            private_draft = store.private_draft(db, (draft_workspace,user['id']))
            if private_draft and not taken:
                store.link_workspace(db, (draft_workspace,identifier,user['id']))
                dialogues.resources.sync_task_expiry(db,identifier)
        proposal_id = None
        if prepared and mode!='message':
            title = json.loads(own['profile']).get('avatar_name','分身')
            proposal_id = store.first_message(db, (user['id'],identifier,own['aic'],title,user['id'],
                                       'agent',objective+shared,stamp,'awaiting_acceptance','send_message'))['id']
        elif shared and mode!='message':
            store.first_message(db, (user['id'],identifier,own['aic'],'用户授权共享资料',None,
                         'user','任务：'+objective+'\n\n'+shared,stamp,'',''))
        auto_accept = mode!='message' and dialogues.session_store.auto_accept_enabled(db,target['user_id'],own['user_id'])
        if mode!='message' and not auto_accept:
            notify(db,target['user_id'],'request',sid,identifier,'收到分身任务请求',objective,'request:'+identifier)
        store.touch_pair(db, (stamp,sid,user['id']))
        file_ids=getattr(body,'file_ids',[])
        file_source=source_conversation_id or (dialogues.resources.workspace(db,user['id'],sid) if file_ids else None)
        dialogues.resources.share(db,user,identifier,file_ids,file_source,attachments=request.scope=='intent')
        if proposal_id is not None and file_ids:
            store.attach_first_message(db, (proposal_id,user['id'],identifier,user['id']))
        if auto_accept:
            dialogues.accept({'id':target['user_id']},sid,identifier,transaction=db)
            notify(db,target['user_id'],'accepted',sid,identifier,'已自动同意分身任务',objective,'auto-accept:'+identifier)
        request.remember(db, user, identifier)
    return identifier


def confirm_submission(dialogues, user, identifier, body, request, *, receipt_only=False):
    with dialogues.database.write(ServiceScope('Confirm an authorized peer submission'), advisory_lock_key=user['id']) as db:
        row=dialogues.intent.load(db,user,identifier)
        task_id = dialogues.replay(db, user, request, row['task_id'])
        if not task_id:
            dialogues.intent.check_pending(row,'editing')
            saved=json.loads(row['document'])
            if saved.get('delivery_mode')=='negotiation' and not (body.objective+body.shared_content).strip():
                raise HTTPException(422,'请补充任务要求')
            if saved.get('retry_of'):check_retry(dialogues,db,user,saved['retry_of'])
            # 用户在表单内可搜索并选择任何当前公开且可用的其他分身，模型不授予身份权限。
            if not dialogues.targets(user,db=db,target_aic=body.target_aic):raise HTTPException(422,'目标分身已不可用，请重新搜索选择')
            task=SimpleNamespace(target_aic=body.target_aic,objective=body.objective,request_id='intent:'+identifier,
                kind='booking' if saved.get('requires_confirmation') else 'chat',
                delivery_mode=saved['delivery_mode'],shared_content=body.shared_content if body.share_content else '',max_rounds=None,file_ids=getattr(body,'file_ids',[]),resource_conversation_id=row['conversation_id'] if saved.get('origin')=='peer_task_draft' else None)
            task_id=dialogues.create(user,task,row['conversation_id'],db=db,request=request,prepared=True)
            saved.update(objective=body.objective,target_aic=body.target_aic,shared_content=task.shared_content)
            store.confirm_draft(db, (task_id,dump(saved),user['id'],identifier))
            dialogues.intent.record_result(db,row,'已确认'+('发送消息' if task.delivery_mode=='message' else '发起任务')+'，请求已进入通信队列。实际送达与失败原因请查看分身会话；尚不能视为已送达。',task_event={'kind':'start','task_id':task_id,'title':body.objective,'mode':task.delivery_mode,'state':'submitted','reason':'请求已提交，实际进度请查看对应会话。'})
        if receipt_only:
            row = store.task_session(db, (user['id'], task_id))
            if row is None:
                raise HTTPException(404,'任务不存在')
            return {'id': task_id, 'session_id': row['session_id']}
    return dialogues.session_store.get(user,task_id)


def check_retry(dialogues,db,user,identifier):
    row=dialogues.session_store.owned(db,user,identifier)
    if row['user_id']!=user['id']:raise HTTPException(403,'只有原请求发起人可以重新编辑发送')
    if not dialogues.session_store.retry_state(db,row,user['id'])['can_retry']:raise HTTPException(409,'请求仍在处理、尚未超时或已重新提交，请查看最新状态')
    return row

def retry_draft(dialogues,user,identifier,request_id):
    """仅超时终态可重新编辑；打开或取消表单均不调用模型、不发送。"""
    intent_id=str(uuid.uuid5(uuid.NAMESPACE_URL,user['id']+':retry:'+identifier+':'+request_id))
    with dialogues.database.write(ServiceScope('Prepare an authorized peer retry'), advisory_lock_key=user['id']) as db:
        task=check_retry(dialogues,db,user,identifier)
        previous = store.draft_for_retry(db, (user['id'], identifier))
        if previous:
            try:dialogues.intent.check_pending(previous,'editing')
            except HTTPException:previous=None
        if previous:intent_id=previous['id']
        else:
            if store.draft(db, (user['id'],intent_id)):raise HTTPException(409,'该重发草稿已取消或过期，请重新打开')
            workspace=dialogues.resources.workspace(db,user['id'],task['session_id'],identifier)
            avatar = ProfileRepository(dialogues.database).public_identity(task['target_user_id'], owner_only=True, db=db)
            if not avatar:raise HTTPException(409,'目标分身不可用')
            files = dialogues.resources.retry_file_ids(db,identifier,user['id'],workspace)
            document={'target_query':json.loads(avatar['profile']).get('avatar_name',''),'target_aic':avatar['aic'],
                      'objective':task['objective'],'shared_content':task['shared_content'],'skills':'',
                      'requires_confirmation':task['task_kind']=='booking','delivery_mode':task['delivery_mode'],
                      'origin':'peer_task_draft','session_id':task['session_id'],'retry_of':identifier,'file_ids':files}
            if task['message_prepared'] or store.from_intent(db, (user['id'],identifier)):
                document.update(objective=task['objective']+task['shared_content'],shared_content='')
            store.add_draft(db, (intent_id,user['id'],workspace,dump(document),now()))
    return dialogues.intent.get(user,intent_id)

def task_draft(dialogues,user,identifier,body):
    """用户主动创建任务时复用通信确认表单；保存草稿不会投递或调用模型。"""
    intent_id=str(uuid.uuid5(uuid.NAMESPACE_URL,user['id']+':task-draft:'+body.request_id))
    with dialogues.database.write(AccountScope(user['id'])) as db:
        pair=dialogues.session_store.member(db,user,identifier)
        peer=pair['right_user_id'] if pair['left_user_id']==user['id'] else pair['left_user_id']
        avatar = ProfileRepository(dialogues.database).public_identity(peer, owner_only=True, db=db)
        if not avatar:raise HTTPException(409,'目标分身不可用')
        embedding_status={'configured':EmbeddingSettings.configured(db,user['id']),'peerConfigured':EmbeddingSettings.configured(db,peer)}
        previous = store.draft(db, (user['id'],intent_id))
        if previous:
            dialogues.intent.check_pending(previous,'editing')
            saved=json.loads(previous['document'])
            if saved.get('session_id')!=identifier:raise HTTPException(409,'草稿属于另一会话')
            workspace=previous['conversation_id']
        else:workspace=dialogues.resources.new_workspace(db,user['id'],'分身任务草稿')
        objective=body.message
        document={'target_query':json.loads(avatar['profile']).get('avatar_name',''),'target_aic':avatar['aic'],
                  'objective':objective,'shared_content':'','requires_confirmation':False,'skills':'','delivery_mode':'negotiation',
                  'origin':'peer_task_draft','session_id':identifier}
        if previous:
            store.update_draft(db, (dump(document),user['id'],intent_id))
        else:store.add_draft(db, (intent_id,user['id'],workspace,dump(document),now()))
    return {**dialogues.intent.get(user,intent_id),'embedding_status':embedding_status}
