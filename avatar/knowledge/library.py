"""Soul 私有素材目录及合并的增量完善队列；不自动绕过手工审核。"""
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import account_database_access
from avatar.knowledge import repository
from avatar.knowledge.repository import KnowledgeRepository
import uuid
import logging
from pathlib import Path
from fastapi import HTTPException
from avatar.core.db import now,event
from avatar.files.library.folders import ensure_filename_available,validate_path,validate_name,ensure_folders,with_folder_captions
from avatar.files.library.batch import BatchRequest
from avatar.knowledge.media import supports_asset
from avatar.knowledge.soul_document import matches_revision, utc_stamp

MAX_SYNC_ATTEMPTS = 3


def changed(db,user_id,*,analyse=True):
    stamp=now()
    repository.touch_knowledge(db,user_id,stamp,revision=uuid.uuid4().hex if analyse else None)
    return stamp


def folders(k,user_id,db=None):
    if db is None:
        with k.database.read(AccountScope(user_id),repeatable_read=True) as conn:
            return folders(k,user_id,conn)
    rows=repository.knowledge_folders(db,user_id)
    stamp=repository.collection_stamp(db,user_id)
    pending=repository.pending_asset_change(db,user_id)
    return {'items':[r['path'] for r in rows],'captions':{r['path']:r['caption'] for r in rows},'updated_at':utc_stamp(stamp),
            'pending':bool(pending and not pending['error'] and pending['runnable']),
            'error':pending['error'] if pending else ''}


def result(k,user_id):
    with k.database.read(AccountScope(user_id),repeatable_read=True) as db:
        files=KnowledgeRepository.assets(db,user_id)
        tree=folders(k,user_id,db)
    return {**tree,'files':files,'last_modified_at':tree['updated_at']}


def check(db,user,stamp):
    current=repository.collection_stamp(db,user['id'])
    if stamp is not None and not matches_revision(current,stamp):raise HTTPException(409,'知识库已更新，请刷新后重试')


def folder(k,user,body,operation):
    path=validate_path(body.path)
    if operation=='delete' and body.recursive:
        return k.batch(user,BatchRequest(action='delete',folders=[path],last_modified_at=body.last_modified_at))
    with k.database.write(AccountScope(user['id'])) as db:
        check(db,user,body.last_modified_at)
        existing=KnowledgeRepository.folder(db,user['id'],path)
        if operation=='create':
            if existing:raise HTTPException(409,'文件夹已存在')
            ensure_folders(db,user['id'],path,repository=KnowledgeRepository)
            repository.folder_caption(db,user['id'],path,body.caption.strip())
        else:
            if not existing:raise HTTPException(404,'文件夹不存在')
            rows=KnowledgeRepository.selected_files(db,user['id'],[],[path])
            if operation=='delete':
                children=KnowledgeRepository.selected_folders(db,user['id'],[path])-{path}
                if rows or children:raise HTTPException(409,'文件夹非空，请确认删除全部内容')
                KnowledgeRepository.delete_selection(db,user['id'],[],[path])
            elif body.new_name is not None:
                target=(path.rpartition('/')[0]+'/' if '/' in path else '')+validate_name(body.new_name)
                if target!=path:
                    ensure_filename_available(db,user['id'],target,repository=KnowledgeRepository)
                    names=KnowledgeRepository.selected_folders(db,user['id'],[path])
                    for name in names:validate_path(target+name[len(path):])
                    for row in rows:validate_path(target+row['relative_path'][len(path):])
                    KnowledgeRepository.move_folder(db,user['id'],path,target)
                path=target
            elif body.caption is not None:repository.folder_caption(db,user['id'],path,body.caption.strip())
            else:raise HTTPException(422,'请提供名称或说明')
        stamp=changed(db,user['id'],analyse=operation=='edit' and bool(rows))
        event(db,user['id'],user['username'],'管理 Soul 知识库目录',path,actor_id=user['id'])
    return {**result(k,user['id']),'path':path,'last_modified_at':stamp}


def rename(k,user,identifier,body):
    name=validate_name(body.new_name)
    with k.database.write(AccountScope(user['id'])) as db:
        check(db,user,body.last_modified_at);row=k.asset(user['id'],identifier,db)
        if Path(name).suffix.casefold()!=Path(row['filename']).suffix.casefold():raise HTTPException(422,'请保留原文件扩展名')
        parent=row['relative_path'].rpartition('/')[0];path=(parent+'/' if parent else '')+name;validate_path(path)
        ensure_filename_available(db,user['id'],path,identifier,repository=KnowledgeRepository)
        repository.rename_asset(db,user['id'],identifier,name,path)
        changed(db,user['id'],analyse=False)
    return result(k,user['id'])


def sync_assets(k):
    database=k.database
    with database.read(ServiceScope('List Soul asset updates')) as db:
        requests=repository.due_asset_sync(db,MAX_SYNC_ATTEMPTS)
    for request in requests:
        uid=request['user_id']
        try:
            with account_database_access(uid), database.write(AccountScope(uid)) as db:
                if not repository.claim_asset_sync(db,request):
                    continue
                account=AccountRepository.session_account(db,uid)
                if not account or account['account_status']!='active':
                    continue
                active=repository.current_build(db,uid)
                if active:
                    assets=[row for row in KnowledgeRepository.assets(db,uid) if supports_asset(row['filename'])]
                    assets.sort(key=lambda row:(row['created_at'],row['id']))
                    captions={row['id']:row['caption']
                              for row in with_folder_captions(db,assets,uid,repository=KnowledgeRepository)}
                    base=k.decode(active)
                    ids=[row['id'] for row in assets]
                    unchanged=(set(ids).issubset(base['asset_ids']) and
                               all(base['asset_captions'].get(key)==value for key,value in captions.items()))
                    if not unchanged:
                        k.refine({'id':uid,'username':account['username']},base['id'],base['document'],
                                 base['updated_at'],asset_ids=ids,db=db)
                repository.finish_asset_sync(db,request)
        except Exception as exc:
            if isinstance(exc,HTTPException):
                message=str(exc.detail)[:1000]
                retryable=exc.status_code in (408,409,429) or exc.status_code>=500
            else:
                logging.getLogger(__name__).warning('Soul asset sync failed (%s)',type(exc).__name__)
                message='素材同步暂时失败';retryable=True
            attempts=request['attempts']+1 if retryable else MAX_SYNC_ATTEMPTS
            with account_database_access(uid), database.write(AccountScope(uid)) as db:
                repository.asset_sync_error(db,request,message,attempts)
