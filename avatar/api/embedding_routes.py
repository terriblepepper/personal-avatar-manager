import asyncio
from fastapi import APIRouter,Depends,HTTPException,Request
from avatar.api.dependencies import owner
from avatar.core.revisions import ModifiedAt
from avatar.models.embedding import EmbeddingInput,EmbeddingSettings
from avatar.models.model_settings import verify_api
from avatar.models.capabilities import detect, remember
from avatar.models.discovery import discover
from avatar.rag.invalidation import index_status

router=APIRouter(prefix='/api/me/embedding-settings',tags=['嵌入模型'])

@router.get('')
def get(request:Request,user=Depends(owner)):
    service = EmbeddingSettings(request.app.state.service.models)
    return index_status(service.database, user['id'], service.get(user['id']))

@router.put('')
async def save(body:EmbeddingInput,request:Request,user=Depends(owner)):
    service=EmbeddingSettings(request.app.state.service.models)
    def prepare():
        with service.database.connect() as db:
            _, stamp = service.explicit(db, user['id'])
            if body.updated_at != stamp:
                raise HTTPException(409,'嵌入配置已变化，请刷新后保存')
            return service.resolve(db,user,body)
    config=await asyncio.to_thread(prepare)
    await verify_api(request.app.state.chat.model_client,config,service.vault,embedding=True)
    saved=await asyncio.to_thread(service.save,user,body,validated=config)
    request.app.state.capability_probes.start(
        detect(service.database, user['id'], config, request.app.state.chat.model_client,
               service.vault, on_change=service.models.on_change),
        name='avatar-embedding-capability-detect')
    return await asyncio.to_thread(index_status, service.database, user['id'], saved)

@router.delete('')
def use_default(request: Request, updated_at: ModifiedAt | None = None, user=Depends(owner)):
    service = EmbeddingSettings(request.app.state.service.models)
    return index_status(service.database, user['id'], service.use_default(user, updated_at))

@router.post('/options')
async def options(body:EmbeddingInput,request:Request,user=Depends(owner)):
    service=EmbeddingSettings(request.app.state.service.models)
    def prepare():
        with service.database.connect() as db:return service.resolve(db,user,body)
    config=await asyncio.to_thread(prepare)
    result=await discover(request.app.state.chat.model_client,config,service.vault.decrypt(config['encrypted_key']))
    await asyncio.to_thread(remember,service.database,user['id'],config,result['models'],on_change=service.models.on_change)
    result['models']=[item for item in result['models'] if item['category'] in ('embedding','unknown')]
    return result
