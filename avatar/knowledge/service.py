"""Private knowledge workspace and its account overview."""

import json
from urllib.parse import urlencode

from fastapi import HTTPException

from avatar.accounts.auth import require_admin
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.contracts.soul_sampling import SoulSamplingPort
from avatar.knowledge.assets import KnowledgeAssetStore
from avatar.knowledge.active_soul_repository import approved_soul_id
from avatar.knowledge import repository
from avatar.knowledge.soul_document import utc_stamp
from avatar.knowledge.builds import SoulBuildService
from avatar.knowledge.everos_memory import EverOSMemory
from avatar.knowledge.learning import StyleLearning
from avatar.knowledge.media import MAX_ASSET
from avatar.knowledge.question_bank import QuestionBank
from avatar.knowledge.library import folders
from avatar.knowledge.repository import KnowledgeRepository


class KnowledgeService(SoulBuildService):
    def __init__(self, database, chat, *, sampling: SoulSamplingPort | None = None):
        assets=KnowledgeAssetStore(database,chat)
        super().__init__(assets,QuestionBank(database),StyleLearning(assets,sampling),EverOSMemory(assets))
        # Existing routes and workers use these private-asset operations on the workspace.
        self.directory=assets.directory
        self.upload_lock=assets.upload_lock
        self.asset=assets.asset
        self.file=assets.file
        self.upload_budget=assets.upload_budget
        self.upload=assets.upload
        self.store=assets.store
        self.import_material=assets.import_material
        self.edit_caption=assets.edit_caption
        self.delete_asset=assets.delete_asset
        self.batch=assets.batch

    def list_assets(self, user):
        with self.database.read(AccountScope(user['id'])) as db:
            return KnowledgeRepository.assets(db, user['id'])

    def review_source(self, reviewer, identifier, asset_id, *, user_id=None):
        require_admin(reviewer)
        with self.database.read(ServiceScope('Download Soul review source')) as db:
            owner = KnowledgeRepository.review_owner(db, identifier) if user_id is None else user_id
            asset = KnowledgeRepository.review_source(db, owner, identifier, asset_id) if owner is not None else None
        if asset is None:
            raise HTTPException(404, '审核素材不存在')
        return self.assets.asset_file(asset)

    def review_detail(self, reviewer, identifier, *, user_id=None):
        require_admin(reviewer)
        with self.database.read(ServiceScope('Read Soul review detail'), repeatable_read=True) as db:
            owner = KnowledgeRepository.review_owner(db, identifier) if user_id is None else user_id
            row = KnowledgeRepository.review_build(db, owner, identifier) if owner is not None else None
            if row is None:
                raise HTTPException(404, '审核记录不存在')
            item = self.decode(row)
            ids = item['asset_ids']
            assets = {asset['id']: asset for asset in KnowledgeRepository.review_assets(db, owner, ids)}
        prefix = f'/api/admin/review-queue/soul/{identifier}/assets/'
        owner_query = urlencode({'user_id': owner})
        return {'kind': 'soul', **item, 'snapshot': json.loads(row['profile_snapshot']),
                'assets': [{**assets[asset_id], 'download_url': f'{prefix}{asset_id}?{owner_query}'}
                           for asset_id in ids if asset_id in assets]}

    @staticmethod
    def project_build(row):
        item = {key:utc_stamp(value) for key,value in dict(row).items()}
        for key, fallback in (('asset_ids','[]'),('document','{}'),('interview','[]'),('question_plan','[]'),('bank_answers','{}')):
            item[key] = json.loads(item.get(key) or fallback)
        if item['question_plan'] and not item['bank_answers']:
            item['bank_answers'] = {
                turn['id']:{'choice':turn.get('choice','E'),'other':turn.get('other',turn['answer']) if turn.get('choice','E')=='E' else ''}
                for turn in item['interview'] if turn['kind']=='interview' and turn.get('id') and turn.get('answer') is not None
            }
        return item

    def build_detail(self,user_id,identifier):
        with self.database.read(AccountScope(user_id)) as db:
            row=repository.build_detail(db,user_id,identifier)
        if not row:
            raise HTTPException(404,'构建记录不存在')
        return self.project_build(row)

    def view(self,user_id):
        with self.database.read(AccountScope(user_id),repeatable_read=True) as db:
            assets=KnowledgeRepository.assets(db,user_id)
            active_id=approved_soul_id(db,user_id)
            builds=[self.project_build(row) for row in repository.build_summaries(db,user_id,active_id)]
            builds.sort(key=lambda row:row['created_at'],reverse=True)
            learned=repository.learned_at(db,user_id)
            learning=repository.last_learning(db,user_id)
            categories=[{'id':r['id'],'name':r['name'],'count':r['available']} for r in self.bank.categories(db) if r['active']]
            previous=repository.last_prompt(db,user_id)
            tree=folders(self,user_id,db)
            model=self.chat.service.models.get(user_id,db)['model_config']
        return {'quota':{'used_bytes':sum(row['size'] for row in assets if not row['source_attachment_id']),'limit_bytes':MAX_ASSET},
                'folders':tree,'learning':{**(learning or {}),'learned_at':utc_stamp(learned)},
                'soul_id':user_id,'assets':assets,'builds':builds,'active_build_id':active_id,'question_categories':categories,
                'last_prompt':previous, 'model':model}
