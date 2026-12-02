"""Personal WIT task ownership survives restarts and protects all controls."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from wit.acps.aip import AipContext
from wit.acps.aip.direct import DirectRpcError
from wit_acps_task_runtime import TaskReply, TaskRuntime, TaskStore

from avatar.protocols.tasks.personal_runner import PersonalTaskRunnerComponent


def command(op, **extra):
    return {'id':uuid4().hex, 'type':'task-command', 'senderRole':'leader', 'senderId':'leader',
            'sentAt':'2026-01-02T03:04:05Z', 'sessionId':'session', 'taskId':'task',
            'mentions':['local'], 'command':op, 'dataItems':[{'type':'text','text':'hello'}] if op in ('start','continue') else [],
            **extra}


def test_persistent_owner_and_original_peer(tmp_path):
    async def run():
        service = SimpleNamespace(question=lambda items, skills, selected: 'hello',
                                  approved_skills=lambda target, selected: [])
        runner = PersonalTaskRunnerComponent(service,'owner','local')
        context = AipContext('local','leader',None)
        async def answer(request):
            assert request.leader_aic == 'leader'
            return TaskReply(products=[{'id':'product','dataItems':[{'type':'text','text':'hello'}]}])
        async def ready(runtime):
            while runtime.workers:
                await asyncio.sleep(.01)
        start = command('start')
        for iteration in range(2):
            store = TaskStore(tmp_path/'tasks')
            runtime = TaskRuntime(store, runner=answer)
            runner.bind(runtime)
            try:
                if iteration == 0:
                    accepted = await runner.execute(start,context,{}, {'visitor_id':'first'})
                    assert accepted['status']['state']=='accepted'
                    await ready(runtime)
                assert (await runner.execute(start,context,{}, {'visitor_id':'first'}))['status']['state']=='accepted'
                for op in ('get','start','continue','cancel','complete'):
                    with pytest.raises(DirectRpcError) as forbidden:
                        await runner.execute(command(op),context,{}, {'visitor_id':'other'})
                    assert forbidden.value.error['code'] == -32009
                assert (await runner.execute(command('get'),context,{}, {'visitor_id':'first'}))['status']['state']=='awaiting-completion'
            finally:
                await runtime.close()
                store.close()
    asyncio.run(run())


def test_personal_lease_billing_poll_and_cleanup(context, tmp_path, monkeypatch):
    from avatar.core.db import now
    from avatar.protocols.tasks.personal import PersonalTaskService
    from fastapi import HTTPException

    app, client, _ = context
    owner = client.get('/api/auth/me').json()['user']['id']
    service = PersonalTaskService(app.state.chat, app.state.settings)
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status)
                    VALUES(?, 'local','{}','{}',?,?,?,'active')""", (owner,now(),now(),now()))
    output = {'id':str(uuid4()), 'filename':'result.html', 'data':b'<!doctype html><html>report</html>'}
    model = {'provider':'openai','model':'test','_direct_chat':True,'_generated_files':[output]}
    overview = {'agent':{'profile':{'avatar_name':'测试分身'}, 'user_id':owner, 'model_config':model, 'last_modified_at':now()}}
    monkeypatch.setattr(service.chat, 'context', lambda *args, **kwargs: (overview,(model,None,'test',[])))
    async def prepare(model, *_):
        return model
    monkeypatch.setattr(service.chat, 'prepare_direct', prepare)
    issued = asyncio.Event()
    unblock = asyncio.Event()
    async def generate(*args):
        issued.set()
        await unblock.wait()
        return SimpleNamespace(text='报告', usage={'total_tokens':7})
    monkeypatch.setattr(service.chat.model_client, 'generate', generate)

    async def run():
        wire = AipContext('local', 'leader', None)
        principal = {'visitor_id':'first'}
        runner = PersonalTaskRunnerComponent(service,owner,'local')
        store = TaskStore(tmp_path/'tasks')
        runtime = TaskRuntime(store, runner=runner.run)
        runner.bind(runtime)
        target = service.target(owner,'local')
        async def send(op, **kw):
            return await runner.execute(command(op, **kw),wire,target,principal)
        try:
            assert (await send('start'))['status']['state']=='accepted'
            await asyncio.wait_for(issued.wait(), 4)
            progress = await send('get')
            assert progress['status']['state']=='working' and progress['status']['dataItems']
            with service.database.connect() as db:
                session = db.execute("SELECT id,lease_until FROM chat_conversations WHERE user_id=? AND platform='town-public'", (owner,)).fetchone()
                assert session['lease_until'] > 0
            unblock.set()
            await asyncio.gather(*runtime.workers.values())
            result = await service.present({'command':'get'}, await send('get'))
            assert result['status']['state']=='awaiting-completion', result['status']
            text, file = result['products'][0]['dataItems']
            assert 'report</html>' in text['text']
            row, token, identifier = file['uri'].split('/')[-3:]
            stream, _ = service.files.download(int(row), token, identifier)
            with stream:
                assert stream.read() == output['data']
            with service.database.connect() as db:
                bill = db.execute('SELECT user_id,caller_id FROM model_calls WHERE conversation_id=?',(session['id'],)).fetchone()
                assert (bill['user_id'],bill['caller_id'])==(owner,'visitor:first')
            issued.clear()
            unblock.clear()
            assert (await send('continue'))['status']['state']=='working'
            await asyncio.wait_for(issued.wait(), 4)
            assert (await send('cancel'))['status']['state']=='canceled'
            with service.database.connect() as db:
                assert db.execute('SELECT lease_until FROM chat_conversations WHERE id=?',(session['id'],)).fetchone()[0] == 0
                assert db.execute('SELECT count(*) FROM town_visitor_requests WHERE owner_id=?', (owner,)).fetchone()[0] == 2
                assert db.execute("SELECT count(*) FROM agent_loop_runs WHERE owner=? AND scope='protocol'",(owner,)).fetchone()[0] == 0
            assert not service.files.folder(int(row), token).exists()
            with pytest.raises(HTTPException):
                service.files.download(int(row), token, identifier)
        finally:
            await runtime.close()
            await runner.teardown(None)
            store.close()
    asyncio.run(run())


def test_restart_reclaims_interrupted_domain_resources(context, tmp_path):
    from avatar.core.db import dump, now
    from avatar.protocols.tasks.personal import PersonalTaskService
    from avatar.protocols.tasks.personal_workspace import resource_scope
    from wit_acps_task_runtime.runtime import task_key

    app, client, _ = context
    owner = client.get('/api/auth/me').json()['user']['id']
    service = PersonalTaskService(app.state.chat, app.state.settings)
    identity = ['public','visitor']
    wire = AipContext('local','leader',None)
    start = command('start')
    key = task_key(start, wire)
    timestamp = now()
    lease = 100.5
    scope = resource_scope(key, identity)
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at,lease_until)
            VALUES('conversation',?,'acps','local','visitor:visitor','town-public','test',?,?,?)""", (owner,timestamp,timestamp,lease))
        db.execute('INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document,deadline) VALUES(?,?,?,?,?,?,?,?)',
                   (*scope, start['id'], dump({'_wit':{'lease':['conversation',lease]}, 'sentAt':timestamp}), lease))
    root = tmp_path/'tasks'
    store = TaskStore(root)
    with store.transaction():
        store.put('personal-owner',key,identity)
        store.put('personal-resources',key,identity)
        store.put('task',key,dict(id='writer',taskId='task',sessionId='session',status={'state':'working'},
                                  sentAt=timestamp,statusHistory=[],commandHistory=[start],products=[]))
    store.close()
    async def reboot():
        store = TaskStore(root)
        runtime = TaskRuntime(store)
        runner = PersonalTaskRunnerComponent(service,owner,'local')
        runner.bind(runtime)
        try:
            await runner.recover()
            assert store.get('task',key)['status']['state']=='failed'
            assert store.get('personal-owner',key) == identity
            assert store.get('personal-resources',key) is None
            with service.database.connect() as db:
                assert db.execute("SELECT lease_until FROM chat_conversations WHERE id='conversation'").fetchone()[0] == 0
                assert not db.execute('SELECT 1 FROM avatar_aip_tasks WHERE command_id=?',(start['id'],)).fetchone()
        finally:
            await runtime.close()
            store.close()
    asyncio.run(reboot())


@pytest.mark.parametrize('enabled', [False, True])
def test_town_http_uses_pg_with_either_personal_listener_setting(context, monkeypatch, enabled):
    from dataclasses import replace

    import httpx

    from avatar.core.db import now
    from avatar.protocols.tasks.personal import PersonalTaskService

    app, client, _ = context
    owner = client.get('/api/auth/me').json()['user']['id']
    settings = replace(app.state.settings, entity_aip_enabled=enabled, town_public_enabled=True)
    monkeypatch.setattr(app.state, 'settings', settings)
    personal = app.state.personal_aip
    service = PersonalTaskService(app.state.chat, settings)
    monkeypatch.setattr(personal, 'tasks', service)
    if enabled:
        monkeypatch.setitem(personal.instances, owner, ('local', object(), object(), 'https://example.test/aip'))
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status)
                    VALUES(?,'local','{}','{}',?,?,?,'active')""", (owner,now(),now(),now()))
    async def answer(target, wire, session, *, principal, commit, **kwargs):
        assert principal['anonymous'] and wire.peer_aic == 'town-http'
        with service.database.connect(write=True, account_scope=owner) as db:
            commit(db, 'HTTP 公开问答')
    monkeypatch.setattr(service, 'answer', answer)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=settings.oidc_public_url) as browser:
            for op, state in [('start','awaiting-completion'),('get','awaiting-completion'),('complete','completed')]:
                body = {'command_id':op, 'task_id':'same-task', 'session_id':'same-session', 'operation':op}
                if op=='start':
                    body['message'] = '公开问题'
                response = await browser.post('/api/town/avatars/local/tasks', json=body)
                assert response.status_code == 200, response.text
                assert response.json()['status']['state'] == state
            assert browser.cookies.get('avatar_visitor')
        with service.database.connect() as db:
            row = db.execute('SELECT peer_aic,document FROM avatar_aip_tasks WHERE task_id=?',('same-task',)).fetchone()
            assert row['peer_aic'].startswith('town-http#guest:') and '_wit' not in row['document']
    asyncio.run(run())
