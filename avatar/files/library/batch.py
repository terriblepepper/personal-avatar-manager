"""Owned file/folder selection and inheritable library permissions."""
from typing import Literal
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from avatar.core.db import event
from avatar.core.revisions import ModifiedAt
from avatar.files.library.folders import MaterialFolders, refresh_inherited, validate_path


class BatchRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action:Literal['public','private','delete']
    ids:list[str]=Field(default_factory=list,max_length=1000)
    folders:list[str]=Field(default_factory=list,max_length=1000)
    last_modified_at:ModifiedAt|None=None


def select(db,user_id,body,*,knowledge=False):
    table='knowledge_assets' if knowledge else 'attachments'
    tree='knowledge_folders' if knowledge else 'material_folders'
    ids=set(body.ids);paths=set(body.folders)
    if not ids and not paths:raise HTTPException(422,'请先选择文件或文件夹')
    for path in paths:validate_path(path)
    roots=list(paths)
    folders={r[0] for r in db.execute(f"""SELECT path FROM {tree} WHERE user_id=? AND
        (path=ANY(?::text[]) OR EXISTS (SELECT FROM unnest(?::text[]) AS root(path)
            WHERE starts_with({tree}.path,root.path||'/')))""",(user_id,roots,roots))} if roots else set()
    rows=db.execute(f"""SELECT id FROM {table} WHERE user_id=? AND
        (id=ANY(?::text[]) OR EXISTS (SELECT FROM unnest(?::text[]) AS root(path)
            WHERE starts_with(relative_path,root.path||'/')))""",(user_id,list(ids),roots)).fetchall()
    if not ids.issubset({r['id'] for r in rows}) or not paths.issubset(folders):
        raise HTTPException(404,'所选文件或文件夹不存在，请刷新后重试')
    return rows,folders


def apply(files,user,body):
    if body.action=='delete':
        result=files.remove(user,last_modified_at=body.last_modified_at,selection=body)
    else:
        with files.database.connect(write=True, account_scope=user['id']) as db:
            files.editable(db,user['id'],body.last_modified_at)
            rows,_=select(db,user['id'],body)
            stamp=files.touch(db,user['id'])
            db.executemany('UPDATE material_folders SET visibility=? WHERE user_id=? AND path=?',[(body.action,user['id'],p) for p in set(body.folders)])
            changed=db.execute("""UPDATE attachments SET visibility=?,visibility_override=1,saved_at=coalesce(saved_at,?),updated_at=?
                WHERE user_id=? AND id=ANY(?::text[]) AND (visibility<>? OR visibility_override=0 OR saved_at IS NULL)""",
                (body.action,stamp,stamp,user['id'],body.ids,body.action)).rowcount
            if body.folders:
                changed+=refresh_inherited(db,user['id'],stamp,[r['id'] for r in rows])
            event(db,user['id'],user['username'],'批量设置资料权限',body.action,actor_id=user['id'])
        result={'last_modified_at':stamp,'changed_count':changed}
    return {**result,**MaterialFolders(files).list(user['id']),'files':files.inventory(user['id'])}
