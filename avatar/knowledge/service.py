"""Private knowledge workspace and its account overview."""

from avatar.knowledge.assets import KnowledgeAssetStore
from avatar.knowledge.builds import SoulBuildService
from avatar.knowledge.everos_memory import EverOSMemory
from avatar.knowledge.learning import StyleLearning
from avatar.knowledge.media import MAX_ASSET
from avatar.knowledge.question_bank import QuestionBank
from avatar.knowledge.library import folders


class KnowledgeService(SoulBuildService):
    def __init__(self, database, chat):
        assets=KnowledgeAssetStore(database,chat)
        super().__init__(assets,QuestionBank(database),StyleLearning(assets),EverOSMemory(assets))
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

    @staticmethod
    def project_build(row):
        import json

        item = dict(row)
        for key, fallback in (('asset_ids','[]'),('document','{}'),('interview','[]'),('question_plan','[]'),('bank_answers','{}')):
            item[key] = json.loads(item.get(key) or fallback)
        if item['question_plan'] and not item['bank_answers']:
            item['bank_answers'] = {
                turn['id']:{'choice':turn.get('choice','E'),'other':turn.get('other',turn['answer']) if turn.get('choice','E')=='E' else ''}
                for turn in item['interview'] if turn['kind']=='interview' and turn.get('id') and turn.get('answer') is not None
            }
        return item

    def build_detail(self,user_id,identifier):
        from fastapi import HTTPException

        with self.database.connect() as db:
            row = db.execute("""SELECT id,status,origin,prompt,updated_at,created_at,stage,progress,error,reason,phase,
                asset_ids,interview_rounds,document,interview,question_plan,bank_answers FROM soul_builds
                WHERE user_id=? AND id=?""",(user_id,identifier)).fetchone()
        if not row:
            raise HTTPException(404,'构建记录不存在')
        return self.project_build(row)

    def view(self,user_id):
        with self.database.connect() as db:
            assets=[dict(r) for r in db.execute('SELECT * FROM knowledge_assets WHERE user_id=? ORDER BY created_at DESC',(user_id,))]
            active=db.execute('SELECT build_id FROM active_souls WHERE user_id=?',(user_id,)).fetchone()
            active_id=active[0] if active else None
            builds=[self.project_build(r) for r in db.execute("""
                SELECT id,status,origin,prompt,updated_at,created_at,stage,progress,error,reason,phase,asset_ids,interview_rounds,
                    CASE WHEN id=? OR status IN ('ready','pending') THEN document END AS document,
                    CASE WHEN status='waiting_user' THEN interview END AS interview,
                    CASE WHEN status='waiting_user' THEN question_plan END AS question_plan,
                    CASE WHEN status='waiting_user' THEN bank_answers END AS bank_answers
                FROM soul_builds WHERE user_id=? AND (origin!='learning' OR id=?)
                ORDER BY id IS NOT DISTINCT FROM ? DESC,created_at DESC,id LIMIT 100""",(active_id,user_id,active_id,active_id))]
            builds.sort(key=lambda row:row['created_at'],reverse=True)
            learned=db.execute('SELECT updated_at FROM style_learning_memory WHERE user_id=?',(user_id,)).fetchone()
            learning=db.execute("SELECT id,status,stage,error,updated_at FROM soul_builds WHERE user_id=? AND origin='learning' ORDER BY created_at DESC LIMIT 1",(user_id,)).fetchone()
            categories=[{'id':r['id'],'name':r['name'],'count':r['available']} for r in self.bank.categories(db) if r['active']]
            previous=db.execute("SELECT prompt FROM soul_builds WHERE user_id=? AND origin NOT IN ('learning','model_refresh') ORDER BY created_at DESC LIMIT 1",(user_id,)).fetchone()
            tree=folders(self,user_id,db)
            model=self.chat.service.models.get(user_id,db)['model_config']
        return {'quota':{'used_bytes':sum(r['size'] for r in assets if not r['source_attachment_id']),'limit_bytes':MAX_ASSET},
                'folders':tree,'learning':{**(dict(learning) if learning else {}),'learned_at':learned[0] if learned else None},
                'soul_id':user_id,'assets':assets,'builds':builds,'active_build_id':active_id,'question_categories':categories,
                'last_prompt':previous[0] if previous else '', 'model':model}
