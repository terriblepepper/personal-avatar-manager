"""Soul 私有素材目录及合并的增量完善队列；不自动绕过手工审核。"""
import json
import uuid
import logging
from pathlib import Path
from fastapi import HTTPException
from avatar.core.db import now,event
from avatar.files.library.folders import ensure_filename_available,validate_path,validate_name,ensure_folders,with_folder_captions
from avatar.files.library.batch import BatchRequest
from avatar.knowledge.media import supports_asset

MAX_SYNC_ATTEMPTS = 3


def changed(db,user_id,*,analyse=True):
    stamp=now()
    db.execute('INSERT INTO knowledge_collections VALUES(?,?) ON CONFLICT(user_id,id) DO UPDATE SET updated_at=excluded.updated_at',(user_id,stamp))
    if analyse and db.execute('SELECT 1 FROM active_souls WHERE user_id=?',(user_id,)).fetchone():
        db.execute("INSERT INTO knowledge_asset_updates(user_id,revision,error,updated_at) VALUES(?,?,'',?) ON CONFLICT(user_id,id) DO UPDATE SET revision=excluded.revision,error='',attempts=0,updated_at=excluded.updated_at",(user_id,uuid.uuid4().hex,stamp))
    return stamp


def folders(k,user_id,db=None):
    if db is None:
        with k.database.connect() as conn:
            return folders(k,user_id,conn)
    rows=db.execute('SELECT path,caption FROM knowledge_folders WHERE user_id=? ORDER BY path',(user_id,)).fetchall()
    stamp=db.execute('SELECT updated_at FROM knowledge_collections WHERE user_id=?',(user_id,)).fetchone()
    pending=db.execute("""SELECT error,NOT EXISTS(SELECT 1 FROM soul_builds WHERE user_id=? AND
            status IN ('waiting_user','ready','pending')) AS runnable FROM knowledge_asset_updates WHERE user_id=?""",
            (user_id,user_id)).fetchone()
    return {'items':[r['path'] for r in rows],'captions':{r['path']:r['caption'] for r in rows},'updated_at':stamp[0] if stamp else '',
            'pending':bool(pending and not pending['error'] and pending['runnable']),'error':pending[0] if pending else ''}


def result(k,user_id):
    with k.database.connect() as db:
        files=[dict(r) for r in db.execute('SELECT * FROM knowledge_assets WHERE user_id=? ORDER BY created_at DESC',(user_id,))]
        tree=folders(k,user_id,db)
    return {**tree,'files':files,'last_modified_at':tree['updated_at']}


def check(db,user,stamp):
    current=db.execute('SELECT updated_at FROM knowledge_collections WHERE user_id=?',(user['id'],)).fetchone()
    if stamp is not None and stamp!=(current[0] if current else ''):raise HTTPException(409,'知识库已更新，请刷新后重试')


def folder(k,user,body,operation):
    path=validate_path(body.path)
    if operation=='delete' and body.recursive:
        return k.batch(user,BatchRequest(action='delete',folders=[path],last_modified_at=body.last_modified_at))
    with k.database.connect(write=True,account_scope=user['id']) as db:
        check(db,user,body.last_modified_at)
        existing=db.execute('SELECT 1 FROM knowledge_folders WHERE user_id=? AND path=?',(user['id'],path)).fetchone()
        if operation=='create':
            if existing:raise HTTPException(409,'文件夹已存在')
            ensure_folders(db,user['id'],path,table='knowledge_folders')
            db.execute('UPDATE knowledge_folders SET caption=? WHERE user_id=? AND path=?',(body.caption.strip(),user['id'],path))
        else:
            if not existing:raise HTTPException(404,'文件夹不存在')
            prefix=path+'/'
            rows=db.execute('SELECT * FROM knowledge_assets WHERE user_id=? AND substr(relative_path,1,?)=?',(user['id'],len(prefix),prefix)).fetchall()
            if operation=='delete':
                children=db.execute('SELECT 1 FROM knowledge_folders WHERE user_id=? AND substr(path,1,?)=?',(user['id'],len(prefix),prefix)).fetchone()
                if rows or children:raise HTTPException(409,'文件夹非空，请确认删除全部内容')
                db.execute('DELETE FROM knowledge_folders WHERE user_id=? AND path=?',(user['id'],path))
            elif body.new_name is not None:
                target=(path.rpartition('/')[0]+'/' if '/' in path else '')+validate_name(body.new_name)
                if target!=path:
                    ensure_filename_available(db,user['id'],target,table='knowledge_folders')
                    names=[r[0] for r in db.execute('SELECT path FROM knowledge_folders WHERE user_id=? AND (path=? OR substr(path,1,?)=?)',(user['id'],path,len(prefix),prefix))]
                    for name in names:validate_path(target+name[len(path):])
                    for row in rows:validate_path(target+row['relative_path'][len(path):])
                    for name in names:db.execute('UPDATE knowledge_folders SET path=? WHERE user_id=? AND path=?',(target+name[len(path):],user['id'],name))
                    db.execute('UPDATE knowledge_assets SET relative_path=?||substr(relative_path,?) WHERE user_id=? AND substr(relative_path,1,?)=?',(target,len(path)+1,user['id'],len(prefix),prefix))
                path=target
            elif body.caption is not None:db.execute('UPDATE knowledge_folders SET caption=? WHERE user_id=? AND path=?',(body.caption.strip(),user['id'],path))
            else:raise HTTPException(422,'请提供名称或说明')
        stamp=changed(db,user['id'],analyse=operation=='edit' and bool(rows))
        event(db,user['id'],user['username'],'管理 Soul 知识库目录',path,actor_id=user['id'])
    return {**result(k,user['id']),'path':path,'last_modified_at':stamp}


def rename(k,user,identifier,body):
    name=validate_name(body.new_name)
    with k.database.connect(write=True,account_scope=user['id']) as db:
        check(db,user,body.last_modified_at);row=k.asset(user['id'],identifier,db)
        if Path(name).suffix.casefold()!=Path(row['filename']).suffix.casefold():raise HTTPException(422,'请保留原文件扩展名')
        parent=row['relative_path'].rpartition('/')[0];path=(parent+'/' if parent else '')+name;validate_path(path)
        ensure_filename_available(db,user['id'],path,identifier,table='knowledge_folders')
        db.execute('UPDATE knowledge_assets SET filename=?,relative_path=? WHERE user_id=? AND id=?',(name,path,user['id'],identifier))
        changed(db,user['id'],analyse=False)
    return result(k,user['id'])


def sync_assets(k):
    with k.database.connect() as db:
        requests=[dict(r) for r in db.execute("""SELECT q.*,u.username FROM knowledge_asset_updates q
            JOIN users u ON u.id=q.user_id WHERE u.account_status='active' AND q.attempts<?
            AND (NOT EXISTS(SELECT 1 FROM active_souls a WHERE a.user_id=q.user_id) OR
                 NOT EXISTS(SELECT 1 FROM soul_builds b WHERE b.user_id=q.user_id AND b.status IN ('queued','running','waiting_user','ready','pending')))
            AND q.updated_at::timestamptz<=now()-(CASE WHEN q.attempts=0 THEN 3 ELSE 15*q.attempts*q.attempts END)*interval '1 second'
            ORDER BY q.updated_at LIMIT 128""",(MAX_SYNC_ATTEMPTS,))]
    for request in requests:
        uid=request['user_id']
        token=(uid,request['revision'])
        with k.database.connect() as db:
            active=db.execute('SELECT b.* FROM active_souls a JOIN soul_builds b ON b.id=a.build_id AND b.user_id=a.user_id WHERE a.user_id=?',(uid,)).fetchone()
            assets=[dict(r) for r in db.execute('SELECT * FROM knowledge_assets WHERE user_id=? ORDER BY created_at,id',(uid,)) if supports_asset(r['filename'])] if active else []
            captions={r['id']:r['caption'] for r in with_folder_captions(db,assets,uid,table='knowledge_folders')}
        if not active:
            with k.database.connect(write=True,account_scope=uid) as db:
                db.execute('DELETE FROM knowledge_asset_updates WHERE user_id=? AND revision=?',token)
            continue
        base=k.decode(active);ids=[r['id'] for r in assets]
        if set(ids).issubset(base['asset_ids']) and all(base['asset_captions'].get(key)==value for key,value in captions.items()):
            with k.database.connect(write=True,account_scope=uid) as db:
                db.execute('DELETE FROM knowledge_asset_updates WHERE user_id=? AND revision=?',token)
            continue
        try:
            k.refine({'id':request['user_id'],'username':request['username']},base['id'],base['document'],base['updated_at'],asset_ids=ids)
        except Exception as exc:
            if isinstance(exc,HTTPException):
                message=str(exc.detail)[:1000]
                retryable=exc.status_code in (408,409,429) or exc.status_code>=500
            else:
                logging.getLogger(__name__).warning('Soul asset sync failed (%s)',type(exc).__name__)
                message='素材同步暂时失败';retryable=True
            attempts=request['attempts']+1 if retryable else MAX_SYNC_ATTEMPTS
            with k.database.connect(write=True,account_scope=uid) as db:
                db.execute('UPDATE knowledge_asset_updates SET error=?,attempts=?,updated_at=? WHERE user_id=? AND revision=? AND attempts=?',
                           (message,attempts,now(),*token,request['attempts']))
            continue
        with k.database.connect(write=True,account_scope=uid) as db:
            db.execute('DELETE FROM knowledge_asset_updates WHERE user_id=? AND revision=?',token)
