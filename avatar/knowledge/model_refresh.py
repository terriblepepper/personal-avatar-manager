"""Queue and publish reindexes of approved Soul input and memory only."""
from collections import Counter
import uuid
import json
from pathlib import Path

from fastapi import HTTPException

from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope
from avatar.core.database_access import account_database_access
from avatar.core.execution import run_blocking
from avatar.core.db import dump, event, now
from avatar.models.artifact_cache import fingerprint
from avatar.models.model_settings import ModelSettingsService
from avatar.models.embedding import EmbeddingSettings, index_identity, require_embedding
from avatar.files.word_pdfs import read_word_pdf
from avatar.knowledge.memory_files import project_for_build
from avatar.knowledge.media import document_visuals, pdf_summary_parts
from avatar.knowledge.repository import (
    RevisionChanged, current_build, finish_refresh, recent_refresh, revise_build, visual_assets as visual_asset_rows,
)

ORIGIN = 'model_refresh'


def active(db, user_id):
    build = current_build(db,user_id)
    account = AccountRepository.session_account(db,user_id)
    if build and build['status']=='approved' and account and account['account_status']=='active':
        return build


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
        candidates=visual_asset_rows(db,user_id,json.loads(source['asset_ids']))
        if not any(asset['mime'].startswith('image/') or
                   (asset['id'] not in notes and Path(asset['filename']).suffix.lower() in ('.doc','.docx','.pdf'))
                   for asset in candidates):
            return None
    refresh = {'target':target(config),'embedding':embedding,'visual':visual,'manual':manual}
    if visual:refresh['visual_target']=current_visual
    recent = recent_refresh(db,user_id)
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
        revise_build(db,user_id,identifier,changes,create=False)
    else:
        identifier = str(uuid.uuid4())
        values.update(id=identifier,created_at=now())
        revise_build(db,user_id,values['id'],values,create=True)
    return identifier


def rebase(db, row):
    """A learning task ahead of this refresh may have published another approved version."""
    refresh = json.loads(row['memory_tree'])['refresh']
    source = active(db,row['user_id'])
    if not source:raise HTTPException(409,'当前 Soul 已停用，未执行重构')
    if source['id']==row['parent_build']:return row
    values=snapshot(source,refresh)
    changes={key:value for key,value in values.items() if key not in ('id','user_id','created_at','status')}
    revise_build(db,row['user_id'],row['id'],changes,create=False)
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
            with account_database_access(row['user_id']):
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
                with account_database_access(row['user_id']):
                    path,_=await run_blocking(service.file,row['user_id'],identifier)
                perform=service.chat.rag.work.perform
                if suffix=='.pdf':
                    parts,_=await perform(row['user_id'],'parse',pdf_summary_parts,path,model)
                    known=any(bool(part.get('images')) for part in parts)
                else:
                    known=await perform(row['user_id'],'parse',_word_has_visuals,path,suffix)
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
            if not await run_blocking(worker.update_build,row,{
                'notes':dump(row['notes']),'observations':dump(row['observations']),
            }):
                return
    if not (evidence or refresh['embedding'] or refresh['manual']):
        await run_blocking(worker.update_build,row,{
            'status':'canceled','progress':100,'stage':'原输入的视觉证据未变化，跳过重构','updated_at':now(),
        })
        return
    worker.percent,worker.stage=50,'重构已获批的 Soul 索引'
    async with worker.chat.rag.work.slot(row['user_id']):
        await worker.memory.compile(row,model,key,evidence,worker=worker)
    await run_blocking(_publish,worker.database,row,refresh)


def _publish(database,row,refresh):
    with account_database_access(row['user_id']), database.write(AccountScope(row['user_id'])) as db:
        current=active(db,row['user_id'])
        if not current or current['id']!=row['parent_build']:
            raise HTTPException(409,'当前 Soul 已变化，未替换已生效版本')
        if target(EmbeddingSettings.current(db,row['user_id']))!=refresh['target']:
            raise HTTPException(409,'重构期间模型索引配置已变化，已保留当前 Soul')
        if refresh.get('visual_target') and visual_identity(ModelSettingsService.current(db,row['user_id']))!=refresh['visual_target']:
            raise HTTPException(409,'重构期间视觉模型已变化，已保留当前 Soul')
        try:
            if not finish_refresh(db,row['user_id'],row['id'],row['parent_build']):
                return
        except RevisionChanged as error:
            raise HTTPException(409,str(error)) from None
        event(db,row['user_id'],'system','Soul 索引重构自动通过',row['id'])
