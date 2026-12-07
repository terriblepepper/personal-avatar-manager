"""User and reviewer operations on Soul build revisions."""
import hashlib
import json
import uuid

from contextlib import nullcontext
from fastapi import HTTPException
from avatar.accounts.auth import require_admin
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope
from avatar.knowledge.active_soul_repository import approved_soul_id
from avatar.profiles.repository import ProfileRepository
from avatar.core.db import dump, event, now
from avatar.knowledge import everos_gc, model_refresh
from avatar.knowledge.media import require_asset_format, supports_asset
from avatar.knowledge.repository import KnowledgeRepository, finish_review, revise_build
from avatar.knowledge import repository
from avatar.knowledge.soul_document import FIELDS, decode_build, matches_revision, utc_stamp
from avatar.models.model_config import require_complete
from avatar.models.embedding import EmbeddingSettings, require_embedding
from avatar.files.library.folders import with_folder_captions


CHOICES={'A':'完全符合','B':'比较符合','C':'比较不符合','D':'完全不符合','E':'其他'}


class SoulBuildService:
    def __init__(self,assets,bank,learning,memory):
        self.assets=assets
        self.database,self.chat=assets.database,assets.chat
        self.bank,self.learning,self.memory=bank,learning,memory

    decode=staticmethod(decode_build)

    @staticmethod
    def admit(db, user_id):
        profile = ProfileRepository.avatar(db,user_id)
        account = AccountRepository.actor(db,user_id)
        if not profile or not account or account['account_status']!='active':
            raise HTTPException(409,'请先完成个人资料审核并创建分身')
        if repository.has_open_build(db,user_id):
            raise HTTPException(409,'已有进行中的构建，请继续问答、提交审核或先取消')
        if repository.build_limit_reached(db,user_id):
            raise HTTPException(409,'构建记录已达 100 项，请先删除不需要的历史记录')
        return profile

    @staticmethod
    def captions(db, user_id, identifiers):
        rows = repository.owned_assets(db,user_id,identifiers)
        if len(rows) != len(identifiers):
            raise HTTPException(404,'知识库素材不存在')
        for row in rows:
            require_asset_format(row['filename'])
        return {row['id']:row['caption'] for row in with_folder_captions(db,rows,user_id,repository=KnowledgeRepository)}

    def create(self,user,prompt,asset_ids,interview_rounds=3,conversation_ids=(),rebuild=False):
        if interview_rounds not in (0,3,5):raise HTTPException(422,'每类题量只能选择 3 或 5 道')
        with self.database.write(AccountScope(user['id'])) as db:
            if asset_ids is not None:
                identifiers = list(dict.fromkeys(asset_ids))
            else:
                rows = repository.owned_asset_names(db,user['id'])
                identifiers = [row['id'] for row in rows if supports_asset(row['filename'])]
            if not prompt.strip() and not identifiers and not interview_rounds and not conversation_ids:
                raise HTTPException(422,'请填写塑造提示、选择知识库素材或本人聊天')
            profile = self.admit(db, user['id'])
            captions = self.captions(db, user['id'], identifiers)
            require_complete(self.chat.service.models.current(db,user['id']))
            require_embedding(EmbeddingSettings.current(db,user['id']))
            plan=self.bank.draw(db,interview_rounds) if interview_rounds else []
            cursors = dict.fromkeys(conversation_ids,0)
            for cid in cursors:
                self.learning.conversation(db,user['id'],cid)
            samples = [{'conversation_id':row['conversation_id'],'message_id':row['id'],'text':row['content']}
                       for row in self.learning.samples(db,user['id'],cursors,201)]
            if len(samples)>200 or sum(len(item['text']) for item in samples)>40000:raise HTTPException(422,'所选聊天最多 200 条本人气泡、40000 字，请减少所选会话')
            base=repository.current_build(db,user['id'])
            identifier=str(uuid.uuid4());stamp=now()
            document = base['document'] if base and not rebuild else '{}'
            KnowledgeRepository.insert_build(db, (
                identifier,user['id'],prompt.strip(),dump(identifiers),profile['profile'],utc_stamp(profile['last_modified_at']),
                stamp,stamp,interview_rounds,dump(captions),dump(plan),interview_rounds,base['id'] if base else '',
                document,dump(samples),bool(rebuild),
            ))
            event(db,user['id'],user['username'],'开始构建 soul',identifier,actor_id=user['id'])
        return {'id':identifier,'status':'queued'}

    def rebuild_index(self,user):
        with self.database.write(AccountScope(user['id'])) as db:
            identifier=model_refresh.schedule(db,user['id'],manual=True)
            event(db,user['id'],user['username'],'重构已获批的 Soul 索引',identifier,actor_id=user['id'])
            status=repository.owned_build(db,user['id'],identifier)['status']
        return {'id':identifier,'status':status}

    def retry(self,user,identifier):
        """Resume the failed snapshot without redrawing questions or discarding answers."""
        with self.database.write(AccountScope(user['id'])) as db:
            row=repository.owned_build(db,user['id'],identifier,lock=True)
            if not row:raise HTTPException(404,'构建记录不存在')
            if row['status']!='failed' or row['origin']=='learning':raise HTTPException(409,'只能重试失败的 soul 构建')
            if row['origin']==model_refresh.ORIGIN:
                flags=json.loads(row['memory_tree'])['refresh']
                queued=model_refresh.schedule(db,user['id'],embedding=flags['embedding'],visual=flags['visual'],manual=flags['manual'])
                if not queued:raise HTTPException(409,'当前 Soul 没有符合条件的素材或嵌入模型')
                return {'id':queued,'status':'queued'}
            if repository.has_open_build(db,user['id']):
                raise HTTPException(409,'已有进行中的构建，请先处理该构建')
            profile=ProfileRepository.avatar(db,user['id'])
            if not profile or profile['account_status']!='active':raise HTTPException(409,'请先完成个人资料审核并创建分身')
            if json.loads(profile['profile'])!=json.loads(row['profile_snapshot']):raise HTTPException(409,'个人资料已改变，请重新创建 soul；原问答记录仍保留')
            for asset in json.loads(row['asset_ids']):require_asset_format(self.assets.asset(user['id'],asset,db)['filename'])
            if row['origin']!='import':
                require_complete(self.chat.service.models.current(db,user['id']))
            require_embedding(EmbeddingSettings.current(db,user['id']))
            stage = '等待重试导入与重建索引' if row['origin']=='import' else '等待重试，保留已完成问答'
            repository.retry_build(db,user['id'],identifier,stage)
            event(db,user['id'],user['username'],'开始构建 soul',identifier,actor_id=user['id'])
        return {'id':identifier,'status':'queued'}

    def cancel(self,user,identifier):
        with self.database.write(AccountScope(user['id'])) as db:
            if not repository.cancel_build(db,user['id'],identifier):
                raise HTTPException(409,'只能取消进行中或待审核的版本')
            event(db,user['id'],user['username'],'取消 soul 构建',actor_id=user['id'])
        return {'status':'canceled'}

    def questionnaire(self,user,identifier,answers,revision,submit=False):
        with self.database.write(AccountScope(user['id'])) as db:
            record=repository.owned_build(db,user['id'],identifier,lock=True)
            if not record:raise HTTPException(404,'构建记录不存在')
            row=self.decode(record)
            if row['status']!='waiting_user' or row['phase'] not in ('questionnaire','interview') or not row['question_plan'] or not matches_revision(row['updated_at'],revision):
                raise HTTPException(409,'题库作答状态已更新，请重新打开小窗')
            known={item['id'] for item in row['question_plan']};result={}
            for item in answers:
                if item.id not in known or item.id in result:raise HTTPException(422,'答案包含重复或不属于本次构建的题目')
                if item.choice!='E' and item.other:raise HTTPException(422,'只有 E 选项可以填写自定义答案')
                if submit and item.choice=='E' and not item.other.strip():raise HTTPException(422,'选择 E 时请填写答案')
                result[item.id]={'choice':item.choice,'other':item.other}
            if sum(len(value['other']) for value in result.values())>120000:raise HTTPException(422,'本次自填答案合计最多 120000 字')
            if submit and set(result)!=known:raise HTTPException(422,'请完成全部题目后再提交')
            stamp=now()
            if submit:
                interview=[{**item,'kind':'interview','choice':result[item['id']]['choice'],'other':result[item['id']]['other'],
                    'answer':result[item['id']]['other'] if result[item['id']]['choice']=='E' else CHOICES[result[item['id']]['choice']]}
                    for item in row['question_plan']]
                repository.questionnaire_answers(db,user['id'],identifier,dump(result),stamp,interview=dump(interview))
                event(db,user['id'],user['username'],'提交 soul 题库答案',identifier,actor_id=user['id'])
            else:
                repository.questionnaire_answers(db,user['id'],identifier,dump(result),stamp)
        return {'id':identifier,'status':'queued' if submit else 'waiting_user','revision':stamp}

    def answer(self,user,identifier,answer,revision):
        with self.database.write(AccountScope(user['id'])) as db:
            row=repository.owned_build(db,user['id'],identifier,lock=True)
            if not row:raise HTTPException(404,'构建记录不存在')
            if row['origin']=='import' or row['status'] not in ('waiting_user','ready','pending') or not matches_revision(row['updated_at'],revision):
                raise HTTPException(409,'问题或构建状态已更新，请刷新后再提交')
            row=self.decode(row);interview=row['interview']
            if len(interview)>=max(16,len(row['question_plan'])+row['followup_rounds']+12) or sum(len(item.get('answer') or '') for item in interview)+len(answer)>120000:
                raise HTTPException(422,'本次问答已达上限，请整理提示词后重新构建')
            if row['status']=='waiting_user':
                if row['question_plan'] and row['phase']!='followup':raise HTTPException(409,'请在题库作答小窗统一提交答案')
                if not interview or interview[-1].get('answer') is not None:raise HTTPException(409,'当前没有待回答的问题')
                interview[-1]['answer']=answer
                phase='followup' if row['phase']=='followup' else 'interview'
            else:
                interview.append({'kind':'clarification','question':'','answer':answer})
                phase='analysis' if row['phase']=='analysis' and row['asset_ids'] else 'draft'
            repository.interview_answer(db,user['id'],identifier,dump(interview),phase)
            event(db,user['id'],user['username'],'补充 soul 风格问答',identifier,actor_id=user['id'])
        return {'id':identifier,'status':'queued'}

    def submit(self,user,identifier):
        with self.database.write(AccountScope(user['id'])) as db:
            row=repository.owned_build(db,user['id'],identifier,lock=True)
            if not row:raise HTTPException(404,'构建记录不存在')
            if row['status']!='ready':raise HTTPException(409,'请先完成问答并生成待确认草案')
            profile=ProfileRepository.avatar(db,user['id'])
            if not profile or json.loads(profile['profile'])!=json.loads(row['profile_snapshot']):raise HTTPException(409,'个人资料已经改变，请取消后重新构建')
            repository.submit_review(db,user['id'],identifier)
            event(db,user['id'],user['username'],'soul 构建完成，等待审核',identifier,actor_id=user['id'])
        return {'id':identifier,'status':'pending'}

    def refine(self,user,identifier,document,revision,asset_ids=None,prompt=None,memory_edits=(),tree_snapshot=None,*,db=None):
        document={**document,'uncertainties':''}
        if set(document)!=set(FIELDS) or not document['voice'].strip() or any(len(value)>4000 for value in document.values()) or sum(map(len,document.values()))>12000:
            raise HTTPException(422,'请保留完整 soul 字段，语气不能为空；单项最多 4000 字、总计最多 12000 字')
        with (nullcontext(db) if db is not None else self.database.write(AccountScope(user['id']))) as db:
            record=repository.owned_build(db,user['id'],identifier,lock=True)
            if not record:raise HTTPException(404,'构建记录不存在')
            if record['status'] not in ('ready','pending','approved','rejected') or not matches_revision(record['updated_at'],revision):
                raise HTTPException(409,'soul 状态已更新，请刷新后再修改')
            source=self.decode(record);old=source['asset_ids']
            if asset_ids is None:
                available = {item['id'] for item in repository.owned_assets(db,user['id'],old) if supports_asset(item['filename'])}
                assets = [asset for asset in old if asset in available]
                captions = {asset:source['asset_captions'][asset] for asset in assets if asset in source['asset_captions']}
            else:
                assets = list(dict.fromkeys(asset_ids))
                captions = self.captions(db,user['id'],assets)
            removed = set(old) - set(assets)
            changed_captions = any(captions.get(asset)!=source['asset_captions'].get(asset) for asset in assets if asset in old)
            additions = set(assets) - set(old)
            instructions=record['prompt'] if prompt is None else prompt.strip()
            active=approved_soul_id(db,user['id'])
            if record['status']=='approved' and (not active or active!=record['id']):raise HTTPException(409,'请从当前 soul 的“继续完善”入口进行微调')
            if memory_edits and (not tree_snapshot or tree_snapshot.get('active_build_id','')!=(active if active else '')):raise HTTPException(409,'生效记忆已更新，请重新打开后修订')
            regenerate=bool(additions or removed or changed_captions or instructions!=record['prompt'] or memory_edits)
            if regenerate:
                require_complete(self.chat.service.models.current(db,user['id']))
                require_embedding(EmbeddingSettings.current(db,user['id']))
            stamp=now();status='queued' if regenerate else 'ready'
            stage='等待分析新增素材与微调要求' if regenerate else '微调草案已保存，可确认后提交审核'
            updates={'asset_ids':dump(assets),'asset_captions':dump(captions),'prompt':instructions,'status':status,'phase':'analysis' if regenerate else 'draft',
                'origin':'refine','progress':0 if regenerate else 100,'stage':stage,'document':dump(document),
                'reviewer':None,'reviewed_at':None,'reason':'','error':'','updated_at':stamp,'rebuild':False}
            if changed_captions or removed:
                updates.update(notes='[]',observations='[]')
            if record['status'] in ('approved','rejected'):
                if repository.has_open_build(db,user['id']):raise HTTPException(409,'已有进行中的修订，请先处理该修订')
                if repository.build_limit_reached(db,user['id']):raise HTTPException(409,'修订记录已达上限，请先清理历史记录')
                profile=ProfileRepository.avatar(db,user['id'])
                if not profile:raise HTTPException(409,'请先完成个人资料审核')
                original=identifier;identifier=str(uuid.uuid4())
                values={**dict(record),**updates,'id':identifier,'parent_build':original,'profile_snapshot':profile['profile'],'profile_revision':utc_stamp(profile['last_modified_at']),'created_at':stamp}
                revise_build(db,user['id'],identifier,values,create=True)
            else:
                revise_build(db,user['id'],identifier,updates,create=False)
            memory={**source['memory_tree'],'project':self.memory.project(source)}
            if identifier!=record['id'] and record['status']=='approved':memory={'project':self.memory.project(source)}
            if regenerate:
                changes={item['id']:item for item in memory.get('edits',[])};changes.update({item['id']:item for item in memory_edits})
                memory={**memory,'project':'build-'+hashlib.sha256(identifier.encode()).hexdigest()[:32],'source_project':self.memory.project(source),'base_build':active if active else '', 'edits':list(changes.values())}
            repository.update_memory_tree(db,user['id'],identifier,dump(memory))
            event(db,user['id'],user['username'],'开始构建 soul' if regenerate else '微调 soul 草案',identifier,actor_id=user['id'])
        return {'id':identifier,'status':status,'soul_id':user['id']}

    def delete_build(self,user,identifier):
        with self.database.write(AccountScope(user['id'])) as db:
            row=repository.owned_build(db,user['id'],identifier,lock=True)
            if not row:raise HTTPException(404,'构建记录不存在')
            if row['status'] in ('queued','running','waiting_user','ready','pending') or approved_soul_id(db,user['id'])==identifier:
                raise HTTPException(409,'请先取消构建或停用当前 soul 后再删除')
            repository.delete_build(db,user['id'],identifier)
        everos_gc.after_delete(self.memory,user['id'],[row])
        return {'deleted':True}

    def delete_all_builds(self,user):
        with self.database.write(AccountScope(user['id'])) as db:
            rows=repository.delete_historical_builds(db,user['id'])
        everos_gc.after_delete(self.memory,user['id'],rows)
        return {'deleted':len(rows)}

    def disable(self,user):
        with self.database.write(AccountScope(user['id'])) as db:
            repository.deactivate(db,user['id'])
            self.learning.reset_settings(db,user['id'])
            event(db,user['id'],user['username'],'停用分身 soul',actor_id=user['id'])
        return {'active_build_id':None}

    def review(self,admin,identifier,decision,db,*,user_id=None):
        require_admin(admin)
        require_admin({'role':AccountRepository.role(db,admin['id'])})
        owner = KnowledgeRepository.review_owner(db, identifier) if user_id is None else user_id
        row = repository.owned_build(db, owner, identifier, lock=True) if owner is not None else None
        if not row or row['status']!='pending':
            raise HTTPException(409,'soul 审核状态已变更')
        if not decision.approve and not decision.reason.strip():
            raise HTTPException(422,'退回时请填写原因')
        profile=ProfileRepository.avatar(db,owner)
        if decision.approve and (not profile or json.loads(profile['profile'])!=json.loads(row['profile_snapshot'])):
            raise HTTPException(409,'构建后个人资料已经改变，请退回后重新构建')
        tree=json.loads(row['memory_tree'])
        active=approved_soul_id(db,owner)
        if decision.approve and tree.get('edits') and tree.get('base_build','')!=(active or ''):
            raise HTTPException(409,'生效记忆已改变，请退回后基于新记忆重新修订')
        if decision.approve and not active:
            self.learning.reset_settings(db,owner)
        finish_review(db,owner,identifier,approve=decision.approve,reviewer=admin['id'],
                      reason=decision.reason,document=row['document'])
        event(db,owner,admin['username'],'soul 审核通过' if decision.approve else 'soul 审核退回',
              decision.reason,actor_id=admin['id'])
