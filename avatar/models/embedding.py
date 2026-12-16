"""账户独立嵌入配置；同目标显式复用聊天 Key，网络与聊天使用相同防护。"""
import asyncio
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary
import json
import math
import httpx
from avatar.models.model_network import pinned_request_url
from fastapi import HTTPException
from avatar.models.diagnostics import contextual, transport_failure, check_response
from pydantic import BaseModel,ConfigDict,Field,SecretStr,field_validator
from typing import Literal
from avatar.models.schemas import ModelConfigInput
from avatar.contracts.db import AccountScope
from avatar.core.db import dump,event,now
from avatar.core.execution import run_blocking
from avatar.models.capabilities import automatic
from avatar.models.model_config import complete, model_key, provider_base_url
from avatar.models import platform_defaults, repository
from avatar.core.revisions import next_modified_at
from avatar.core.tokens import estimate


MAX_EMBEDDING_IMAGE_URL = 700*1024
EMBEDDING_IMAGE_FORMATS = ('image','content-parts')
_PROBE_IMAGE = {'image':'data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwAooooA/9k='}
_IMAGE_LOCKS = WeakValueDictionary()


@asynccontextmanager
async def _image_request_gate(config, has_image):
    if not has_image:
        yield
        return
    key=(asyncio.get_running_loop(),config.get('api_format'),config.get('base_url','').rstrip('/'),config.get('model'))
    async with _IMAGE_LOCKS.setdefault(key,asyncio.Lock()):
        yield


def _embedding_image_url(item):
    return item.get('image') if isinstance(item,dict) and set(item)=={'image'} and isinstance(item.get('image'),str) else None


def _provider_inputs(texts,config):
    mode=config.get('_embedding_image_format')
    result=[]
    for item in texts:
        if not isinstance(item,dict):
            result.append(item);continue
        if mode=='image':result.append(item)
        elif mode=='content-parts':
            result.append({'content':[{'type':'image_url','image_url':{'url':item['image']}}]})
        else:raise HTTPException(422,'嵌入图片请求格式尚未探测，请重新保存嵌入模型配置')
    return result


class EmbeddingInput(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    provider:Literal['openai','qwen','glm','siliconflow','openrouter','custom']='siliconflow'
    base_url:str=Field(default='',max_length=500)
    model:str=Field(default='BAAI/bge-m3',min_length=1,max_length=160,pattern=r'^[a-zA-Z0-9_./:@-]+$')
    api_key:SecretStr|None=None
    dimensions:int=Field(default=1024,ge=64,le=4096,strict=True)
    context_tokens:int|None=Field(default=None,ge=512,le=1000000,strict=True)
    context_enabled:bool=Field(default=True,strict=True)
    multimodal_enabled:bool=Field(default=False,strict=True)
    use_chat_key:bool=Field(default=False,strict=True)
    updated_at:str|None=Field(default=None,max_length=80)

    @field_validator('base_url')
    @classmethod
    def endpoint(cls,value):return ModelConfigInput.valid_endpoint(value)

    @field_validator('api_key')
    @classmethod
    def key(cls,value):return ModelConfigInput.valid_key(value)


class EmbeddingSettings:
    def __init__(self,models):self.models=models;self.database=models.database;self.vault=models.vault

    @staticmethod
    def explicit(db, user_id):
        row = repository.account_configuration(db, 'embedding', user_id)
        return (json.loads(row['config']), row['updated_at']) if row else ({}, None)

    @staticmethod
    def current(db, user_id):
        config, _, default = platform_defaults.account_configs(db, 'embedding', user_id)
        if complete(config):
            return automatic(db, user_id, config, embedding=True)
        return default

    @staticmethod
    def configured(db,user_id):
        return repository.embedding_configured(db, user_id)

    def get(self, user_id, db=None):
        if db is None:
            with self.database.read(AccountScope(user_id)) as db:
                return self.get(user_id, db)
        config, stamp, default = platform_defaults.account_configs(db, 'embedding', user_id)
        return platform_defaults.user_view('embedding', automatic(db, user_id, config, embedding=True), stamp, default)

    def resolve(self,db,user,body):
        old, _ = self.explicit(db, user['id'])
        chat, _ = self.models.explicit(db, user['id']) if body.use_chat_key else ({}, None)
        config = resolve_config(self.vault, body, old, chat)
        return automatic(db,user['id'],config,embedding=True)

    def prepare(self, user, body, *, check_revision=False):
        with self.database.read(AccountScope(user['id'])) as db:
            if check_revision:
                _, stamp = self.explicit(db, user['id'])
                if body.updated_at != stamp:
                    raise HTTPException(409, '嵌入配置已变化，请刷新后保存')
            return self.resolve(db, user, body)

    def save(self,user,body,*,validated=None):
        owner = user['id']
        with self.database.write(AccountScope(owner), advisory_lock_key='model-default:embedding') as db:
            explicit, stamp = self.explicit(db, owner)
            if body.updated_at != stamp:
                raise HTTPException(409,'嵌入配置已变化，请刷新后保存')
            config=validated if validated is not None else self.resolve(db,user,body)
            if body.use_chat_key and not body.api_key:
                chat, _ = self.models.explicit(db, owner)
                check_chat_key(config, chat)
            previous = automatic(db, owner, explicit, embedding=True) if complete(explicit) else platform_defaults.current(db, 'embedding', owner=owner)
            updated = next_modified_at(stamp or '')
            repository.save_account_configuration(db, 'embedding', owner, dump(config), updated)
            self.changed(db, owner, previous, config)
            event(db, owner, user['username'], '保存嵌入模型配置', actor_id=owner)
        return self.get(owner)

    def use_default(self, user, expected=None):
        owner = user['id']
        with self.database.write(AccountScope(owner), advisory_lock_key='model-default:embedding') as db:
            explicit, stamp = self.explicit(db, owner)
            if expected is not None and stamp != expected:
                raise HTTPException(409, '嵌入配置已变化，请刷新后重试')
            if stamp:
                repository.delete_account_configuration(db, 'embedding', owner)
                if complete(explicit):
                    self.changed(db, owner, automatic(db, owner, explicit, embedding=True),
                                 platform_defaults.current(db, 'embedding', owner=owner))
                event(db, owner, user['username'], '恢复平台默认嵌入模型', actor_id=owner)
            return self.get(owner, db)

    def changed(self, db, owner, previous, config):
        self.models.on_change(db, owner, previous, config, embedding=True,
                              embedding_key_changed=previous.get('encrypted_key') != config.get('encrypted_key'))


def check_chat_key(config, chat):
    if any(config[key] != chat.get(key) for key in ('provider', 'api_format', 'base_url', 'encrypted_key')):
        raise HTTPException(409, '聊天 Key 已变化，请刷新后重试')


def resolve_config(vault, body, old, chat):
    config = {'provider': body.provider, 'api_format': 'openai',
              'base_url': provider_base_url(body.provider, body.base_url), 'model': body.model,
              'dimensions': body.dimensions, 'context_tokens': body.context_tokens or embedding_window({'model': body.model}),
              'context_enabled': body.context_enabled, 'multimodal_enabled': body.multimodal_enabled}
    if body.provider == 'siliconflow' and 'Qwen3' in body.model and body.context_enabled and config['context_tokens'] > 32768:
        raise HTTPException(422, '所选 Qwen3 嵌入模型上下文上限为 32768 Token（32K）')
    if not config['base_url']:
        raise HTTPException(422, '请填写嵌入 API 根地址')
    target = ('provider', 'api_format', 'base_url')
    same_target = all(config[key] == old.get(key) for key in target)
    if 'multimodal_enabled' not in body.model_fields_set and same_target and config['model'] == old.get('model'):
        config['multimodal_enabled'] = old.get('multimodal_enabled', False)
    key = body.api_key.get_secret_value() if body.api_key else ''
    if key:
        config['encrypted_key'] = vault.encrypt(key)
    elif body.use_chat_key:
        if not complete(chat) or any(config[key] != chat.get(key) for key in target):
            raise HTTPException(422, '只能明确复用同平台、同格式、同地址的已保存聊天 Key')
        config['encrypted_key'] = chat['encrypted_key']
    elif same_target:
        config['encrypted_key'] = old.get('encrypted_key', '')
    if not config.get('encrypted_key'):
        raise HTTPException(422, '请填写嵌入 Key 或选择复用同地址的聊天 Key')
    return config


def index_identity(config):
    return {key:config.get(key) for key in
            ('provider','base_url','model','dimensions','context_tokens','context_enabled','multimodal_enabled')}


def embedding_window(config):
    if config.get('context_enabled',True) and config.get('context_tokens'):return config['context_tokens']
    name=config.get('model','')
    return 32768 if 'Qwen3' in name else 512 if 'large-zh' in name or 'large-en' in name or 'bce-embedding' in name else 8192


def require_embedding(config):
    if not config or not config.get('encrypted_key'):raise HTTPException(422,'请先在模型配置中保存必需的嵌入模型，才能构建、学习或检索文件')


async def probe_image_format(client,config,key):
    last=None
    for mode in EMBEDDING_IMAGE_FORMATS:
        try:
            async with _image_request_gate(config,True):
                await _embed_once(client,{**config,'_embedding_image_format':mode,'multimodal_enabled':True},
                                  key,[_PROBE_IMAGE])
            return mode
        except HTTPException as error:
            if getattr(error,'upstream_status',None) not in (400,404,415,422):raise
            last=error
    raise HTTPException(422,'嵌入模型图片请求格式探测失败：接口不兼容已支持的图片输入格式') from last


async def prepare_image_format(client,vault,config,inputs):
    if config.get('_embedding_image_format') or not any(isinstance(item,dict) for item in inputs):
        return
    if not config.get('multimodal_enabled'):
        raise HTTPException(422,'模型多模态开关未开启或嵌入输入格式不支持')
    key=await run_blocking(model_key,vault,config)
    config['_embedding_image_format']=await probe_image_format(client,config,key)


async def embed(client,config,key,texts,*,retry_uncertain=True):
    has_image=any(isinstance(item,dict) for item in texts)
    if has_image and not config.get('_embedding_image_format'):
        config['_embedding_image_format']=await probe_image_format(client,config,key)
    async with _image_request_gate(config,has_image):
        for attempt in range(4):
            try:return await _embed_once(client,config,key,texts)
            except HTTPException as error:
                if not getattr(error,'retryable',False) or not retry_uncertain and not getattr(error,'request_not_sent',False):raise
                if attempt==3:
                    error.retryable=False
                    error.index_retries_exhausted=True
                    detail=str(error.detail)
                    for phrase in ('。系统未自动重试','，未自动重试','；未重发 HTTP 请求'):
                        detail=detail.replace(phrase,'')
                    error.detail='嵌入服务在 3 次自动重试后仍失败；'+detail
                    raise
                await asyncio.sleep((2,5,10)[attempt])


async def _embed_once(client,config,key,texts):
    if not isinstance(texts,list) or not 1<=len(texts)<=32:raise HTTPException(422,'嵌入批量必须为 1–32 项')
    for item in texts:
        if isinstance(item,str):
            if not item.strip() or estimate(item)+32>embedding_window(config):raise HTTPException(422,'嵌入输入超过配置的上下文窗口，请缩短分片或调整窗口')
        elif (url:=_embedding_image_url(item)) is not None and config.get('multimodal_enabled'):
            if not url.startswith('data:image/jpeg;base64,') or len(url)>MAX_EMBEDDING_IMAGE_URL:raise HTTPException(422,'只允许已授权、本地限尺寸的 JPEG 图片嵌入输入')
            if embedding_window(config)<4096:raise HTTPException(422,'图片嵌入至少需要 4096 Token 的输入窗口')
        else:raise HTTPException(422,'模型多模态开关未开启或嵌入输入格式不支持')
    url=httpx.URL(config['base_url'].rstrip('/')+'/embeddings')
    if url.userinfo or url.query or url.fragment:raise HTTPException(422,'嵌入模型地址不能含凭据、查询参数或片段')
    client.validate_endpoint(url)
    inputs=_provider_inputs(texts,config)
    try:
        async with asyncio.timeout(120),client.session(url, 90) as (addresses, session):
            async with session.stream('POST',pinned_request_url(url, addresses),headers={'Host':url.netloc.decode(),'Authorization':'Bearer '+key},json={'model':config['model'],'input':inputs,'encoding_format':'float'},extensions={'sni_hostname':url.host}) as response:
                await check_response(response,key)
                payload=bytearray()
                async for chunk in response.aiter_bytes():
                    payload.extend(chunk)
                    if len(payload)>8*1024*1024:raise HTTPException(502,'嵌入响应超过大小限制')
        data=json.loads(payload);items=data['data']
        if sorted(item['index'] for item in items)!=list(range(len(texts))):raise ValueError()
        vectors=[item['embedding'] for item in sorted(items,key=lambda i:i['index'])];dim=config['dimensions']
        for vector in vectors:
            if not isinstance(vector,list):raise HTTPException(502,'嵌入模型未返回数值向量')
            if len(vector)<dim:raise HTTPException(502,f'模型返回 {len(vector)} 维向量，小于配置的 {dim} 维，请调整嵌入维度')
            if any(type(x) not in (int,float) or not math.isfinite(x) for x in vector):raise HTTPException(502,'嵌入向量包含无效数值')
        vectors=[v[:dim] for v in vectors]
        return vectors,data.get('usage') or {}
    except HTTPException as error:
        raise contextual(error,{**config,'_call_purpose':'file_embedding'}) from None
    except (httpx.HTTPError, TimeoutError) as error:
        raise contextual(transport_failure(error,'嵌入服务'),{**config,'_call_purpose':'file_embedding'}) from None
    except (ValueError,KeyError,TypeError):raise HTTPException(502,'嵌入模型响应无效或实际向量维度小于配置') from None
