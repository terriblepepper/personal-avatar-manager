"""Model-callable public original export; snapshots are published with a successful reply."""
import uuid
from typing import Annotated
from fastapi import HTTPException
from pydantic import ConfigDict, Field, field_validator
from avatar.contracts.db import AccountScope, PublicReadScope
from avatar.contracts.tool_arguments import ToolArguments
from avatar.files.repository import FilesRepository


class PublicMaterialRequest(ToolArguments):
    model_config=ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    file_ids:list[Annotated[str,Field(min_length=1,max_length=80)]]=Field(min_length=1,max_length=5)

    @field_validator('file_ids')
    @classmethod
    def unique_files(cls, values):
        return list(dict.fromkeys(values))


class PublicMaterials:
    def __init__(self,chat):
        self.database=chat.service.database
        self.chat_files=chat.chat_files

    def prepare(self,owner_id,request,workspace=None,task_id=None,*,reserved=()):
        outputs=[]
        scope = AccountScope(owner_id) if workspace else PublicReadScope()
        with self.database.read(scope) as db:
            storage_owner=self.chat_files.session(db,owner_id,workspace)['user_id'] if workspace else owner_id
            excluded = self.chat_files.workspace_access.linked_files(db, task_id) if workspace and task_id else []
            for identifier in dict.fromkeys(request.file_ids):
                row = FilesRepository.published_attachment(db, owner_id, identifier)
                if not row:
                    raise HTTPException(404, '指定公开资料不存在或已取消公开')
                existing = FilesRepository.reusable_public_copy(
                    db, storage_owner, workspace, row['filename'], row['sha256'], excluded,
                ) if workspace else None
                if existing and (existing['id'] in reserved or any(item['id']==existing['id'] for item in outputs)):
                    existing=None
                outputs.append({'id':existing['id'] if existing else str(uuid.uuid4()),'reuse':bool(existing),
                                'public_material_id':row['id'],'filename':row['filename'],'sha256':row['sha256'],'size':row['size']})
        return outputs

    @staticmethod
    def validate(db, owner_id, item, *, lock=True):
        row = FilesRepository.published_attachment(db, owner_id, item['public_material_id'], lock=lock)
        if not row or any(row[key]!=item[key] for key in ('sha256','filename','size')):
            raise HTTPException(409,'公开资料或权限已变化，文件未发送，请重新请求')
        return row
