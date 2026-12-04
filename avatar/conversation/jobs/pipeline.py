"""Generation scope crosses WIT adapters without adding client-controlled fields."""
from fastapi import HTTPException
from pathlib import Path
import json
from contextlib import contextmanager
from avatar.files.conversation.resources import scan_input
from avatar.core.execution import current_generation, authorization, execution_guard
from avatar.skills.policy import require_skills_enabled
from avatar.conversation.pause_state import pending, available_outputs


@contextmanager
def generation_scope(job,database=None):
    token = current_generation.set(job)
    try:
        def validate():
            with database.connect() as db:validate_authorization(db,job)
        with execution_guard(validate if database else None, stream_authority=generation_running(job) if database else None):
            yield
    finally:
        current_generation.reset(token)


def generation_running(job):
    claim = json.loads(job['authorization']).get('claim_token')
    return ("""EXISTS (SELECT 1 FROM chat_generation_jobs j JOIN users u ON u.id=j.user_id
                      WHERE j.task_id=? AND j.user_id=? AND j.state='running' AND u.account_status='active'
                      AND (j.authorization::jsonb->>'claim_token') IS NOT DISTINCT FROM ?)""",
            (job['task_id'], job['user_id'], claim))


def capture_authorization(db,user_id,body):
    files=[row['id'] for row in db.execute('SELECT id FROM chat_files WHERE user_id=? AND conversation_id=? AND referenced=1',(user_id,body.conversation_id))]
    materials=[row['id'] for row in db.execute("SELECT id FROM attachments WHERE user_id=? OR (visibility='public' AND saved_at IS NOT NULL)",(user_id,))]
    versions = _model_versions(db, user_id)
    conversation = db.execute('SELECT tools_config FROM chat_conversations WHERE id=? AND user_id=?',
                              (body.conversation_id,user_id)).fetchone()
    effort = json.loads(conversation[0]).get('reasoning_effort') if conversation else None
    return dict(skills={},files=files,materials=materials,versions=versions,reasoning_effort=effort)


def _model_versions(db, user_id):
    row = db.execute('''SELECT llm_job_version AS model_settings, embedding_job_version AS embedding_settings
        FROM avatar_model_sources WHERE user_id=?''', (user_id,)).fetchone()
    return dict(row) if row else {}


def validate_versions(db,user_id,scope):
    recorded = scope.get('versions', {})
    current = _model_versions(db, user_id)
    for key in ('model_settings', 'embedding_settings'):
        if recorded.get(key) and current.get(key) != recorded[key]:
            raise HTTPException(409,'排队期间模型配置已改变，请重新发起请求')


def validate_authorization(db,job=None,*,lock=False):
    job=job or current_generation.get()
    if not job:return
    if not isinstance(job,dict):job=dict(job)
    uid=job['user_id'];scope=json.loads(job['authorization'])
    if not db.execute("SELECT 1 FROM users WHERE id=? AND account_status='active'",(uid,)).fetchone():
        raise HTTPException(403,'账户已停用，未继续执行或保存回答')
    query="""SELECT 1 FROM chat_generation_jobs WHERE task_id=? AND user_id=? AND state='running'
        AND (authorization::jsonb->>'claim_token') IS NOT DISTINCT FROM ?"""
    if lock:query+=' FOR UPDATE'
    if not db.execute(query,(job['task_id'],uid,scope.get('claim_token'))).fetchone():
        raise HTTPException(409,'原请求已结束，未继续执行或保存回答')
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
    with chat.service.database.connect() as db:
        validate_authorization(db, job)
        profile = list(db.execute('SELECT id,filename,sha256 FROM attachments WHERE user_id=? AND id=ANY(?::text[])',
                                  (user_id, sorted(profile_ids)))) if include_profile and profile_ids else []
        shared = list(db.execute("""SELECT id,filename,sha256 FROM chat_files WHERE user_id=? AND conversation_id=?
            AND id=ANY(?::text[]) AND referenced=1 AND (expires_at IS NULL OR avatar_utc_time(expires_at)>CURRENT_TIMESTAMP)""",
                                 (user_id, parent_id, sorted(chat_ids)))) if chat_ids else []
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
            path = materials.new(user_id,name) if directory is materials else file_directory.path(user_id,parent_id,name)
            inputs[identifier] = {
                'path':'inputs/'+identifier+'/'+Path(item['filename']).name,
                'scan':lambda maximum, keep, path=path, expected=dict(item).get('sha256'): read(path, expected, maximum, keep),
            }
    return inputs
