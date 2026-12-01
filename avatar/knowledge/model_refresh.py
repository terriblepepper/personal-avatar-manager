"""Queue and publish reindexes of approved Soul input and memory only."""
from collections import Counter
import uuid
import json
from pathlib import Path

from fastapi import HTTPException

from avatar.core.execution import run_blocking
from avatar.core.db import dump, event, now
from avatar.models.artifact_cache import fingerprint
from avatar.models.model_settings import ModelSettingsService
from avatar.models.embedding import EmbeddingSettings, index_identity, require_embedding
from avatar.files.word_pdfs import read_word_pdf
from avatar.knowledge.everos_storage import project_for_build
from avatar.knowledge.media import document_visuals, pdf_summary_parts

ORIGIN = 'model_refresh'


def active(db, user_id):
    return db.execute("""SELECT b.* FROM active_souls a
        JOIN soul_builds b ON b.id=a.build_id AND b.user_id=a.user_id
        JOIN users u ON u.id=a.user_id
        WHERE a.user_id=? AND b.status='approved' AND u.account_status='active'""", (user_id,)).fetchone()


def target(embedding):
    return fingerprint(index_identity(embedding))


def visual_identity(config):
    if not config.get('vision_enabled'):
        return ''
    return fingerprint({name:config.get(name) for name in ('provider','api_format','base_url','model')})


def snapshot(source, refresh):
    return {**dict(source), 'origin':ORIGIN, 'parent_build':source['id'], 'status':'queued',
            'stage':'等待重构原有 Soul 索引', 'phase':'draft', 'progress':0,
            'memory_context':'{}', 'memory_fingerprint':'',
            'memory_tree':dump({'source_project':project_for_build(dict(source)), 'refresh':refresh}),
            'error':'', 'reviewer':None, 'reviewed_at':None, 'reason':'', 'updated_at':now()}


def schedule(db, user_id, *, embedding=False, visual=False, manual=False):
    source = active(db,user_id)
    if not source:
        if manual:raise HTTPException(409,'请先启用已获批的 Soul')
        return None
    config = EmbeddingSettings.current(db,user_id)
    if manual:require_embedding(config)
    if not config.get('encrypted_key'):return None
    current_visual=visual_identity(ModelSettingsService.current(db,user_id))
    visual=bool(visual and current_visual)
    if not (visual or embedding or manual):
        return None
    if visual and not (embedding or manual):
        notes={item.get('id') for item in json.loads(source['notes']) if item.get('visual') is False}
        candidates=db.execute("""SELECT id,filename,mime FROM knowledge_assets WHERE user_id=? AND id IN
            (SELECT value FROM json_each(?))""",(user_id,source['asset_ids']))
        if not any(asset['mime'].startswith('image/') or
                   (asset['id'] not in notes and Path(asset['filename']).suffix.lower() in ('.doc','.docx','.pdf'))
                   for asset in candidates):
            return None
    refresh = {'target':target(config),'embedding':embedding,'visual':visual,'manual':manual}
    if visual:refresh['visual_target']=current_visual
    recent = db.execute("""SELECT id,status,memory_tree,parent_build FROM soul_builds WHERE user_id=? AND origin=?
        AND status IN ('queued','running') ORDER BY status='queued' DESC,created_at DESC LIMIT 1""",(user_id,ORIGIN)).fetchone()
    if recent:
        previous = json.loads(recent['memory_tree'])['refresh']
        for flag in ('embedding','visual','manual'):
            refresh[flag] |= previous[flag]
        refresh['visual'] = bool(refresh['visual'] and current_visual)
        if refresh['visual']:refresh['visual_target']=current_visual
        if recent['status']=='running' and refresh==previous and recent['parent_build']==source['id']:
            return recent['id']
    values = snapshot(source,refresh)
    if recent and recent['status']=='queued':
        identifier = recent['id']
        changes={key:value for key,value in values.items() if key not in ('id','user_id','created_at')}
        db.execute('UPDATE soul_builds SET '+','.join(name+'=?' for name in changes)+' WHERE id=?',
                   (*changes.values(),identifier))
    else:
        identifier = str(uuid.uuid4())
        values.update(id=identifier,created_at=now())
        db.execute('INSERT INTO soul_builds ('+','.join(values)+') VALUES ('+','.join('?' for _ in values)+')',tuple(values.values()))
    return identifier


def rebase(db, row):
    """A learning task ahead of this refresh may have published another approved version."""
    refresh = json.loads(row['memory_tree'])['refresh']
    source = active(db,row['user_id'])
    if not source:raise HTTPException(409,'当前 Soul 已停用，未执行重构')
    if source['id']==row['parent_build']:return row
    values=snapshot(source,refresh)
    changes={key:value for key,value in values.items() if key not in ('id','user_id','created_at','status')}
    db.execute('UPDATE soul_builds SET '+','.join(name+'=?' for name in changes)+' WHERE id=?',
               (*changes.values(),row['id']))
    return {**dict(row),**changes}


def _word_has_visuals(path, extension):
    try:
        pdf,vector=read_word_pdf(path, extension)
    except ValueError as error:
        raise HTTPException(422,str(error)) from None
    return bool(document_visuals(pdf,vector=vector))


async def visual_assets(service,row,model):
    notes={item['id']:item for item in row['notes'] if item.get('id')}
    for identifier in row['asset_ids']:
        try:
            asset = await run_blocking(service.asset, row['user_id'], identifier)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            continue
        if asset['mime'].startswith('image/'):
            yield identifier
            continue
        suffix=Path(asset['filename']).suffix.lower()
        if suffix not in ('.doc','.docx','.pdf'):
            continue
        known=notes.get(identifier,{}).get('visual')
        if known is None:
            cache=service.chat.rag.cache
            probe_key=[suffix,asset['sha256']]
            known=await run_blocking(cache.get,row['user_id'],'soul_visual_probe','v1',probe_key)
            if known is None:
                path,_=await run_blocking(service.file,row['user_id'],identifier)
                execute=service.chat.rag.work.execute
                if suffix=='.pdf':
                    parts,_=await execute(row['user_id'],'parse',pdf_summary_parts,path,model)
                    known=any(bool(part.get('images')) for part in parts)
                else:
                    known=await execute(row['user_id'],'parse',_word_has_visuals,path,suffix)
                await run_blocking(cache.put,row['user_id'],'soul_visual_probe','v1',probe_key,known)
        if known:
            yield identifier


async def rebuild(worker,row,model,key,embedding):
    refresh=row['memory_tree']['refresh']
    if target(embedding)!=refresh['target']:
        raise HTTPException(409,'模型索引配置已变化，已保留当前 Soul')
    evidence={}
    visual=refresh['visual'] and bool(visual_identity(model))
    if visual:
        if refresh.get('visual_target',visual_identity(model))!=visual_identity(model):
            raise HTTPException(409,'视觉模型已变化，已保留当前 Soul')
        notes={item.get('id'):item for item in row['notes'] if item.get('id')}
        updates=[]
        replaced=Counter()
        # Old builds stored flat observations in note order until global compaction.
        legacy={}
        if all(item.get('id') and item.get('parts') for item in row['notes']) and sum(item['parts'] for item in row['notes'])==len(row['observations']):
            start=0
            for item in row['notes']:
                stop=start+item['parts']
                legacy[item['id']]=row['observations'][start:stop]
                start=stop
        async for identifier in visual_assets(worker.workspace,row,model):
            note,observations=await worker.analyse_asset(row,identifier,model,key,embedding,visual_only=True)
            previous=notes.get(identifier,{})
            if previous.get('visual_digest')!=note.get('visual_digest') or not previous.get('visual_digest'):
                updates.append({'asset_id':identifier,'observations':observations})
                old=previous.get('observation_hashes')
                if old is None and observations:
                    old=[fingerprint(item) for item in legacy.get(identifier,[])[-len(observations):]]
                replaced.update(old or [])
            notes[identifier]=note
        if updates:
            evidence['visual_observations']=updates
            retained=[]
            for item in row['observations']:
                key_hash=fingerprint(item)
                if replaced[key_hash]:
                    replaced[key_hash]-=1
                else:
                    retained.append(item)
            row['observations']=retained
            row['observations'].extend(item for entry in updates for item in entry['observations'])
            row['notes']=[item for item in row['notes'] if not item.get('id')]+list(notes.values())
            if not await run_blocking(worker.update_build,row,
                    "UPDATE soul_builds SET notes=?,observations=? WHERE id=? AND status='running'",
                    (dump(row['notes']),dump(row['observations']),row['id'])):
                return
    if not (evidence or refresh['embedding'] or refresh['manual']):
        await run_blocking(worker.update_build,row,"UPDATE soul_builds SET status='canceled',progress=100,stage='原输入的视觉证据未变化，跳过重构',updated_at=? WHERE id=? AND status='running'",(now(),row['id']))
        return
    worker.percent,worker.stage=50,'重构已获批的 Soul 索引'
    async with worker.chat.rag.work.slot(row['user_id']):
        await worker.memory.compile(row,model,key,evidence,worker=worker)
    await run_blocking(_publish,worker.database,row,refresh)


def _publish(database,row,refresh):
    with database.connect(write=True,account_scope=row['user_id']) as db:
        current=active(db,row['user_id'])
        if not current or current['id']!=row['parent_build']:
            raise HTTPException(409,'当前 Soul 已变化，未替换已生效版本')
        if target(EmbeddingSettings.current(db,row['user_id']))!=refresh['target']:
            raise HTTPException(409,'重构期间模型索引配置已变化，已保留当前 Soul')
        if refresh.get('visual_target') and visual_identity(ModelSettingsService.current(db,row['user_id']))!=refresh['visual_target']:
            raise HTTPException(409,'重构期间视觉模型已变化，已保留当前 Soul')
        stamp=now()
        if not db.execute("""UPDATE soul_builds SET status='approved',progress=100,stage='索引重构完成，已自动通过',
            reason='沿用已获批的原输入与风格',reviewed_at=?,updated_at=? WHERE id=? AND status='running'""",
            (stamp,stamp,row['id'])).rowcount:return
        db.execute('UPDATE active_souls SET build_id=? WHERE user_id=? AND build_id=?',(row['id'],row['user_id'],row['parent_build']))
        event(db,row['user_id'],'system','Soul 索引重构自动通过',row['id'])
