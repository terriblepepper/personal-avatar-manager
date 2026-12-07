"""用户资料目录仅保存逻辑路径，不作为宿主文件系统路径使用。"""
from fastapi import HTTPException
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from avatar.contracts.db import AccountScope
from avatar.core.revisions import ModifiedAt
from avatar.core.db import event
from avatar.files.repository import FilesRepository, move_folder_paths


def validate_path(path,*,root=False):
    if path=='' and root:return path
    parts=path.split('/')
    if (not path or len(path)>1024 or len(parts)>20 or '\\' in path
            or any(part in ('','.','..') or ':' in part or any(ord(c)<32 or ord(c)==127 for c in part) for part in parts)):
        raise HTTPException(422,'资料目录路径无效')
    return path


def ensure_folders(db, user_id, path, *, repository=FilesRepository):
    validate_path(path, root=True)
    if not path:
        return
    parts = path.split('/')
    ancestors = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
    if repository.file_path_conflict(db, user_id, ancestors):
        raise HTTPException(409, '同名文件或文件夹已存在')
    needed = set(ancestors) - repository.existing_folders(db, user_id, ancestors)
    if needed:
        if repository.folder_count(db, user_id) + len(needed) > 2000:
            raise HTTPException(413, '资料文件夹最多 2000 个')
        repository.add_folders(db, user_id, sorted(needed))


def inherited(db,user_id,path):
    settings={r['path']:r['visibility'] for r in FilesRepository.folders(db, user_id)}
    return folder_visibility(settings,path)


def folder_visibility(settings,path):
    while path:
        if settings.get(path) is not None:return settings[path]
        path=path.rpartition('/')[0]
    return 'private'


def refresh_inherited(db,user_id,stamp,ids):
    if not ids:return 0
    settings={r['path']:r['visibility'] for r in FilesRepository.folders(db, user_id)}
    rows=FilesRepository.inherited_visibility_files(db, user_id, ids)
    updates=[]
    for row in rows:
        visibility=folder_visibility(settings,row['relative_path'].rpartition('/')[0])
        if row['visibility']!=visibility or visibility=='public' and not row['saved_at']:
            updates.append((visibility,stamp if visibility=='public' else None,stamp,row['id'],user_id))
    FilesRepository.set_inherited_visibility(db, updates)
    return len(updates)


class FolderRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    path:str=Field(min_length=1,max_length=1024)
    last_modified_at:ModifiedAt|None=None
    recursive:StrictBool=False
    caption:str=Field(default='',max_length=2000)


class MaterialFolders:
    def __init__(self,attachments):self.files=attachments;self.database=attachments.database

    def list(self,user_id):
        with self.database.read(AccountScope(user_id)) as db:
            rows=FilesRepository.folders(db, user_id)
            settings={r['path']:r['visibility'] for r in rows}
            return {**self.files.collection_stats(db,user_id),
                    'items':[r['path'] for r in rows], 'captions':{r['path']:r['caption'] for r in rows},
                    'visibility':{p:folder_visibility(settings,p) for p in settings}}

    def create(self,user,body):
        path=validate_path(body.path)
        with self.database.write(AccountScope(user['id'])) as db:
            self.files.editable(db,user['id'],body.last_modified_at)
            if FilesRepository.folder(db, user['id'], path):raise HTTPException(409,'该文件夹已存在')
            ensure_folders(db,user['id'],path)
            FilesRepository.set_folder_caption(db, user['id'], path, body.caption.strip())
            modified=self.files.touch(db,user['id'])
            event(db,user['id'],user['username'],'新建资料文件夹',path,actor_id=user['id'])
        return {**self.list(user['id']),'last_modified_at':modified}


class NameRequest(BaseModel):
    model_config=ConfigDict(extra='forbid')
    new_name:str=Field(min_length=1,max_length=200)
    last_modified_at:ModifiedAt|None=None
    updated_at:ModifiedAt|None=None


class FolderRenameRequest(NameRequest):
    new_name:str|None=Field(default=None,min_length=1,max_length=200)
    caption:str|None=Field(default=None,max_length=2000)
    path:str=Field(min_length=1,max_length=1024)


def validate_name(name):
    name=name.strip()
    validate_path(name)
    if '/' in name:raise HTTPException(422,'名称不能包含目录分隔符')
    return name


def rename_folder(files,user,body):
    if body.new_name is None:
        if body.caption is None:raise HTTPException(422,'请提供名称或目录说明')
        path=validate_path(body.path)
        with files.database.write(AccountScope(user['id'])) as db:
            files.editable(db,user['id'],body.last_modified_at)
            caption=body.caption.strip()
            current=FilesRepository.folder(db, user['id'], path)
            if not current:raise HTTPException(404,'文件夹不存在')
            modified=files.touch(db,user['id'])
            if caption!=current['caption']:
                FilesRepository.set_folder_caption(db, user['id'], path, caption)
                ids = [row['id'] for row in FilesRepository.folder_contents(db, user['id'], path + '/')]
                if ids:
                    files.refresh_index(db, user['id'], ids)
            event(db,user['id'],user['username'],'修改资料目录说明',path,actor_id=user['id'])
        return {**MaterialFolders(files).list(user['id']),'last_modified_at':modified,'files':files.inventory(user['id'])}
    if body.caption is not None:raise HTTPException(422,'重命名和修改说明请分别保存')
    path=validate_path(body.path);name=validate_name(body.new_name)
    target=(path.rpartition('/')[0]+'/' if '/' in path else '')+name
    with files.database.write(AccountScope(user['id'])) as db:
        files.editable(db,user['id'],body.last_modified_at)
        folders={row['path'] for row in FilesRepository.folders(db, user['id'])}
        if path not in folders:raise HTTPException(404,'文件夹不存在')
        if path==target:return {**MaterialFolders(files).list(user['id']),'last_modified_at':files.collection_date(user['id'])}
        if target in folders:raise HTTPException(409,'同名文件夹已存在')
        if FilesRepository.file_path_conflict(db, user['id'], [target]):
            raise HTTPException(409, '已存在同名文件')
        rows = FilesRepository.renamed_materials(db, user['id'], path)
        updates=[(old,target+old[len(path):]) for old in folders if old==path or old.startswith(path+'/')]
        for old,new in updates:validate_path(new)
        file_updates=[(target+row['relative_path'][len(path):],row['id']) for row in rows]
        if any(len(new)>1024 for new,_ in file_updates):raise HTTPException(422,'改名后文件路径过长')
        modified=files.touch(db,user['id'])
        move_folder_paths(db, user['id'], updates, file_updates, modified)
        changed_descriptions = [row['id'] for row in rows if row['description_path_changed']]
        if changed_descriptions:
            files.refresh_index(db, user['id'], changed_descriptions)
        event(db,user['id'],user['username'],'重命名资料文件夹',path+' → '+target,actor_id=user['id'])
    return {**MaterialFolders(files).list(user['id']),'last_modified_at':modified,'path':target,'files':files.inventory(user['id'])}


def renamed_filename(original,name):
    from pathlib import Path
    name=name.strip()
    if not name or len(name)>200 or name in ('.','..') or '/' in name or '\\' in name or any(ord(c)<32 or ord(c)==127 for c in name):
        raise HTTPException(422,'文件名无效')
    suffix=Path(original).suffix
    if Path(name).suffix.lower()!=suffix.lower():raise HTTPException(422,'请保留原文件扩展名')
    return name[:-len(suffix)]+suffix if suffix else name


def ensure_filename_available(db, user_id, target, exclude_id='', *, repository=FilesRepository):
    if len(target) > 1024:
        raise HTTPException(422, '文件路径过长')
    if repository.file_path_conflict(db, user_id, [target], exclude_id) or repository.folder(db, user_id, target):
        raise HTTPException(409, '同名文件或文件夹已存在')


def rename_file(files,user,identifier,body):
    with files.database.write(AccountScope(user['id'])) as db:
        files.editable(db,user['id'],body.last_modified_at)
        row=FilesRepository.attachment(db, user['id'], identifier)
        if not row:raise HTTPException(404,'文件不存在')
        if body.updated_at is not None and body.updated_at!=row['updated_at']:raise HTTPException(409,'文件已变更，请刷新后重试')
        name=renamed_filename(row['filename'],body.new_name)
        parent=row['relative_path'].rpartition('/')[0]
        target=(parent+'/' if parent else '')+name
        ensure_filename_available(db,user['id'],target,identifier)
        modified=files.touch(db,user['id'])
        FilesRepository.rename_attachment(db, user['id'], identifier, name, target, modified)
        if name != row['filename']:
            files.refresh_index(db, user['id'], [identifier])
        event(db,user['id'],user['username'],'重命名资料文件',row['filename']+' → '+name,actor_id=user['id'])
    return {'files':files.inventory(user['id']),'last_modified_at':modified}


def with_folder_caption(db, row, *, repository=FilesRepository):
    return with_folder_captions(db, [row], row['user_id'], repository=repository)[0]


def with_folder_captions(db, rows, user_id, *, repository=FilesRepository):
    rows = [dict(row) for row in rows]
    parents = [row.get('relative_path', '').rpartition('/')[0] for row in rows]
    ancestors = {}
    wanted = set()
    for parent in set(parents):
        parts = parent.split('/') if parent else []
        ancestors[parent] = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
        wanted.update(ancestors[parent])

    captions = repository.folder_caption_map(db, user_id, sorted(wanted)) if wanted else {}
    for row, parent in zip(rows, parents):
        paths = ancestors[parent]
        row['folder_descriptions'] = [{'path':path, 'description':captions.get(path, '')} for path in paths]
        notes=['目录 '+path+'：'+captions[path] for path in paths if captions.get(path)]
        row['caption']='\n'.join([*notes,row.get('caption','')]).strip()[:8000]
    return rows
