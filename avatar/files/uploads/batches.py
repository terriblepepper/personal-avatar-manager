"""One owner notification per upload action; per-file audit records remain intact."""
import re
from typing import Literal
from fastapi import HTTPException
from pydantic import BaseModel,ConfigDict,Field
from avatar.contracts.db import AccountScope
from avatar.core.db import dump

UPLOADS={'profile':'上传资料附件','soul':'上传知识库素材'}


def batch_id(request):
    value=request.headers.get('x-upload-batch','')
    if value and not re.fullmatch('[0-9a-f]{32}',value):raise HTTPException(422,'上传批次标识无效')
    return value


def audit_detail(identifier,batch):
    return dump({'upload_batch_id':batch,'file_id':identifier}) if batch else ''


class UploadComplete(BaseModel):
    model_config=ConfigDict(extra='forbid')
    kind:Literal['profile','soul']
    selected:int=Field(ge=1,le=100000)
    skipped:int=Field(default=0,ge=0,le=100000)


def complete(database, user, identifier, body, *, count_uploads, notify_upload):
    if not re.fullmatch('[0-9a-f]{32}',identifier):raise HTTPException(422,'上传批次标识无效')
    with database.write(AccountScope(user['id'])) as db:
        count = count_uploads(db, user['id'], UPLOADS[body.kind], identifier)
        skipped=min(body.skipped,max(0,body.selected-count))
        failed=max(0,body.selected-count-skipped)
        content=f'成功上传 {count} 个文件'+(f'，跳过 {skipped} 个' if skipped else '')+(f'，失败或未完成 {failed} 个' if failed else '')
        label='资料文件' if body.kind=='profile' else 'Soul 素材'
        notify_upload(db, user['id'], label + '上传完成', content,
                      'upload:' + body.kind + ':' + identifier, 'files' if body.kind == 'profile' else 'knowledge')
    return {'completed':count,'failed':failed,'skipped':skipped}
