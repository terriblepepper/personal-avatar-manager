"""Account limits shared by public visitor entry points."""
from fastapi import APIRouter, Depends, Request

from avatar.accounts.auth import current_user
from avatar.protocols.tasks.public_avatar_access import PublicAvatarAccess
from avatar.protocols.tasks.visitor_quota import VisitorAccessLimits


router = APIRouter(prefix='/api/me', tags=['访客访问额度'])


@router.get('/visitor-access-limits')
@router.get('/town-access-limits', include_in_schema=False)
def own_access_limits(request: Request, user=Depends(current_user)):
    return PublicAvatarAccess(request.app.state.database).own_limits(user['id'])


@router.put('/visitor-access-limits')
@router.put('/town-access-limits', include_in_schema=False)
def update_access_limits(body: VisitorAccessLimits, request: Request, user=Depends(current_user)):
    return PublicAvatarAccess(request.app.state.database).update_limits(user['id'], body)
