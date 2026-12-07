"""Generation scope crosses WIT adapters without adding client-controlled fields."""
from fastapi import HTTPException
from pathlib import Path
import json
from contextlib import contextmanager
from avatar.files.conversation.resources import scan_input
from avatar.files.repository import FilesRepository
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope
from avatar.core.execution import current_generation, authorization, execution_guard
from avatar.skills.policy import require_skills_enabled
from avatar.conversation.jobs import authorization_repository as repo
from avatar.conversation.jobs.authority_repository import GenerationAuthority
from avatar.conversation.pause_state import pending, available_outputs


@contextmanager
def generation_scope(job,database=None):
    token = current_generation.set(job)
    try:
        def validate():
            with database.read(AccountScope(job['user_id']), repeatable_read=True) as db:
                validate_authorization(db, job)
        with execution_guard(validate if database else None, stream_authority=generation_running(job) if database else None):
            yield
    finally:
        current_generation.reset(token)


def generation_running(job):
    claim = json.loads(job['authorization']).get('claim_token')
    return GenerationAuthority(job['task_id'], job['user_id'], claim)


def capture_authorization(db,user_id,body):
    files = FilesRepository.referenced_ids(db, user_id, body.conversation_id)
    materials = FilesRepository.attachment_ids(db, user_id)
    cutoff = repo.material_cutoff(db)
    versions = repo.model_versions(db, user_id)
    effort = repo.effort(db, user_id, body.conversation_id)
    return dict(skills={},files=files,materials=materials,material_owner_id=user_id,
                public_materials_cutoff=cutoff,versions=versions,reasoning_effort=effort)


def validate_versions(db,user_id,scope):
    recorded = scope.get('versions', {})
    current = repo.model_versions(db, user_id)
    for key in ('model_settings', 'embedding_settings'):
        if recorded.get(key) and current.get(key) != recorded[key]:
            raise HTTPException(409,'排队期间模型配置已改变，请重新发起请求')


def validate_authorization(db,job=None,*,lock=False):
    job=job or current_generation.get()
    if not job:return
    if not isinstance(job,dict):job=dict(job)
    uid=job['user_id'];scope=json.loads(job['authorization'])
    actor = AccountRepository.session_account(db, uid)
    if not actor or actor['account_status'] != 'active':
        raise HTTPException(403, '账户已停用，未继续执行或保存回答')
    if not repo.active_claim(db, job['task_id'], uid, scope.get('claim_token'), lock=lock):
        raise HTTPException(409, '原请求已结束，未继续执行或保存回答')
    validate_versions(db,uid,scope)
    if job.get('_source_guard'):
        job['_source_guard'](db,full=lock)
    if scope.get('skills'):
        require_skills_enabled()


def sandbox_inputs(chat, user_id, parent_id, files, saved=(), pause_id=None, *, include_profile=True, identifiers, digests):
    scope, job = authorization(), current_generation.get()
    identifiers = set(identifiers)
    profile_ids = identifiers if scope is None else identifiers.intersection(scope.get('materials', ()))
    chat_ids = {item['id'] for item in files} & identifiers
    if scope is not None:
        chat_ids.intersection_update(scope.get('files', ()))
    generated_ids = {item['id'] for item in saved} & identifiers
    file_directory = chat.chat_files.directory
    materials = chat.service.attachments.directory
    with chat.service.database.read(AccountScope(user_id), repeatable_read=True) as db:
        validate_authorization(db, job)
        profile = (FilesRepository.attachments(db, user_id, sorted(profile_ids))
                   if include_profile and profile_ids else [])
        shared = ([row for row in FilesRepository.chat_originals(db, user_id, parent_id, sorted(chat_ids))
                   if row['referenced']] if chat_ids else [])
        generated = []
        if generated_ids:
            task = pending(db, user_id, parent_id)
            if task and task['snapshot']['agent_pause_id'] == pause_id:
                confirmed = generated_ids.intersection(task['outputs'])
                generated = available_outputs(chat, db, user_id, parent_id, sorted(confirmed))
        if chat_ids != {row['id'] for row in shared} or generated_ids != {row['id'] for row in generated}:
            raise HTTPException(409, '文件已删除或引用授权已撤销，未读取原件')

    # The executor rebuilds this catalog during authorization immediately before running and before keeping results.
    def read(path, expected, maximum, keep):
        try:
            with path.open('rb') as stream:
                return scan_input(stream, maximum, keep=keep, expected=expected, cache=digests)
        except FileNotFoundError:
            raise HTTPException(404, '文件原件已删除') from None

    inputs = {}
    for rows, directory in ((profile, materials), (shared, file_directory), (generated, file_directory)):
        for item in rows:
            identifier = item['id']
            name = identifier+'.blob'
            path = materials.path(user_id,name) if directory is materials else file_directory.path(user_id,parent_id,name)
            inputs[identifier] = {
                'path':'inputs/'+identifier+'/'+Path(item['filename']).name,
                'scan':lambda maximum, keep, path=path, expected=dict(item).get('sha256'): read(path, expected, maximum, keep),
            }
    return inputs
