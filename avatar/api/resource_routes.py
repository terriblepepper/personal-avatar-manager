"""Administrator resource budgets; never claims an unconfirmed OS limit."""
from fastapi import APIRouter,Depends,Request
from avatar.api.dependencies import admin
from avatar.core.resource_budget import ResourcePolicy
from avatar.core.performance import snapshot

router=APIRouter(prefix='/api/admin/rag-resources',tags=['资源预算'])


@router.get('')
def status(request:Request,user=Depends(admin)):
    state = request.app.state
    return {**state.rag_resources.status(), 'performance': snapshot(),
            'dispatch': dict(state.changes.health)}


@router.put('')
async def save(body:ResourcePolicy,request:Request,user=Depends(admin)):
    return await request.app.state.resource_settings.save(body)
