"""Reclaim only unreferenced EverOS projects after the build deletion commits."""
import fcntl
import json
import logging
import os
import shutil

from fastapi import HTTPException
from psycopg import Error as DatabaseError

from avatar.accounts.everos_owner_repository import owner_page
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import account_database_access
from avatar.knowledge.everos_repository import delete_project, project_keys
from avatar.knowledge.memory_files import PROJECT, project_directory, project_for_build
from avatar.knowledge.repository import project_references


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
            with account_database_access(user_id), memory.knowledge.database.write(AccountScope(user_id)) as db:
                if any(project in projects(row) for row in project_references(db,user_id)):
                    continue
                delete_project(db,user_id,owner,project)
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
    with database.read(ServiceScope('Select accounts for incremental Soul cleanup')) as db:
        owners = owner_page(db, memory.gc_after_owner, 16)
    if not owners:
        memory.gc_after_owner = ''
        return
    for row in owners:
        user_id, owner = row['id'], row['owner_hash']
        try:
            _,root = memory.scope(user_id)
            with account_database_access(user_id), database.read(AccountScope(user_id)) as db:
                candidates = {project for project in project_keys(db,user_id,owner) if PROJECT.fullmatch(project)}
                retained = set().union(*(projects(build) for build in project_references(db,user_id)))
            for folder in (root/'avatar-soul',root/'.avatar-worker'/owner):
                if folder.is_dir() and folder.resolve()==folder.absolute():
                    candidates.update(path.name for path in folder.iterdir() if PROJECT.fullmatch(path.name))
            reclaim(memory,user_id,candidates-retained)
        except (OSError,ValueError,HTTPException,DatabaseError):
            logging.getLogger(__name__).warning('Soul project cleanup deferred')
        memory.gc_after_owner = user_id
