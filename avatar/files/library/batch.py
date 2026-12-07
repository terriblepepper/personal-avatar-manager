"""Owned file/folder selection and inheritable library permissions."""
from typing import Literal
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from avatar.contracts.db import AccountScope
from avatar.core.db import event
from avatar.core.revisions import ModifiedAt
from avatar.files.repository import FilesRepository
from avatar.files.library.folders import MaterialFolders, refresh_inherited, validate_path


class BatchRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action:Literal['public','private','delete']
    ids:list[str]=Field(default_factory=list,max_length=1000)
    folders:list[str]=Field(default_factory=list,max_length=1000)
    last_modified_at:ModifiedAt|None=None


def select(db, user_id, body, *, repository=FilesRepository):
    ids = set(body.ids)
    paths = set(body.folders)
    if not ids and not paths:
        raise HTTPException(422, '请先选择文件或文件夹')
    for path in paths:
        validate_path(path)
    roots = sorted(paths)
    folders = repository.selected_folders(db, user_id, roots) if roots else set()
    rows = repository.selected_files(db, user_id, sorted(ids), roots)
    if not ids.issubset({r['id'] for r in rows}) or not paths.issubset(folders):
        raise HTTPException(404, '所选文件或文件夹不存在，请刷新后重试')
    return rows, folders


def apply(files,user,body):
    if body.action=='delete':
        result=files.remove(user,last_modified_at=body.last_modified_at,selection=body)
    else:
        with files.database.write(AccountScope(user['id'])) as db:
            files.editable(db,user['id'],body.last_modified_at)
            rows,_=select(db,user['id'],body)
            stamp=files.touch(db,user['id'])
            FilesRepository.set_folder_visibility(db, user['id'], sorted(set(body.folders)), body.action)
            changed = FilesRepository.set_explicit_visibility(db, user['id'], body.ids, body.action, stamp)
            if body.folders:
                changed+=refresh_inherited(db,user['id'],stamp,[r['id'] for r in rows])
            event(db,user['id'],user['username'],'批量设置资料权限',body.action,actor_id=user['id'])
        result={'last_modified_at':stamp,'changed_count':changed}
    return {**result,**MaterialFolders(files).list(user['id']),'files':files.inventory(user['id'])}
