"""Reclaim only unreferenced EverOS projects after the build deletion commits."""
import fcntl
import json
import logging
import os
import shutil

from fastapi import HTTPException
from psycopg import Error as DatabaseError

from avatar.knowledge.everos_storage import project_for_build
from avatar.knowledge.memory_files import PROJECT, project_directory


def projects(row):
    tree = json.loads(row['memory_tree'])
    return {project for project in (project_for_build(dict(row)),tree.get('source_project',''))
            if PROJECT.fullmatch(project)}


def reclaim(memory, user_id, candidates):
    if not candidates:
        return
    owner, root = memory.scope(user_id)
    root = root.resolve()
    for project in sorted(candidates):
        state = root/'.avatar-worker'/owner/project
        target = project_directory(root,owner,project).parent.parent
        if state.resolve() != state:
            continue
        try:
            descriptor = os.open(state/'.lock', os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            descriptor = None
        try:
            if descriptor is not None:
                try:
                    fcntl.flock(descriptor,fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
            with memory.knowledge.database.connect(write=True,account_scope=user_id) as db:
                rows = db.execute('SELECT b.id,b.origin,b.memory_tree FROM soul_builds b WHERE b.user_id=?', (user_id,))
                if any(project in projects(row) for row in rows):
                    continue
                for table in ('everos_vectors','everos_vector_stage','everos_queue'):
                    db.execute(f'DELETE FROM {table} WHERE owner_hash=? AND project_id=?',(owner,project))
                for directory in (target,state):
                    if directory.is_dir():
                        shutil.rmtree(directory)
        finally:
            if descriptor is not None:
                os.close(descriptor)


def after_delete(memory, user_id, rows):
    try:
        reclaim(memory,user_id,set().union(*(projects(row) for row in rows)))
    except (OSError,ValueError,HTTPException,DatabaseError):
        logging.getLogger(__name__).warning('Soul project cleanup deferred',exc_info=False)


def collect(memory):
    database = memory.knowledge.database
    with database.connect() as db:
        owners = {row[0]: row[1] for row in db.execute("""
            SELECT id,encode(sha256(convert_to(id,'UTF8')),'hex') FROM users
        """)}
        referenced = {}
        for row in db.execute('SELECT user_id,id,origin,memory_tree FROM soul_builds'):
            referenced.setdefault(row['user_id'],set()).update(projects(row))
        storage = db.execute("""SELECT owner_hash,project_id FROM everos_queue
                 UNION SELECT owner_hash,project_id FROM everos_vectors
                 UNION SELECT owner_hash,project_id FROM everos_vector_stage""").fetchall()
    by_hash = {}
    for owner,project in storage:
        if PROJECT.fullmatch(project):
            by_hash.setdefault(owner,set()).add(project)
    for user_id,owner in owners.items():
        try:
            _,root = memory.scope(user_id)
            if not root.is_dir() and owner not in by_hash:
                continue
            candidates = by_hash.get(owner,set())
            for folder in (root/'avatar-soul',root/'.avatar-worker'/owner):
                if folder.is_dir() and folder.resolve()==folder.absolute():
                    candidates.update(path.name for path in folder.iterdir() if PROJECT.fullmatch(path.name))
            reclaim(memory,user_id,candidates-referenced.get(user_id,set()))
        except (OSError,ValueError,HTTPException,DatabaseError):
            logging.getLogger(__name__).warning('Soul project cleanup deferred')
