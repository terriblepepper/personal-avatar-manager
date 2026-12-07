"""统一审核队列与批量决策，沿用管理员依赖及全局 CSRF 边界。"""
from typing import Literal
from fastapi import APIRouter,Depends,Query,Request
from fastapi.responses import FileResponse
from avatar.api.file_previews import word_pdf
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from avatar.api.dependencies import PageOffset, ShortPageSearch, admin
from avatar.profiles.review_queue import ReviewQueue

router=APIRouter(prefix='/api/admin/review-queue',tags=['统一审核'])


# 客户端不能指定审核人或账户所有权；批量只允许资料和 Soul 申请。
class ReviewItem(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind:Literal['profile','soul']
    id:str=Field(min_length=1,max_length=80)


class ReviewDecisionItem(ReviewItem):
    user_id: str | None = Field(default=None, min_length=1, max_length=80)


class ReviewBatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    items:list[ReviewDecisionItem]=Field(min_length=1,max_length=100)
    approve:StrictBool
    reason:str=Field(default='',max_length=1000)


class ReviewDeletionItem(ReviewItem):
    kind:Literal['profile','teacher_history','soul']


class ReviewDeletion(BaseModel):
    model_config=ConfigDict(extra='forbid')
    items:list[ReviewDeletionItem]=Field(min_length=1,max_length=100)


@router.post('/delete-all')
def dismiss_all(request:Request,user=Depends(admin)):
    return ReviewQueue(request.app.state.service,request.app.state.knowledge).dismiss_all(user)


@router.post('/delete')
def dismiss(body:ReviewDeletion,request:Request,user=Depends(admin)):
    return ReviewQueue(request.app.state.service,request.app.state.knowledge).dismiss(user,body.items)


@router.get('')
def reviews(request:Request,category:Literal['all','teacher','create','update','soul']='all',status:Literal['all','pending','approved','rejected']='pending',search: ShortPageSearch = '',offset: PageOffset = 0,user=Depends(admin)):
    return ReviewQueue(request.app.state.service,request.app.state.knowledge).page(user,category,status,search,offset)


@router.post('/batch')
def decide(body:ReviewBatch,request:Request,user=Depends(admin)):
    result = ReviewQueue(request.app.state.service,request.app.state.knowledge).decide(user,body.items,body)
    request.app.state.pending_reviews.invalidate()
    return result


@router.get('/{kind}/{identifier}')
def detail(kind:Literal['profile','teacher_history','soul'],identifier:str,request:Request,user=Depends(admin),
           user_id: str | None = Query(None, min_length=1, max_length=80)):
    return ReviewQueue(request.app.state.service,request.app.state.knowledge).detail(user,kind,identifier,user_id=user_id)


@router.get('/soul/{identifier}/assets/{asset_id}')
def soul_source(identifier:str,asset_id:str,request:Request,user=Depends(admin),preview_pdf:bool=False,
                user_id: str | None = Query(None, min_length=1, max_length=80)):
    knowledge = request.app.state.knowledge

    def resolve():
        return knowledge.review_source(user, identifier, asset_id, user_id=user_id)

    if preview_pdf:
        return word_pdf(resolve)
    path,item=resolve()
    return FileResponse(path,media_type=item['mime'],filename=item['filename'])
