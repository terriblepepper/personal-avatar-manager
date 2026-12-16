import asyncio
from fastapi import APIRouter,Depends,Request
from avatar.api.dependencies import owner
from avatar.core.revisions import ModifiedAt
from avatar.models.embedding import EmbeddingInput,EmbeddingSettings
from avatar.models.model_settings import verify_api
from avatar.models.capabilities import detect, remember
from avatar.models.discovery import discover
from avatar.models.model_config import model_key
from avatar.rag.invalidation import index_status

router=APIRouter(prefix='/api/me/embedding-settings',tags=['嵌入模型'])

@router.get('')
def get(request:Request,user=Depends(owner)):
    service = EmbeddingSettings(request.app.state.service.models)
    return index_status(service.database, user['id'], service.get(user['id']))

@router.put('')
async def save(body:EmbeddingInput,request:Request,user=Depends(owner)):
    service=EmbeddingSettings(request.app.state.service.models)
    config = await asyncio.to_thread(service.prepare, user, body, check_revision=True)
    await verify_api(request.app.state.chat.model_client,config,service.vault,embedding=True)
    saved=await asyncio.to_thread(service.save,user,body,validated=config)
    request.app.state.capability_probes.start(
        detect(service.database, user['id'], config, request.app.state.chat.model_client,
               service.vault, on_change=service.models.on_change, embedding=True),
        name='avatar-embedding-capability-detect')
    return await asyncio.to_thread(index_status, service.database, user['id'], saved)

@router.delete('')
def use_default(request: Request, updated_at: ModifiedAt | None = None, user=Depends(owner)):
    service = EmbeddingSettings(request.app.state.service.models)
    return index_status(service.database, user['id'], service.use_default(user, updated_at))

@router.post('/options')
async def options(body:EmbeddingInput,request:Request,user=Depends(owner)):
    service=EmbeddingSettings(request.app.state.service.models)
    config = await asyncio.to_thread(service.prepare, user, body)
    result=await discover(request.app.state.chat.model_client,config,model_key(service.vault, config))
    await asyncio.to_thread(remember,service.database,user['id'],config,result['models'],on_change=service.models.on_change)
    result['models']=[item for item in result['models'] if item['category'] in ('embedding','unknown')]
    return result
