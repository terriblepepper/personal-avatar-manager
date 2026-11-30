"""Administrator-only model defaults. Mutations inherit the session CSRF check."""
import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from avatar.accounts.roles import ADMIN_ROLES
from avatar.api.dependencies import admin
from avatar.core.revisions import ModifiedAt
from avatar.models import platform_defaults
from avatar.models.capabilities import apply_capabilities, detect_default
from avatar.models.discovery import discover
from avatar.models.embedding import EmbeddingInput, resolve_config
from avatar.models.model_settings import ModelSettingsRequest, verify_api
from avatar.models.schemas import ModelConfigInput

router = APIRouter(prefix='/admin/model-defaults')
ModelKind = Literal['llm', 'embedding']


@router.get('/{kind}')
def get_default(kind: ModelKind, request: Request, user=Depends(admin)):
    with request.app.state.database.connect() as db:
        config, stamp = platform_defaults.saved(db, kind)
    return platform_defaults.admin_view(config, stamp, kind)


def resolve(state, kind, body):
    with state.database.connect() as db:
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        previous, stamp = platform_defaults.saved(db, kind)
        if kind == 'llm':
            config = state.service.vault.resolve(body, previous)
        else:
            chat = platform_defaults.current(db, 'llm') if body.use_chat_key else {}
            config = resolve_config(state.service.vault, body, previous, chat)
    return apply_capabilities(config, {}, embedding=kind == 'embedding'), stamp


async def save_default(state, kind, body, actor, expected):
    config, baseline = await asyncio.to_thread(resolve, state, kind, body)
    if expected != baseline:
        raise HTTPException(409, '平台默认模型已变化，请刷新后重试')
    client, vault = state.chat.model_client, state.service.vault
    embedding = kind == 'embedding'
    await verify_api(client, config, vault, embedding=embedding)
    on_change = state.service.models.on_change
    chat_key = config['encrypted_key'] if embedding and body.use_chat_key and not body.api_key else None
    saved = await asyncio.to_thread(platform_defaults.save, state.database, actor, kind, config,
                                    baseline, on_change, chat_key=chat_key, admin_roles=ADMIN_ROLES)
    state.capability_probes.start(
        detect_default(state.database, kind, config, saved['updated_at'], client, vault, on_change=on_change),
        name='avatar-platform-model-capability-detect',
    )
    return saved


@router.put('/llm')
async def save_llm(body: ModelSettingsRequest, request: Request, user=Depends(admin)):
    return await save_default(request.app.state, 'llm', body.model_config_input, user, body.updated_at)


@router.put('/embedding')
async def save_embedding(body: EmbeddingInput, request: Request, user=Depends(admin)):
    return await save_default(request.app.state, 'embedding', body, user, body.updated_at)


@router.delete('/{kind}')
def clear_default(kind: ModelKind, request: Request, updated_at: ModifiedAt | None = None, user=Depends(admin)):
    state = request.app.state
    return platform_defaults.save(state.database, user, kind, {}, None, state.service.models.on_change,
                                  expected=updated_at, admin_roles=ADMIN_ROLES)


async def options(state, kind, body):
    config, _ = await asyncio.to_thread(resolve, state, kind, body)
    if not config.get('encrypted_key'):
        raise HTTPException(422, '请填写此 Base URL 对应的 API Key 后获取模型')
    result = await discover(state.chat.model_client, config, state.service.vault.decrypt(config['encrypted_key']))
    if kind == 'embedding':
        result['models'] = [item for item in result['models'] if item['category'] in ('embedding', 'unknown')]
    return result


@router.post('/llm/options')
async def llm_options(body: ModelConfigInput, request: Request, user=Depends(admin)):
    return await options(request.app.state, 'llm', body)


@router.post('/embedding/options')
async def embedding_options(body: EmbeddingInput, request: Request, user=Depends(admin)):
    return await options(request.app.state, 'embedding', body)
