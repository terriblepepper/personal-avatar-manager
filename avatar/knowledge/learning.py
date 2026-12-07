"""仅学习本人 Web 对话的用户气泡；独立风格记忆不随会话删除，用户已授权自动通过。"""
import json
import time
import uuid
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from avatar.accounts.repository import AccountRepository
from avatar.profiles.repository import ProfileRepository
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import account_database_access
from avatar.core.execution import run_blocking
from avatar.knowledge.active_soul_repository import approved_soul_id
from avatar.knowledge import repository
from avatar.core.db import dump,event,now
from avatar.models.model_config import require_complete
from avatar.models.embedding import EmbeddingSettings,require_embedding
from avatar.knowledge.style_traits import extract_style,style_evidence,StyleTraits,contextual_document
from avatar.knowledge.soul_document import approved_style, FIELDS, utc_stamp
from avatar.knowledge.repository import (
    auto_style_advance, configure_learning, learning_cursors, learning_status, reset_learning,
)


NEEDS_ACTIVE_SOUL = '请先创建 Soul 并通过审核，待生效后再使用表达风格学习。'


class StyleLearning:
    def __init__(self,knowledge,sampling=None):
        self.knowledge=knowledge
        self.database=knowledge.database
        self.sampling=sampling
        self.checked=0

    def conversation(self, db, user_id, identifier):
        row = self.sampling.owned_conversation(db,user_id,identifier)
        if row is None:
            raise HTTPException(404,'本人对话不存在')
        return row

    def samples(self, db, user_id, cursors, limit):
        return self.sampling.samples(db,user_id,cursors,limit) if cursors else []

    @staticmethod
    def active_build(db, owner):
        return approved_soul_id(db,owner)

    @staticmethod
    def reset_settings(db, owner):
        reset_learning(db,owner)

    def status(self,user,identifier):
        with self.database.read(AccountScope(user['id'])) as db:
            owner = user['id']
            self.conversation(db,owner,identifier)
            can_enable = self.active_build(db,owner) is not None
            state = learning_status(db,owner,identifier)
        return {'enabled':can_enable and bool(state['enabled']),'can_enable':can_enable,
                'last':state['last'],'learned_at':state['learned_at']}

    def configure(self,user,identifier,enabled):
        with self.database.write(AccountScope(user['id'])) as db:
            self.conversation(db,user['id'],identifier)
            if enabled and not self.active_build(db,user['id']):
                raise HTTPException(409,NEEDS_ACTIVE_SOUL)
            configure_learning(db,user['id'],identifier,enabled)
            event(db,user['id'],user['username'],'soul 持续学习设置',identifier,actor_id=user['id'])
        return self.status(user,identifier)

    def queue(self,user,identifier=None,automatic=False,day=None,conversation_ids=None):
        day=day or datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        with self.database.write(AccountScope(user['id'])) as db:
            selected = list(dict.fromkeys(conversation_ids or ([identifier] if identifier else [])))
            for cid in selected:self.conversation(db,user['id'],cid)
            parent=self.active_build(db,user['id'])
            if not parent:
                if automatic:return {'queued':False,'reason':'no_active_soul'}
                raise HTTPException(409,NEEDS_ACTIVE_SOUL)
            if automatic and repository.learned_today(db,user['id'],day):return {'queued':False,'reason':'today'}
            if repository.learning_in_progress(db,user['id']):
                if automatic:return {'queued':False,'reason':'running'}
                raise HTTPException(409,'请等待当前风格学习或索引重构完成')
            cursors = learning_cursors(db,user['id'],selected,automatic)
            rows = self.samples(db,user['id'],cursors,200)
            samples=[];sources={};size=0
            for row in rows:
                if not row['content'].strip():continue
                if samples and size+len(row['content'])>40000:break
                text = row['content'][:40000]
                samples.append({'conversation_id':row['conversation_id'],'message_id':row['id'],'text':text})
                sources[row['conversation_id']]=row['id'];size+=len(text)
            if not samples:return {'queued':False,'reason':'no_new_messages'}
            account=AccountRepository.session_account(db,user['id'])
            profile=ProfileRepository.avatar(db,user['id'])
            if not account or account['account_status']!='active' or not profile:raise HTTPException(409,'请先完成个人资料审核并创建分身')
            require_complete(self.knowledge.chat.service.models.current(db,user['id']))
            require_embedding(EmbeddingSettings.current(db,user['id']))
            build_id=str(uuid.uuid4());stamp=now()
            repository.revise_build(db,user['id'],build_id,{
                'id':build_id,'user_id':user['id'],'prompt':'从新的本人气泡持续学习表达风格','asset_ids':'[]',
                'profile_snapshot':profile['profile'],'profile_revision':utc_stamp(profile['last_modified_at']),
                'status':'queued','stage':'等待学习新的本人气泡','phase':'learning','origin':'learning',
                'parent_build':parent,'created_at':stamp,'updated_at':stamp,
            },create=True)
            repository.new_learning_run(db,build_id,user['id'],automatic,day,
                dump([{'conversation_id':key,'through':value} for key,value in sources.items()]),dump(samples))
            event(db,user['id'],user['username'],'soul 持续学习开始',build_id,actor_id=user['id'])
        return {'queued':True,'id':build_id,'message_count':len(samples)}

    def retry(self,user):
        with self.database.read(AccountScope(user['id'])) as db:
            row=repository.failed_learning(db,user['id'])
            if not row:raise HTTPException(409,'没有失败的学习任务')
            requested=[item['conversation_id'] for item in json.loads(row['sources'])]
            available=self.sampling.available(db,user['id'],requested)
            ids=[identifier for identifier in requested if identifier in available]
        if not ids:raise HTTPException(409,'原会话已清理，请在本人会话中学习新气泡')
        return self.queue(user,conversation_ids=ids)

    def schedule(self,day=None):
        if day is None and time.monotonic()-self.checked<60:return
        self.checked=time.monotonic()
        day=day or datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        with self.database.read(ServiceScope('Find accounts eligible for automatic Soul learning')) as db:
            users=[AccountRepository.session_account(db,uid) for uid in repository.learning_candidates(db,day)]
        for user in users:
            if not user or user['account_status']!='active':
                continue
            try:
                with account_database_access(user['id']):
                    self.queue(user,automatic=True,day=day)
            except HTTPException:
                continue

    def _inputs(self,row):
        owner=row['user_id']
        with account_database_access(owner), self.database.read(AccountScope(owner),repeatable_read=True) as db:
            parent=self.active_build(db,owner)
            if not parent:raise HTTPException(409,NEEDS_ACTIVE_SOUL)
            if parent!=row['parent_build']:raise HTTPException(409,'生效 Soul 已变化，请重新发起风格学习')
            run=repository.learning_run(db,owner,row['id'])
            if not run:raise HTTPException(409,'学习任务不存在')
            samples=json.loads(run['samples'])
            memory=repository.learning_memory(db,owner)
            previous=json.loads(memory['document']) if memory else None
            active=approved_style(db,owner)
        return parent,run,samples,previous,active

    async def process(self,row,config,key,worker):
        k=worker
        parent,run,samples,previous,active=await run_blocking(self._inputs,row)
        observations=[];chunks=[];chunk=[];size=0
        for sample in samples:
            for start in range(0,len(sample['text']),8000):
                text=sample['text'][start:start+8000]
                if chunk and size+len(text)>8000:chunks.append(chunk);chunk=[];size=0
                chunk.append(text);size+=len(text)
        if chunk:chunks.append(chunk)
        for index,chunk in enumerate(chunks):
            k.percent,k.stage=10+int(index/max(1,len(chunks))*65),'学习本人表达 '+str(index+1)+'/'+str(len(chunks))
            for observation in await extract_style(k,row,config,key,chunk):
                observations.append(observation)
        k.percent,k.stage=80,'整理 EverOS 本人风格记忆'
        memory=await k.memory.compile(row,config,key,{'new_style_observations':[style_evidence(item) for item in observations]},worker=worker)
        if not isinstance(memory.get('style_profile_traits'),list):raise HTTPException(502,'EverOS 未返回分层风格画像，未修改当前 soul')
        traits=[StyleTraits.model_validate(item).model_dump() for item in memory['style_profile_traits']]
        k.percent,k.stage=90,'更新独立风格记忆'
        # 只接纳封闭标签，最终表达也由标签确定；原始聊天不进入第二次自由生成。
        document=contextual_document(traits,active or previous)
        if not isinstance(document,dict) or set(document)!=set(FIELDS) or any(not isinstance(v,str) for v in document.values()) or sum(map(len,document.values()))>12000 or not document['voice'].strip():raise HTTPException(502,'学习结果格式无效，未修改已生效风格')
        await run_blocking(self._publish,row,parent,run,len(samples),document,traits)

    def _publish(self,row,parent,run,sample_count,document,traits):
        owner=row['user_id']
        with account_database_access(owner), self.database.write(AccountScope(owner)) as db:
            state=repository.owned_build(db,owner,row['id'],lock=True)
            if not state or state['status']!='running':
                return
            latest=self.active_build(db,owner)
            account=AccountRepository.session_account(db,owner)
            if latest!=parent or not account or account['account_status']!='active':
                raise HTTPException(409,'生效版本或账户状态已变化，未覆盖新版本')
            inherited=repository.owned_build(db,owner,latest)
            stamp=now()
            notes=[{'filename':'本人对话用户气泡','coverage':f'本次 {sample_count} 条；未使用助手、其他用户、任务或访客气泡'}]
            if inherited:
                notes=[*json.loads(inherited['notes']),*notes]
            changes={'status':'approved','phase':'draft','progress':100,'stage':'学习完成，已自动更新风格',
                     'document':dump(document),'notes':dump(notes),'reason':'本人已授权对话风格学习自动通过',
                     'reviewed_at':stamp,'updated_at':stamp,'observations':dump(traits)}
            if inherited:
                changes.update(asset_ids=inherited['asset_ids'],asset_captions=inherited['asset_captions'])
            repository.advance_running_build(db,owner,row['id'],changes)
            try:
                repository.finish_learning(db,owner,row['id'],parent,dump(document),json.loads(run['sources']))
            except repository.RevisionChanged as error:
                raise HTTPException(409,str(error)) from None
            event(db,owner,'system','soul 持续学习自动通过',row['id'])
