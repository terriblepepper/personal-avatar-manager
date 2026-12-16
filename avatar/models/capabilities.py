"""明确的服务端能力证据优先；未知能力允许用户纠正。"""
import asyncio
import json
import logging
from urllib.parse import urlsplit
from fastapi import HTTPException

from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import account_database_access
from avatar.core.db import dump,now
from avatar.core.execution import run_blocking
from avatar.models.artifact_cache import fingerprint, prune
from avatar.models.discovery import discover
from avatar.models.metadata import EMBEDDINGS
from avatar.models.model_config import complete, model_key
from avatar.models import platform_defaults, repository

log = logging.getLogger(__name__)


def target(config):
    return fingerprint({key:config.get(key,'').rstrip('/') if key=='base_url' else config.get(key,'') for key in ('provider','api_format','base_url')})


def remember(database,user_id,config,rows,*,on_change):
    signature=target(config)
    with database.write(AccountScope(user_id)) as db:
        stamp = now()
        repository.store_cache_entries(db, [
            (user_id, 'capabilities', signature, fingerprint(row['id']), '', dump(row).encode(), stamp)
            for row in rows
        ])
        repository.trim_capabilities(db, user_id)
        prune(db,user_id,database)
        refresh_saved(db,user_id,on_change)


def automatic(db,user_id,config,*,embedding=False):
    if not config:return config
    row = repository.capability(db, user_id, target(config), fingerprint(config.get('model', '')))
    return apply_capabilities(config, json.loads(row['value']) if row else {}, embedding=embedding)


def apply_capabilities(config, info, *, embedding=False):
    if not info and config.get('capability_status')=='confirmed' and config.get('capability_source') in ('api','official_model','official_catalog'):
        # Server-only snapshots survive bounded cache eviction; request schemas never accept these fields.
        info={'vision':config.get('multimodal_enabled') if embedding else config.get('vision_enabled'),'audio':config.get('audio_enabled',False),'input_modalities':config.get('input_modalities',[]),'source':config['capability_source'],'category':'embedding' if embedding else 'text'}
    if not info and config.get('provider')=='siliconflow' and urlsplit(config.get('base_url','')).hostname=='api.siliconflow.cn':
        spec=EMBEDDINGS.get(config.get('model','').removeprefix('Pro/'))
        if spec:info={'vision':spec[2],'audio':False,'input_modalities':['text','image'] if spec[2] else ['text'],'source':'official_model','category':'embedding','chat_compatible':False}
    modalities=info.get('input_modalities',[])
    vision=info.get('vision') is True or 'image' in modalities or embedding and not modalities and info.get('embedding_input')=='multimodal' and info.get('embedding_source') in ('api','official_model')
    usable=info.get('category') in (None,'unknown','embedding') if embedding else info.get('chat_compatible',True)
    vision=vision and usable
    audio=usable and (info.get('audio') is True or 'audio' in modalities) and config.get('api_format') in ('openai','gemini')
    known=bool(modalities) or isinstance(info.get('vision'),bool) or isinstance(info.get('audio'),bool) or embedding and info.get('embedding_source')=='official_model'
    source=info.get('embedding_source') if embedding and info.get('embedding_source')=='official_model' else info.get('source','unknown')
    if not known:
        vision=usable and bool(config.get('multimodal_enabled') if embedding else config.get('vision_enabled'))
        audio=usable and bool(config.get('audio_enabled')) and config.get('api_format') in ('openai','gemini')
        source='user' if vision or audio else 'unknown'
        modalities=['text']+(['image'] if vision else [])+(['audio'] if audio else [])
    result={**config,'capability_status':'confirmed' if known else 'unknown','capability_source':source,'input_modalities':modalities}
    if embedding:result['multimodal_enabled']=vision
    else:result.update(vision_enabled=vision,audio_enabled=audio)
    if embedding and not config.get('_embedding_image_format') and info.get('embedding_image_format') in ('image','content-parts'):
        result['_embedding_image_format']=info['embedding_image_format']
    return result


def refresh_saved(db,user_id,on_change):
    for kind in ('llm', 'embedding'):
        embedding = kind == 'embedding'
        row = repository.account_configuration(db, kind, user_id)
        if not row:
            continue
        previous = json.loads(row['config'])
        if not complete(previous):
            continue
        config=automatic(db,user_id,previous,embedding=embedding)
        if config != previous:
            repository.refresh_account_configuration(db, kind, user_id, dump(config))
        if not embedding or bool(config.get('multimodal_enabled')) != bool(previous.get('multimodal_enabled')):
            on_change(db,user_id,previous,config,embedding=embedding)


def remember_embedding_format(database,user_id,config,image_format):
    with database.write(AccountScope(user_id)) as db:
        row=repository.account_configuration(db,'embedding',user_id)
        if not row:return
        current=json.loads(row['config'])
        same=all(current.get(key)==config.get(key) for key in
                 ('provider','api_format','base_url','model','dimensions','encrypted_key'))
        if same and current.get('multimodal_enabled') and not current.get('_embedding_image_format'):
            repository.refresh_account_configuration(db,'embedding',user_id,
                dump({**current,'_embedding_image_format':image_format}))


async def detect(database,user_id,config,client,vault,*,on_change,embedding=False):
    if not complete(config):return
    try:
        result=await discover(client,config,model_key(vault, config))
        info=next((row for row in result['models'] if row['id']==config.get('model')),{})
        effective=apply_capabilities(config,info,embedding=embedding)
        if embedding and effective.get('multimodal_enabled') and not effective.get('_embedding_image_format'):
            from avatar.models.embedding import probe_image_format
            image_format=await probe_image_format(client,effective,model_key(vault,config))
            if info:info['embedding_image_format']=image_format
            else:await run_blocking(remember_embedding_format,database,user_id,config,image_format)
    except HTTPException as error:
        log.info('Capability discovery unavailable (HTTP %s)', error.status_code)
        return
    await run_blocking(remember,database,user_id,config,result['models'],on_change=on_change)


async def detect_default(database, kind, config, stamp, client, vault, *, on_change, dependent_owners):
    if not config.get('encrypted_key'):
        return
    try:
        result = await discover(client, config, model_key(vault, config))
    except HTTPException as error:
        log.info('Platform model capability discovery unavailable (HTTP %s)', error.status_code)
        return
    info = next((row for row in result['models'] if row['id'] == config['model']), {})
    refreshed = apply_capabilities(config, info, embedding=kind == 'embedding')
    if kind == 'embedding' and refreshed.get('multimodal_enabled') and not refreshed.get('_embedding_image_format'):
        from avatar.models.embedding import probe_image_format
        refreshed['_embedding_image_format']=await probe_image_format(
            client,refreshed,model_key(vault,config))
    if refreshed == config:
        return

    def publish():
        with database.write(ServiceScope('Publish discovered platform model capabilities'),
                            advisory_lock_key=f'model-default:{kind}') as db:
            previous, revision = platform_defaults.saved(db, kind)
            if revision == stamp and previous == config:
                platform_defaults.write(db, kind, previous, refreshed, stamp, on_change,
                                        dependent_owners=dependent_owners)

    await run_blocking(publish)


async def refresh_all(database, client, vault, *, on_change, dependent_owners):
    def list_configs():
        with database.read(ServiceScope('Discover capabilities for saved model configurations')) as db:
            return repository.configurations_for_probe(db)
    rows=await run_blocking(list_configs)
    semaphore=asyncio.Semaphore(2)
    async def one(row):
        async with semaphore:
            try:
                identifier, raw, stamp = row['owner'], row['config'], row['updated_at']
                config=json.loads(raw)
                if stamp is None:
                    with account_database_access(identifier):
                        await detect(database, identifier, config, client, vault, on_change=on_change,
                                     embedding=bool(config.get('dimensions')))
                else:
                    await detect_default(database, identifier, config, stamp, client, vault,
                                         on_change=on_change, dependent_owners=dependent_owners)
            except Exception:
                log.exception('Saved model capability refresh failed')
    await asyncio.gather(*(one(row) for row in rows))
