"""Bind a private run to its speaker, source permissions and conversation lease."""
import json
import uuid

from fastapi import HTTPException

from avatar.conversation.jobs.pipeline import validate_authorization
from avatar.conversation.loop.runtime_context import turn_context
from avatar.conversation.loop.runtime import prepare_checkpoint, resume_safe
from avatar.conversation.loop import source_repository as sources_repo
from avatar.conversation.loop.repository import ConversationLeaseAuthority, run_access_scope
from avatar.conversation.timestamps import iso_time
from avatar.conversation.loop.store import RunStore
from avatar.knowledge.learning import auto_style_advance
from avatar.skills.policy import require_skills_enabled
from avatar.conversation.pause_state import pending, settle_run_usage, settlement_write
from avatar.knowledge.soul_document import approved_style


STYLE_FIELDS = ('soul', 'soul_version')


def source_snapshot(db, user_id, parent_id, owner, aic):
    identity, parent, files, materials, folders = sources_repo.snapshot(db, user_id, parent_id, owner, aic)
    if not identity or not parent:
        raise HTTPException(409, '原分身或会话已变更，无法继续此任务')
    identity['last_modified_at'] = iso_time(identity['last_modified_at'])
    return {'identity':identity,'files':{r['id']:[r['sha256'],r['description'],r['filename']] for r in files},
            'materials':{r['id']:r['version'] for r in materials},'folders':{r['path']:r['version'] for r in folders},
            'skills':{},
            'tools':sorted({'python'} | {k for k,v in json.loads(parent['tools_config']).items() if v is True})}


def check_sources(db, owner, expected, actual):
    if expected.get('skills'):
        require_skills_enabled()
    prior, current = expected['identity'], actual['identity']
    def stable(identity):
        return {key:value for key,value in identity.items() if key not in STYLE_FIELDS}

    if (stable(prior) != stable(current)
            or not set(expected['tools']).issubset(actual['tools'])
            or any(actual[group].get(key) != value for group in ('files','skills','materials','folders')
                   for key,value in expected[group].items())
            or (prior != current and not auto_style_advance(db,owner,prior['soul'],prior['soul_version'],current['soul']))):
        raise HTTPException(409,'原任务资料、文件或工具授权已改变，不能使用原草稿')


def validate_sources_in(db, user_id, parent_id, binding, sources):
    current = source_snapshot(db,user_id,parent_id,binding['owner'],binding['aic'])
    check_sources(db,binding['owner'],sources,current)
    if not sources_repo.child_visible(db, user_id, binding['session_id'], parent_id):
        raise HTTPException(409,'原分身会话已变更，无法继续此任务')


def source_guard(user_id,parent_id,binding,sources):
    stamp=None
    def check(db, *, full=False):
        nonlocal stamp
        row = sources_repo.source_fence(db, user_id, binding['session_id'], binding['owner'], binding['aic'],
                                        sources['identity']['soul'], parent_id)
        if row is None:
            raise HTTPException(409,'原任务会话或身份已改变')
        current=tuple(row.values())
        if full or current!=stamp:
            validate_sources_in(db,user_id,parent_id,binding,sources)
            stamp=current
    return check


def run_id_for(job, held, request):
    job=dict(job) if job else {}
    return ((json.loads(job['authorization']).get('run_id') if job else None)
            or (held or {}).get('run_id') or ((held or {}).get('snapshot') or {}).get('task_id')
            or (held or {}).get('snapshot',{}).get('agent_pause_id') or (job or {}).get('task_id')
            or request.request_id or uuid.uuid4().hex)


def inspect(chat, user_id, parent_id, run_id, job):
    with chat.service.database.read(run_access_scope(chat.service.database, user_id), repeatable_read=True) as db:
        validate_authorization(db,job)
        return RunStore.inspect_in(db,user_id,'chat',parent_id,run_id)


def restore(chat, user, request, parent, state):
    binding = state['binding']
    with chat.service.database.read(run_access_scope(chat.service.database, user['id']), repeatable_read=True) as db:
        validate_sources_in(db,user['id'],parent['id'],binding,state['sources'])
        session = sources_repo.restore_session(db, binding['session_id'], user['id'])
    overview,context = chat.context(user,request,{'user_id':binding['owner'],'aic':binding['aic']},private_access=True,run_parent=parent['id'])
    overview['_parent_id'] = parent['id']
    overview['_target'] = {'aic':binding['aic'],'name':overview['agent']['profile'].get('avatar_name','我的分身')}
    return overview,context,dict(session),None


def attach(chat, user, original, parent, session, overview, context, job, held, run_id, lease, previous):
    owner = overview['agent']
    binding = {'session_id':session['id'],'owner':owner['user_id'],'aic':owner['aic']}
    model = owner.get('model_config') or context[0]
    binding.update(provider=model.get('provider'),model=model.get('model'))
    sources = overview['_run_sources']
    automatic = bool(job and json.loads(job['authorization']).get('resume_run'))
    if previous:
        with chat.service.database.read(run_access_scope(chat.service.database, user['id']), repeatable_read=True) as db:
            read = RunStore.archive_reader_in(db,user['id'],'chat',parent['id'],run_id)
            if not resume_safe(previous, initial=True, automatic=automatic, read_batch=read):
                raise HTTPException(409,'上次操作结果未确认，请核对已有结果后结束任务')
    prior = None
    if held and held.get('sources'):
        if any(held[key]!=binding[key] for key in ('owner','aic','session_id')):
            raise HTTPException(409,'原暂停任务的发言人或会话已改变')
        prior = held['sources']
    if previous and previous.get('binding'):
        old = previous['binding']
        if any(old[key]!=binding[key] for key in ('owner','aic','session_id')):
            raise HTTPException(409,'原任务发言人或会话已改变')
        prior = previous['sources']
    if prior:
        with chat.service.database.read(run_access_scope(chat.service.database, user['id']), repeatable_read=True) as db:
            if held and held.get('sources') and held['sources'] != prior:
                check_sources(db,binding['owner'],held['sources'],sources)
            check_sources(db,binding['owner'],prior,sources)
            old_style = prior['identity']['soul']
            if old_style != sources['identity']['soul']:
                prefix, raw = context[2].split('\n',1)
                background = json.loads(raw)
                if 'approved_soul_style' in background:
                    if old_style:
                        background['approved_soul_style'] = approved_style(db,binding['owner'],build_id=old_style)
                    else:
                        background.pop('approved_soul_style')
                    context = (context[0],context[1],prefix+'\n'+json.dumps(background,ensure_ascii=False),context[3])
                sources = {**sources,'identity':prior['identity']}
    check=source_guard(user['id'],parent['id'],binding,sources)
    def validate(db):
        validate_authorization(db,job)
        if not sources_repo.lease_active(db, parent['id'], user['id'], lease):
            raise HTTPException(409,'原任务已停止')
        if not (job and job.get('_source_guard')):
            check(db)
    stream_scope = ConversationLeaseAuthority(binding['owner'], parent['id'], user['id'], lease)
    store = RunStore(chat.service.database,user['id'],'chat',parent['id'],run_id,uuid.uuid4().hex,validate,
                     stream_scope=stream_scope)
    state = store.acquire(expected=previous)
    state = prepare_checkpoint(store, state, fields={'binding':binding,'sources':sources}, automatic=automatic)
    config = dict(context[0])
    config.update(_run_store=store,_run_input_id=(job or {}).get('task_id') or original.request_id or original.agent_pause_id or run_id,
                  _run_supplement=original.message.strip() if original.agent_control=='continue' else '',
                  _resume_sandbox=bool(state.get('sandbox')))
    turn_context(config).checkpoint = state
    overview['_run_store'] = store
    overview['_source_guard'] = check
    if job:
        job['_source_guard'] = check
    return (config,*context[1:])


def discard_unpaused(store, lease):
    with settlement_write(store.database, store.owner, store.scope_id, store.run_id) as db:
        row = sources_repo.lease_timestamp(db, store.scope_id, store.owner)
        task=pending(db,store.owner,store.scope_id)
        if row and float(row['lease_until'])==lease and (task or {}).get('run_id')!=store.run_id:
            settle_run_usage(db,store.owner,store.scope_id,store.run_id)
            store.clear_in(db,store.owner,'chat',store.scope_id,store.run_id)
