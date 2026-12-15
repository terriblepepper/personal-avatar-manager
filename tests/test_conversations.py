"""持久聊天任务、会话生命周期与浏览器重连。"""
import asyncio
import json
import pytest
from fastapi import HTTPException
from avatar.core.database_access import account_database_access
from avatar.conversation.schemas import ChatRequest
from avatar.conversation.message_repository import insert_message
from tests.support import current_user_id, saved_file, upload_profile


# Persistent generation identity and lifecycle; no external model requests

@pytest.fixture
def jobs(context):
    from avatar.conversation.jobs.store import GenerationStore
    app,user,other=context
    owner=current_user_id(user)
    stranger=current_user_id(other)
    cid=user.post('/api/conversations',json={'channel':'assistant','title':'durable jobs'}).json()['id']
    with account_database_access(owner):
        yield GenerationStore(app.state.database),{'id':owner},stranger,cid


def request(cid,rid,text='hello'):
    return ChatRequest(conversation_id=cid,request_id=rid,message=text,personal=True)


def test_stream_reports_writer_conflict_as_409_and_releases_lease(monkeypatch, caplog):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from avatar.conversation import chat_stream
    from avatar.conversation.loop.store import RunConflict

    session = {'id':'chat','user_id':'owner','platform':'fixture','channel':'avatar','tools_config':'{}'}
    context = ({}, 'key', '', [])
    overview = {'agent':{'user_id':'owner'}}
    released = []
    monkeypatch.setattr(chat_stream.pauses, 'checked', lambda *_: None)

    async def dispatch(*_):
        return overview, context, session, None

    async def prepare(*_):
        return context

    async def model_stream(*_, **__):
        yield {'type':'delta','text':'尚未提交'}
        raise RunConflict('任务已结束或已由其他执行者接管')

    chat = SimpleNamespace(
        session=lambda *_, **__: session, locks={}, dispatch=dispatch, prepare=prepare,
        service=SimpleNamespace(database=SimpleNamespace(read=lambda *_: nullcontext())),
        memory=SimpleNamespace(acquire=lambda *_, **__: 42,
                               release=lambda cid, lease, *, owner: released.append((cid, lease, owner))),
        rag=SimpleNamespace(stream=model_stream),
    )

    async def run():
        payload = ChatRequest(channel='avatar', conversation_id='chat', message='继续')
        return [event async for event in chat_stream.stream_chat(chat, {'id':'owner'}, payload)]

    events = asyncio.run(run())
    assert {'type':'delta','text':'尚未提交'} in events
    assert events[-1] == {'type':'error','code':409,'message':'任务已结束或已由其他执行者接管'}
    assert not any(event['type']=='done' for event in events)
    assert released == [('chat', 42, 'owner')]
    assert not any(record.name==chat_stream.__name__ and record.levelname=='WARNING' for record in caplog.records)


def test_request_identity_survives_later_turns(jobs):
    store,user,_,cid=jobs
    a=store.submit(user,request(cid,'A'))
    store.finish(user['id'],'A','succeeded',{'reply':'first'})
    store.submit(user,request(cid,'B'))
    store.finish(user['id'],'B','succeeded',{'reply':'second'})
    assert store.submit(user,request(cid,'A'))['task_id']==a['task_id']
    assert store.get(user['id'],'A')['reply']=='first'
    assert store.latest(user['id'],cid)['request_id']=='B'


def test_same_identity_cannot_change_payload(jobs):
    store,user,_,cid=jobs
    store.submit(user,request(cid,'same'))
    assert store.submit(user,request(cid,'same'))['accepted']
    with pytest.raises(HTTPException) as error:
        store.submit(user,request(cid,'same','changed'))
    assert error.value.status_code==409


def test_busy_and_cross_account_boundaries(jobs):
    store,user,stranger,cid=jobs
    store.submit(user,request(cid,'one'))
    with pytest.raises(HTTPException) as error:store.submit(user,request(cid,'two'))
    assert error.value.status_code==409
    with account_database_access(stranger):
        assert store.get(stranger,'one') is None
        assert store.latest(stranger,cid) is None
        with pytest.raises(HTTPException) as error:store.submit({'id':stranger},request(cid,'foreign'))
        assert error.value.status_code==404


def test_restart_marks_started_job_indeterminate_and_unlocks_session(jobs):
    store,user,_,cid=jobs
    store.submit(user,request(cid,'started'));store.claim()
    store.recover()
    assert store.get(user['id'],'started')['state']=='indeterminate'
    assert store.submit(user,request(cid,'next'))['accepted']
    assert store.submit(user,request(cid,'started'))['accepted']
    assert [row['request_id'] for row in store.claim(10)]==['next']


def test_cancelled_generation_cannot_be_overwritten_by_late_result(jobs):
    store,user,_,cid=jobs
    store.submit(user,request(cid,'cancel'));store.claim()
    assert store.finish(user['id'],'cancel','cancelled',error='用户已取消')
    assert not store.finish(user['id'],'cancel','succeeded',{'reply':'late'})
    assert store.get(user['id'],'cancel')['state']=='cancelled'


def test_restart_releases_generation_lease(jobs):
    import time
    store,user,_,cid=jobs
    store.submit(user,request(cid,'lease'));store.claim()
    with store.database.connect(write=True) as db:
        db.execute('UPDATE chat_conversations SET lease_until=to_timestamp(?) WHERE id=?',(time.time()+1000,cid))
    store.recover()
    with store.database.connect() as db:
        assert db.execute('SELECT extract(epoch FROM lease_until) FROM chat_conversations WHERE id=?',(cid,)).fetchone()[0]==0


def test_history_commit_finishes_job_and_rejects_late_save(context):
    from avatar.conversation.jobs.store import GenerationStore
    from avatar.conversation.jobs.pipeline import generation_scope
    app,client,_=context;user=client.get('/api/auth/me').json()['user']
    cid=client.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    store=GenerationStore(app.state.database);body=request(cid,'atomic')
    with account_database_access(user['id']):
        store.submit(user,body);job=store.claim()[0]
        overview={'agent':None}
        with generation_scope(job):app.state.chat.save(user,body,overview,'saved')
        assert store.get(user['id'],'atomic')['done']
        with pytest.raises(HTTPException),generation_scope(job):app.state.chat.save(user,body,overview,'late')
    with app.state.database.connect() as db:
        assert db.execute('SELECT count(*) FROM chat_messages WHERE user_id=? AND conversation_id=?',
                          (user['id'],cid)).fetchone()[0] == 2



def test_messages_are_physically_isolated_by_account(context):
    from psycopg.errors import ForeignKeyViolation

    app, first, second = context
    users = [client.get('/api/auth/me').json()['user'] for client in (first, second)]
    conversations = [client.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
                     for client in (first, second)]
    for user, cid in zip(users, conversations):
        with account_database_access(user['id']):
            app.state.chat.save(user, request(cid, 'isolation', cid), {'agent': None}, 'saved')

    database = app.state.database
    with database.connect() as db:
        assert db.execute("""SELECT count(*) FROM pg_inherits
            WHERE inhparent='chat_messages'::regclass""").fetchone()[0] == 32
        for user, cid in zip(users, conversations):
            rows = db.execute("""SELECT user_id,conversation_id,content FROM chat_messages
                WHERE user_id=? AND conversation_id=? ORDER BY id""",(user['id'],cid)).fetchall()
            assert [tuple(row) for row in rows] == [(user['id'], cid, cid), (user['id'], cid, 'saved')]
    assert second.get(f'/api/chat?channel=assistant&conversation_id={conversations[0]}').status_code == 404
    with pytest.raises(ForeignKeyViolation), database.connect(write=True) as db:
        insert_message(db, users[0]['id'], conversation_id=conversations[1], channel='assistant',
                       role='user', content='foreign', created_at='2026-12-07T00:00:00+00:00')


def test_clear_forgets_job_content_and_does_not_resurrect_it(context,jobs):
    store,user,_,cid=jobs
    store.submit(user,request(cid,'forgotten'));store.finish(user['id'],'forgotten','succeeded',{'reply':'private'})
    context[0].state.chat.memory.remove(cid, clear=True, owner=user['id'])
    assert store.latest(user['id'],cid) is None
    assert store.get(user['id'],'forgotten')['state']=='cancelled'
    assert 'private' not in str(store.get(user['id'],'forgotten'))


@pytest.mark.parametrize('activation', ['explicit', 'session'])
def test_queued_generation_ignores_paused_skills(context, jobs, previously_installed_skill, activation):
    from avatar.conversation.jobs.pipeline import generation_scope

    app, _, _ = context
    store, user, _, cid = jobs
    skills = app.state.chat.skills
    message = '$archived-skill'
    if activation == 'session':
        with store.database.connect(write=True) as db:
            db.execute('INSERT INTO chat_session_skills(user_id,conversation_id,skill_id,authorized) VALUES(?,?,?,TRUE)',
                       (user['id'], cid, previously_installed_skill))
        message = '继续'
    store.submit(user, request(cid, 'scoped', message))
    job = store.claim()[0]
    assert json.loads(job['authorization'])['skills'] == {}
    with generation_scope(job), store.database.connect() as db:
        assert skills.context(user['id'], message, db)[0] == []


def test_changed_configuration_fails_without_calling_model(context,jobs):
    import asyncio
    from avatar.conversation.jobs.runner import GenerationRunner
    app,_,_=context;store,user,_,cid=jobs
    store.submit(user,request(cid,'config-changed'))
    with store.database.connect(write=True) as db:
        db.execute("INSERT INTO account_model_settings(user_id,kind,config,updated_at) VALUES(?,'llm',?,now()) ON CONFLICT(user_id,kind) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at",(user['id'],'{"model":"changed"}'))
    class Chat:
        async def stream(self,*args):
            raise AssertionError('Changed configuration must not invoke model')
            yield
    asyncio.run(GenerationRunner(Chat(),store.database).run_claim(store.claim()[0]))
    saved=store.get(user['id'],'config-changed')
    assert saved['state']=='failed' and '模型配置已改变' in saved['error']


@pytest.mark.parametrize('custom', [False, True])
def test_platform_model_change_revalidates_queued_and_paused_runs(provisioned_context, custom):
    from avatar.conversation.jobs.pipeline import capture_authorization, validate_versions
    from avatar.conversation.loop.personal import source_guard, source_snapshot
    from avatar.core.db import dump
    from avatar.protocols.tasks.personal_turns import source_revision

    app, client, admin = provisioned_context
    overview = client.get('/api/me').json()
    owner, aic = overview['agent']['user_id'], overview['agent']['aic']
    cid = client.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    binding = {'owner': owner, 'aic': aic, 'session_id': cid}
    default = {'provider': 'custom', 'api_format': 'openai', 'base_url': 'https://models.example/v1',
               'model': 'default-chat', 'encrypted_key': app.state.service.vault.encrypt('fixture-key')}
    with app.state.database.connect(write=True) as db:
        if not custom:
            db.execute('DELETE FROM account_model_settings WHERE user_id=?', (owner,))
        db.execute("INSERT INTO platform_model_defaults(kind,config,updated_at,is_complete) VALUES('llm',?,now(),TRUE)", (dump(default),))
        db.execute("INSERT INTO platform_model_defaults(kind,config,updated_at,is_complete) VALUES('embedding',?,now(),TRUE)",
                   (dump({**default, 'model': 'default-embedding', 'dimensions': 64}),))
        versions = capture_authorization(db, owner, request(cid, 'pending'))
        sources = source_snapshot(db, owner, cid, owner, aic)
        guard = source_guard(owner, cid, binding, sources)
        guard(db)
        protocol_revision = source_revision(db, owner, aic)

    effort = client.get(f'/api/conversations/{cid}/reasoning-effort').json()
    expected_model = 'test-model' if custom else 'default-chat'
    assert effort['model'] == expected_model
    assert bool(effort['levels']) is not custom
    detail = admin.get(f'/api/admin/agents/{owner}/detail').json()['model_config']
    listed = admin.get('/api/admin/records/agents').json()['items'][0]['model_config']
    assert detail == listed
    assert listed['model'] == expected_model
    assert ('base_url' in listed) is custom
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE platform_model_defaults SET config=?,updated_at=clock_timestamp(),version=version+1 WHERE kind='embedding'",
                   (dump({**default, 'model': 'updated-embedding', 'dimensions': 64}),))
        assert (protocol_revision == source_revision(db, owner, aic)) is custom
        if custom:
            validate_versions(db, owner, versions)
            guard(db)
        else:
            with pytest.raises(HTTPException, match='排队期间模型配置已改变'):
                validate_versions(db, owner, versions)
            with pytest.raises(HTTPException, match='原任务资料、文件或工具授权已改变'):
                guard(db)


def test_real_runtime_releases_session_before_title_work(context,monkeypatch):
    import asyncio
    from avatar.conversation.jobs.runner import GenerationRunner
    from avatar.conversation.jobs.store import GenerationStore
    app,client,_=context;user=client.get('/api/auth/me').json()['user']
    cid=client.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    store=GenerationStore(app.state.database)
    with account_database_access(user['id']):
        store.submit(user,request(cid,'real'))
    observed=[]
    async def title(chat,uid,conversation_id,*args):
        with store.database.connect() as db:
            observed.append(db.execute('SELECT extract(epoch FROM lease_until) FROM chat_conversations WHERE id=?',(conversation_id,)).fetchone()[0])
        assert store.get(uid,'real')['done']
    monkeypatch.setattr('avatar.conversation.jobs.runner.generate_title',title)
    async def check():
        runner=GenerationRunner(app.state.runtime,app.state.database)
        await runner.run_claim(store.claim()[0])
    asyncio.run(check())
    assert observed==[0]
    with account_database_access(user['id']):
        assert store.get(user['id'],'real')['done']


@pytest.mark.parametrize('cleanup_failure',[False,True])
@pytest.mark.parametrize('corrupt_snapshot',[False,True])
def test_bad_job_does_not_stop_generation_runner(context,cleanup_failure,corrupt_snapshot):
    import asyncio
    from contextlib import suppress
    from avatar.conversation.jobs.store import GenerationStore
    from avatar.conversation.jobs.runner import GenerationRunner
    app,user,_=context;uid=current_user_id(user);store=GenerationStore(app.state.database)
    bad=user.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    good=user.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    with account_database_access(uid):
        store.submit({'id':uid},request(bad,'bad'));store.submit({'id':uid},request(good,'good'))
    with app.state.database.connect(write=True) as db:db.execute("UPDATE chat_generation_jobs SET payload='{}' WHERE request_id='bad'")
    if corrupt_snapshot:
        with app.state.database.connect(write=True) as db:db.execute("UPDATE chat_generation_jobs SET snapshot='invalid' WHERE request_id='bad'")
    calls=[]
    class Chat:
        async def stream(self,actor,body):
            calls.append(body.request_id)
            yield {'type':'done','reply':'completed'}
    async def check():
        runner=GenerationRunner(Chat(),app.state.database)
        if cleanup_failure:
            finish=runner.store.finish
            def unavailable(uid,rid,*args,**kwargs):
                if rid=='bad':raise RuntimeError('temporary persistence failure')
                return finish(uid,rid,*args,**kwargs)
            runner.store.finish=unavailable
        worker=asyncio.create_task(runner.run())
        try:
            for _ in range(100):
                with app.state.database.connect() as db:bad_state=db.execute("SELECT state FROM chat_generation_jobs WHERE request_id='bad'").fetchone()[0]
                if store.get(uid,'good')['done'] and bad_state!='running':break
                await asyncio.sleep(.02)
            assert store.get(uid,'bad')['state']==('indeterminate' if cleanup_failure else 'failed')
            assert store.get(uid,'good')['reply']=='completed'
            assert not worker.done()
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):await worker
    with account_database_access(uid):
        asyncio.run(check())
    assert calls==['good']


@pytest.mark.parametrize(('revocation', 'status', 'reason'), [
    ('account', 403, '账户已停用'),
    ('cancelled', 409, '原请求已结束'),
    ('paused_skill', 403, '因安全问题暂时停止分身技能的使用'),
])
def test_revoked_generation_cannot_commit_history(context, jobs, revocation, status, reason):
    from avatar.conversation.jobs.pipeline import generation_scope

    app, _, _ = context
    store, user, _, cid = jobs
    body = request(cid, 'revoke')
    store.submit(user, body)
    job = store.claim(leased=True)[0]
    if revocation == 'cancelled':
        assert store.finish(user['id'], 'revoke', 'cancelled')
    else:
        with store.database.connect(write=True) as db:
            if revocation == 'account':
                db.execute("UPDATE users SET account_status='disabled' WHERE id=?", (user['id'],))
            else:
                scope = json.loads(job['authorization'])
                scope['skills'] = {'archived-skill-id': 'previous-revision'}
                job['authorization'] = json.dumps(scope)
                db.execute('UPDATE chat_generation_jobs SET "authorization"=? WHERE task_id=?',
                           (job['authorization'], job['task_id']))
    with pytest.raises(HTTPException) as error, generation_scope(job):
        app.state.chat.save(user, body, {'agent': None}, 'late')
    assert error.value.status_code == status and reason in error.value.detail
    with store.database.connect() as db:
        assert db.execute('SELECT count(*) FROM chat_messages WHERE user_id=? AND conversation_id=?',
                          (user['id'],cid)).fetchone()[0] == 0


def test_revoked_account_cannot_start_model_request(jobs,monkeypatch):
    import asyncio
    from avatar.models.client import ModelClient
    from avatar.conversation.jobs.pipeline import generation_scope
    store,user,_,cid=jobs;store.submit(user,request(cid,'model-guard'));job=store.claim()[0]
    with store.database.connect(write=True) as db:db.execute("UPDATE users SET account_status='disabled' WHERE id=?",(user['id'],))
    client=ModelClient()
    async def forbidden(*args):raise AssertionError('Revoked account reached model transport')
    monkeypatch.setattr(client,'_generate',forbidden)
    with pytest.raises(HTTPException),generation_scope(job,database=store.database):
        asyncio.run(client.generate({},'key','system',[],'hello'))


def test_success_commit_releases_lease_before_generator_closes(context,jobs):
    import time
    from avatar.conversation.jobs.pipeline import generation_scope
    app,_,_=context;store,user,_,cid=jobs;body=request(cid,'commit-lease')
    store.submit(user,body);job=store.claim()[0]
    with store.database.connect(write=True) as db:db.execute('UPDATE chat_conversations SET lease_until=to_timestamp(?) WHERE id=?',(time.time()+480,cid))
    with generation_scope(job):app.state.chat.save(user,body,{'agent':None},'complete')
    with store.database.connect() as db:assert db.execute('SELECT extract(epoch FROM lease_until) FROM chat_conversations WHERE id=?',(cid,)).fetchone()[0]==0


def test_sandbox_zip_upload_stays_in_the_authorized_chat(context, tmp_path, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    app, client, other = context
    cid = client.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    path = f'/api/conversations/{cid}/files'
    content = BytesIO()
    with ZipFile(content, 'w') as archive:
        archive.writestr('numbers.csv', 'name,value\na,3')
    body = content.getvalue()
    uploaded = client.post(path, files={'file': ('numbers.zip', body)})
    assert uploaded.status_code == 201, uploaded.text
    result = uploaded.json()
    item = next(row for row in result['items'] if row['id'] == result['file_id'])
    assert item['content_type'] == 'application/zip'
    with app.state.database.connect() as db:
        stored = db.execute('SELECT extraction_status,extracted_text FROM chat_files WHERE id=?', (item['id'],)).fetchone()
    assert stored['extraction_status'] == 'metadata_only' and stored['extracted_text'] == ''
    assert client.get(item['download_url']).content == body
    assert other.get(item['download_url']).status_code in (403, 404)
    assert client.post(path, files={'file': ('invalid.zip', b'no archive')}).status_code == 415
    assert upload_profile(client, 'numbers.zip', body).status_code == 415

    from pathlib import Path
    from uuid import uuid4
    from avatar.sandbox.limits import validate_exported_files

    sandbox_code = Path(__file__).resolve().parents[1] / 'sandbox'
    monkeypatch.syspath_prepend(str(sandbox_code))
    import runner
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, 'capacity', lambda: 1024**2)
    output = tmp_path / 'outputs'
    output.mkdir()
    (output / 'result.zip').write_bytes(body)
    (output / '.fuse_hidden0000002a00000009').write_bytes(b'temporary')
    (output / '.fuse_hidden-note.txt').write_text('keep')
    listing = runner.exports()
    assert {name for name, *_ in listing} == {'result.zip','.fuse_hidden-note.txt'}
    artifacts = validate_exported_files([(name, (output / name).read_bytes()) for name, *_ in listing], 1024**2)
    with pytest.raises(ValueError, match='ZIP'):
        validate_exported_files([('result.zip', b'invalid')], 1024**2)
    for entry in artifacts:
        entry['id'] = str(uuid4())
    owner = current_user_id(client)
    with app.state.database.connect(write=True, account_scope=owner) as db:
        with app.state.chat.chat_files.storing_outputs(db, owner, cid, None, artifacts):
            pass
    result_id = next(entry['id'] for entry in artifacts if entry['filename'] == 'result.zip')
    response = client.get(f'{path}/{result_id}')
    assert response.status_code == 200 and response.headers['content-type'] == 'application/octet-stream'
    assert 'attachment' in response.headers['content-disposition']
    assert next(row for row in client.get(path).json() if row['id'] == result_id)['content_type'] == 'application/zip'
    assert response.content == body and other.get(f'{path}/{result_id}').status_code in (403,404)


def test_sandbox_inputs_cannot_expand_after_submission(context,jobs,monkeypatch):
    import asyncio,json
    from avatar.conversation.jobs.pipeline import generation_scope
    from avatar.sandbox.tool import PythonArguments
    app,client,_=context;store,user,_,cid=jobs;chat=app.state.chat
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE chat_conversations SET tools_config=? WHERE id=?',('{"python":false}',cid))
    original=saved_file(client,'original.txt',b'original')
    store.submit(user,request(cid,'inputs'));job=store.claim()[0]
    late=saved_file(client,'late.txt',b'late')
    captured={}
    async def memory(session,modified,context,*args,**kwargs):return context
    async def skills(uid,context,*args,**kwargs):return context
    async def open_session(owner, run_id):
        class Session:
            async def sync_inputs(self, resources, https_inputs=None):
                captured.update({key: value() if callable(value) else value for key, value in resources.items()})
            async def run_python(self, script, args, *, authorize, on_start):
                authorize()
                on_start()
                return {'status':'success','stdout':'original','files':[]}
            async def aclose(self):
                pass
        return Session()
    monkeypatch.setattr(chat.memory,'prepare',memory)
    monkeypatch.setattr(chat.memory,'needs_compression',lambda *args:False)
    monkeypatch.setattr(chat.skills,'load_context',skills)
    monkeypatch.setattr(chat.sandbox,'open_session',open_session)
    overview={'agent':{'user_id':user['id'],'aic':'aic','last_modified_at':''},'_private_context':True}
    session={'id':cid,'parent_id':None}
    context=({'context_tokens':32768,'max_tokens':16},'key','system\n'+json.dumps({'available_skills':[]}),[])
    async def use_sandbox():
        public=await chat.prepare(user,request(cid,'inputs'),{**overview,'_private_context':False},context,session)
        public_tool=public[0]['_tool_turn'].tools['run_python'].execute
        assert public[0]['_sandbox_https_enabled'] is False
        with pytest.raises(ValueError,match='未授权文件'):
            await public_tool(PythonArguments(code='print(1)', input_file_ids=[original]))
        assert (await public_tool(PythonArguments(code='print(2)')))['status']=='success'
        captured.clear()
        prepared=await chat.prepare(user,request(cid,'inputs'),overview,context,session)
        tool=prepared[0]['_tool_turn'].tools['run_python'].execute
        with pytest.raises(ValueError,match='未授权文件'):
            await tool(PythonArguments(code='print(1)', input_file_ids=[late]))
        assert not captured
        receipt=await tool(PythonArguments(code='print(1)', input_file_ids=[original]))
        assert receipt['status']=='success'
        assert captured['inputs/'+original+'/original.txt']==b'original'
        with store.database.connect(write=True) as db:db.execute('DELETE FROM attachments WHERE id=?',(original,))
        with pytest.raises(HTTPException):prepared[0]['_validate_sandbox']()
    with generation_scope(job):asyncio.run(use_sandbox())


@pytest.mark.parametrize(('disconnect', 'compact'), [(True, True), (False, True), (False, False)])
def test_chat_generation_survives_refresh_and_bounded_queue(context, disconnect, compact):
    from avatar.api.streaming import chat_response
    from avatar.conversation.jobs.runner import GenerationRunner
    from avatar.conversation.schemas import ChatRequest
    app,client,_=context
    actor=client.get('/api/auth/me').json()['user']
    cid=client.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    async def check():
        resume=asyncio.Event()
        class Chat:
            async def stream(self,user,body):
                await resume.wait()
                for _ in range(40):yield {'type':'delta','text':'a'}
                yield {'type':'done','reply':'a'*40}
        runner=GenerationRunner(Chat(),app.state.database)
        worker=asyncio.create_task(runner.run())
        body=ChatRequest(channel='assistant',conversation_id=cid,message='hello',request_id='refresh')
        class Subscription:
            headers = {'x-avatar-stream': 'snapshots'} if compact else {}
            closed = False

            async def is_disconnected(self):
                return self.closed

        subscription = Subscription()
        response=chat_response(subscription,actor,body,app.state.database)
        iterator=response.body_iterator
        try:
            assert 'queued' in await anext(iterator)
            if disconnect:
                subscription.closed = True
                async with asyncio.timeout(6):
                    assert all('event:' not in chunk for chunk in [item async for item in iterator])
            resume.set()
            if not disconnect:
                async with asyncio.timeout(5):
                    tail = [chunk async for chunk in iterator]
                assert any(chunk.startswith('event: done') for chunk in tail)
                assert any(chunk.startswith('event: status') for chunk in tail) is (not compact)
                assert any(chunk.startswith('event: delta') for chunk in tail) is (not compact)
            for _ in range(100):
                saved=runner.store.get(actor['id'],'refresh')
                if saved['done']:break
                await asyncio.sleep(.02)
            assert saved['done'] and saved['reply']=='a'*40
        finally:
            await iterator.aclose()
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
    with account_database_access(actor["id"]):
        asyncio.run(check())


def test_delete_conversation_and_paused_skill_http(context, jobs, previously_installed_skill):
    from avatar.core.db import now
    from avatar.skills.policy import PAUSE_NOTICE

    app, owner, other = context
    _, user, _, cid = jobs
    with app.state.database.connect(write=True) as db:
        insert_message(db, user['id'], conversation_id=cid, channel='assistant',
                       role='user', content='retained until deletion', created_at=now())
        db.execute('INSERT INTO chat_session_skills(user_id,conversation_id,skill_id,authorized) VALUES(?,?,?,TRUE)',
                   (user['id'], cid, previously_installed_skill))
    path = f'/api/conversations/{cid}'
    denied = owner.patch(f'{path}/skills/{previously_installed_skill}', json={'enabled': False})
    assert denied.status_code == 403 and denied.json()['detail'] == PAUSE_NOTICE, denied.text
    with app.state.database.connect() as db:
        assert db.execute('SELECT authorized FROM chat_session_skills WHERE user_id=? AND conversation_id=? AND skill_id=?',
                          (user['id'], cid, previously_installed_skill)).fetchone()[0] == 1
    scope = {'channel': 'assistant', 'personal': 'true'}
    assert other.delete(path, params=scope).status_code == 404
    deleted = owner.delete(path, params=scope)
    assert deleted.status_code == 200 and deleted.json() == {'message': '会话及记忆已删除'}, deleted.text
    with app.state.database.connect() as db:
        assert db.execute('SELECT 1 FROM chat_conversations WHERE id=?', (cid,)).fetchone() is None
        assert db.execute('SELECT 1 FROM chat_messages WHERE user_id=? AND conversation_id=?',
                          (user['id'],cid)).fetchone() is None


def test_chat_stream_compact_and_stop_active_job_http(provisioned_context, monkeypatch):
    import httpx

    from avatar.core.db import now
    from tests.support import MODEL

    app, owner, other = provisioned_context
    created = owner.post('/api/conversations', json={'channel': 'assistant', 'title': 'route stream'})
    assert created.status_code == 201, created.text
    cid = created.json()['id']
    owner_id = current_user_id(owner)
    answer = '测试模型流式回答。'
    summary = '保留原始问题及流式回答。'
    body = {'channel': 'assistant', 'personal': True, 'conversation_id': cid,
            'message': '保存这条问题', 'request_id': 'route-stream'}

    async def exercise():
        entered_model = asyncio.Event()
        cancelled_model = asyncio.Event()
        hold_model = asyncio.Event()
        blocking = False

        async def provider(request):
            payload = json.loads(request.content)
            text = summary if any('你是会话记忆整理器' in item['content'] for item in payload['messages']) else answer
            usage = {'prompt_tokens': 20, 'completion_tokens': 10, 'total_tokens': 30}
            if not payload.get('stream'):
                return httpx.Response(200, json={
                    'choices': [{'message': {'content': text}, 'finish_reason': 'stop'}],
                    'usage': usage,
                })
            if blocking:
                entered_model.set()
                try:
                    await hold_model.wait()
                except asyncio.CancelledError:
                    cancelled_model.set()
                    raise
            frames = [
                {'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': None}]},
                {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': usage},
            ]
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  text=''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames) + 'data: [DONE]\n\n')

        def client(session):
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url=str(session.base_url),
                cookies=dict(session.cookies.items()), headers={'X-CSRF-Token': session.headers['X-CSRF-Token']},
            )

        monkeypatch.setattr(app.state.chat.model_client, 'transport', httpx.MockTransport(provider))
        worker = asyncio.create_task(app.state.generations.run())
        try:
            async with client(owner) as actor, client(other) as stranger, asyncio.timeout(45):
                overview_reads = []
                original_overview = app.state.service.overview

                def overview(account, **kwargs):
                    overview_reads.append(account)
                    return original_overview(account, **kwargs)

                with monkeypatch.context() as initial_request:
                    initial_request.setattr(app.state.service, 'overview', overview)
                    streamed = await actor.post('/api/chat/stream', json=body)
                assert overview_reads == [owner_id]
                assert streamed.status_code == 200, streamed.text
                assert streamed.headers['content-type'].startswith('text/event-stream')
                events = [json.loads(line[6:]) for line in streamed.text.splitlines() if line.startswith('data: ')]
                assert events[0]['type'] == 'snapshot' and events[0]['snapshot']['request_id'] == body['request_id']
                assert events[-1]['type'] == 'done' and events[-1]['reply'] == answer, events
                assert (await actor.get('/api/chat/generations/route-stream')).json()['state'] == 'succeeded'

                model = {'model_config_input': {**MODEL, 'context_tokens': 8192, 'max_tokens': 1024}}
                configured = await actor.put('/api/me/model-settings', json=model)
                assert configured.status_code == 200, configured.text
                # A recent complete turn fills the retained window so an older pair can be summarized.
                recent = '当前完整上下文。' * 430
                with app.state.database.connect(write=True) as db:
                    stamp = db.execute('''SELECT profile_modified_at FROM chat_messages
                        WHERE user_id=? AND conversation_id=? ORDER BY id DESC LIMIT 1''', (owner_id,cid)).fetchone()[0]
                    for role, message in (('user', recent), ('assistant', '保留近期回答。')):
                        insert_message(db, owner_id, conversation_id=cid, channel='assistant', role=role,
                                       content=message, profile_modified_at=stamp, created_at=now())

                compact = f'/api/conversations/{cid}/compact'
                assert (await stranger.get(compact)).status_code == 404
                assert (await stranger.post(compact, json={'focus': '原始问题'})).status_code == 404
                usage = await actor.get(compact)
                assert usage.status_code == 200 and usage.json()['used_tokens'] > 0, usage.text
                compressed = await actor.post(compact, json={'focus': '原始问题'})
                assert compressed.status_code == 200 and compressed.json()['compressed'] is True, compressed.text
                with app.state.database.connect() as db:
                    assert db.execute('SELECT summary FROM chat_conversations WHERE id=?', (cid,)).fetchone()[0] == summary
                    assert [row[0] for row in db.execute(
                        'SELECT content FROM chat_messages WHERE user_id=? AND conversation_id=? ORDER BY id', (owner_id,cid),
                    )] == [body['message'], answer, recent, '保留近期回答。']

                blocking = True
                new = await actor.post('/api/conversations', json={'channel': 'assistant', 'title': 'route stop'})
                assert new.status_code == 201, new.text
                stopped_body = {**body, 'conversation_id': new.json()['id'], 'message': '等待由用户暂停',
                                'request_id': 'route-stop'}
                pending = await actor.post('/api/chat/generations', json=stopped_body)
                assert pending.status_code == 202, pending.text
                await entered_model.wait()
                endpoint = '/api/chat/generations/route-stop'
                assert (await actor.get(endpoint)).json()['state'] == 'running'
                assert (await stranger.post(endpoint + '/stop')).status_code == 404
                stopped = await actor.post(endpoint + '/stop')
                assert stopped.status_code == 200 and stopped.json()['state'] == 'awaiting_input', stopped.text
                assert cancelled_model.is_set()
                assert stopped.json()['result']['agent_pause_id']
                assert (await actor.get(endpoint)).json()['state'] == 'awaiting_input'
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(exercise())



def test_unified_html_and_animation_setting(context):
    app,user,_=context
    created=user.post('/api/conversations',json={'channel':'assistant','title':'drawing-default'})
    assert created.status_code==201,created.text
    cid=created.json()['id']
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE chat_conversations SET tools_config=? WHERE id=?',('{"mermaid":false,"python":false}',cid))
    result=user.get('/api/conversations/'+cid+'/tools')
    assert result.status_code==200,result.text
    def switches(response):
        assert response.status_code == 200, response.text
        return {item['id']: item['enabled'] for item in response.json()['items']}

    assert switches(result) == {'animation': False}
    updated = user.patch('/api/conversations/'+cid+'/tools', json={'tools': {'animation': True}})
    assert switches(updated) == {'animation': True}
    assert switches(user.get('/api/conversations/'+cid+'/tools')) == switches(updated)
    from avatar.conversation.tools.html import CREATE_HTML as html
    assert html['description'].startswith('工具用于生成基于html的网页、2d动画和3d动画')
    assert set(html['parameters']['properties'])==set(html['parameters']['required'])=={'filename','html'}
    assert user.patch('/api/conversations/'+cid+'/tools',json={'tools':{'mermaid':False}}).status_code==422
    assert switches(user.patch('/api/conversations/'+cid+'/tools',json={'tools':{'python':False}}))=={'animation':True}
    from avatar.conversation.tools.builtin import MERMAID_INSTRUCTIONS
    assert '始终可用' in MERMAID_INSTRUCTIONS and 'mermaid' in MERMAID_INSTRUCTIONS


def test_chat_accepted_job_finishes_without_any_browser_connection(context):
    import json
    from contextlib import suppress
    from avatar.api.streaming import generation_worker
    app,user,other=context
    cid=user.post('/api/conversations',json={'channel':'assistant','title':'offline'}).json()['id']
    request={'conversation_id':cid,'channel':'assistant','personal':True,'message':'offline generation','request_id':'offline-job'}
    assert user.post('/api/chat/generations',json=request).status_code==202
    assert user.post('/api/chat/generations',json=request).status_code==202
    assert user.post('/api/chat/generations',json={**request,'request_id':'duplicate'}).status_code==409
    assert other.get('/api/chat/pending',params={'conversation_id':cid}).json() is None
    async def check():
        gate=asyncio.Event()
        class Chat:
            async def stream(self,actor,body):
                yield {'type':'status','message':'后台生成'}
                await gate.wait()
                yield {'type':'delta','text':'offline complete'}
                yield {'type':'done','reply':'offline complete'}
        worker=asyncio.create_task(generation_worker(Chat(),app.state.database))
        try:
            await asyncio.sleep(.1)
            gate.set()
            for _ in range(30):
                with app.state.database.connect() as db:row=db.execute('SELECT snapshot FROM chat_generation_jobs WHERE conversation_id=? AND request_id=?',(cid,'offline-job')).fetchone()
                saved=json.loads(row['snapshot'])
                if saved.get('done'):break
                await asyncio.sleep(.05)
            assert saved['done'] and saved['reply']=='offline complete' and saved['request_id']=='offline-job'
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):await worker
    asyncio.run(check())


def test_dispatch_title_and_save_respect_thread_and_account_boundaries(context, monkeypatch):
    from threading import get_ident
    from unittest.mock import AsyncMock
    from avatar.conversation.jobs.titles import generate_title
    from avatar.contracts.db import AccountScope, PairAccountScope

    app, client, admin = context
    chat = app.state.chat
    user = client.get('/api/auth/me').json()['user']
    peer = current_user_id(admin)
    cid = client.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    with account_database_access(user['id']):
        parent = chat.session(user['id'],'assistant',cid)
    body = ChatRequest(channel='assistant',conversation_id=cid,message='选分身')
    database = chat.service.database
    original_read, original_write = database.read, database.write
    accesses = []

    def read(scope, **kwargs):
        accesses.append((get_ident(), False, scope))
        return original_read(scope, **kwargs)

    def write(scope, **kwargs):
        accesses.append((get_ident(), True, scope))
        return original_write(scope, **kwargs)

    monkeypatch.setattr(database, 'read', read)
    monkeypatch.setattr(database, 'write', write)
    monkeypatch.setattr(chat.dialogues,'trigger',AsyncMock(return_value={
        'action':'select_avatar','arguments':{'query':'missing'}}))
    original_overview = chat.service.overview
    overview_reads = []

    def overview(account, **kwargs):
        overview_reads.append(account)
        result = original_overview(account, **kwargs)
        return {**result, 'embedding_configured': True}

    monkeypatch.setattr(chat.service, 'overview', overview)
    async def check():
        await chat.dispatch(user,body,parent)
        await generate_title(chat,user['id'],cid,'主题','回复')
    with account_database_access(user['id']):
        asyncio.run(check())
    assert overview_reads == [user['id']]
    assert accesses and all(thread != get_ident() for thread, _, _ in accesses)
    assert {scope for _, write, scope in accesses if write} == {AccountScope(user['id'])}
    for owner in (user['id'], peer):
        accesses.clear()
        with account_database_access(user['id']):
            chat.save(user,body,{'_target':{'aic':'example','name':'target'},
                'agent':{'last_modified_at':'2026-12-07T00:00:00+00:00','user_id':owner,'model_config':{'provider':'test','model':'test'}}},'reply')
        expected = AccountScope(owner) if owner == user['id'] else PairAccountScope(user['id'], owner)
        assert [scope for _, write, scope in accesses if write] == [expected]
    with account_database_access(peer), pytest.raises(HTTPException) as denied:
        chat.save({'id':peer},body,{'agent':None},'foreign message')
    assert denied.value.status_code == 404


def test_pause_settlement_locks_the_accounts_being_billed(jobs):
    from types import SimpleNamespace

    from avatar.contracts.db import StatementSpec
    from avatar.conversation.pauses import pause
    from avatar.conversation.schemas import ChatRequest
    from avatar.core.execution import AgentNeedsInput
    from avatar.conversation.pause_state import settle_run_usage, settlement_write
    from avatar.core.database_access import account_database_access
    from avatar.core.postgres import ACCOUNT_WRITE_LOCK, WRITE_LOCK

    store, user, peer, cid = jobs
    caller = user['id']
    with store.database.connect(write=True) as db:
        db.execute("INSERT INTO chat_agent_pauses(conversation_id,user_id,pause_id,document) VALUES(?,?,'pause',?)",
                   (cid, caller, json.dumps({'run_id': 'held'})))
        for run, payer in [('own', caller), ('held', peer)]:
            db.execute("""INSERT INTO agent_loop_runs(user_id,scope,scope_id,run_id,writer,state)
                VALUES(?,'chat',?,?,'writer',?::jsonb)""",
                (caller, cid, run, json.dumps({'binding': {'owner': payer, 'provider':'fixture', 'model':'pause',
                                        'session_id':cid}, 'usage':{'total_tokens':3}})))
    lockset = StatementSpec('settlement_lockset', """SELECT
        ARRAY(SELECT owner FROM unnest(%s::text[]) AS owner
              WHERE EXISTS (SELECT FROM pg_locks WHERE pid=pg_backend_pid()
                            AND locktype='advisory' AND classid=%s::oid AND granted
                            AND objid=hashtext(current_schema() || ':' || owner)::oid
                            AND mode='ExclusiveLock') ORDER BY owner) AS accounts,
        EXISTS(SELECT FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'
              AND classid=%s::oid AND mode='ExclusiveLock' AND granted) AS global_write
    """, prepare=False)
    for run, owners in [('own', [caller]), ('held', sorted((caller, peer))), (None, sorted((caller, peer)))]:
        with account_database_access(caller), settlement_write(store.database, caller, cid, run) as db:
            assert db.query_one(lockset, ([caller, peer], ACCOUNT_WRITE_LOCK, WRITE_LOCK)) == {
                'accounts': owners, 'global_write': False,
            }



    with account_database_access(caller), settlement_write(store.database, caller, cid, 'held') as db:
        settle_run_usage(db, caller, cid, 'held')
    with store.database.connect(write=True) as db:
        db.execute('DELETE FROM chat_agent_pauses WHERE user_id=? AND conversation_id=?', (caller,cid))
    with account_database_access(caller):
        request = ChatRequest(channel='assistant', conversation_id=cid, message='pause fixture')
        chat = SimpleNamespace(service=SimpleNamespace(database=store.database))
        overview = {'agent':{'user_id':peer, 'aic':'target',
                             'model_config':{'provider':'fixture','model':'initial-pause'}}}
        result = pause(chat, user, request, request, {'id':cid}, {'id':cid,'channel':'assistant'},
                       overview, AgentNeedsInput('paused', usage={'total_tokens':2}), None)
        assert result['state'] == 'awaiting_input'
    with store.database.connect() as db:
        bills = db.execute("SELECT model,caller_id,caller_user_id FROM model_calls WHERE user_id=? ORDER BY model",
                           (peer,)).fetchall()
        assert [dict(bill) for bill in bills] == [
            {'model':model, 'caller_id':caller, 'caller_user_id':caller} for model in ('initial-pause','pause')
        ]


def test_web_conversation_list_ignores_a_child_with_another_caller(provisioned_context):
    app, client, admin = provisioned_context
    owner = current_user_id(client)
    peer = current_user_id(admin)
    parent = client.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    with app.state.database.connect(write=True, account_scope=owner) as db:
        avatar = db.execute('SELECT aic,last_modified_at FROM avatars WHERE user_id=?', (owner,)).fetchone()
        db.execute('UPDATE chat_conversations SET selected_aic=? WHERE id=? AND user_id=?',
                   (avatar['aic'], parent, owner))
        db.execute("""INSERT INTO chat_conversations(
            id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at,
            parent_id,summary_through,summary_profile_modified_at,compression_count)
            VALUES (?,?,'assistant',?,?,'dingdang','internal',?,?,?,?,?,?)""",
                   ('foreign-caller-child', owner, avatar['aic'], peer, avatar['last_modified_at'],
                    avatar['last_modified_at'], parent, 8, avatar['last_modified_at'], 7))
    result = client.get('/api/conversations?channel=assistant')
    assert result.status_code == 200, result.text
    row = next(item for item in result.json()['items'] if item['id'] == parent)
    assert row['selected_target']['aic'] == avatar['aic']
    assert row['compression_count'] == 0
    assert row['memory_active'] is False


def test_context_reads_owner_overview_within_repeatable_read(provisioned_context, monkeypatch):
    from avatar.core.database_access import account_database_access
    from avatar.contracts.db import StatementSpec
    app, client, admin = provisioned_context
    user = client.get('/api/auth/me').json()['user']
    peer = admin.get('/api/auth/me').json()['user']
    service = app.state.service
    with service.database.connect(write=True) as db:
        db.execute("UPDATE avatars SET identity_status='active',is_published=true WHERE user_id=?", (user['id'],))
    original = service.overview
    reads = []
    def inspect(owner, *, db=None, **kwargs):
        reads.append(owner)
        assert db is not None
        assert db.query_one(StatementSpec('test_isolation_level','SHOW transaction_isolation',prepare=False))['transaction_isolation'] == 'repeatable read'
        assert db.query_one(StatementSpec('test_read_only','SHOW transaction_read_only',prepare=False))['transaction_read_only'] == 'on'
        return original(owner,db=db,**kwargs)
    monkeypatch.setattr(service,'overview',inspect)
    with account_database_access(user['id']):
        overview, _ = app.state.chat.context(user,ChatRequest(channel='avatar',message='hello'),private_access=True)
    assert overview['_private_context']
    with account_database_access(peer['id']):
        peer_view, peer_context = app.state.chat.context(peer,ChatRequest(channel='avatar',message='hello'),
                                                     overview['agent'],private_access=True)
    assert not peer_view['_private_context'] and 'completed_agent_tasks' not in peer_context[2]

    conversation = client.post('/api/conversations', json={'channel': 'avatar'}).json()
    request = ChatRequest(channel='avatar', message='hello', personal=True)
    reads.clear()
    with account_database_access(user['id']):
        asyncio.run(app.state.chat.dispatch(user, request, conversation))
    assert reads == [user['id']]


def test_history_batches_owner_task_cards_and_excludes_foreign_messages(context, monkeypatch):
    from psycopg.errors import ForeignKeyViolation
    from avatar.core.db import dump, now
    from avatar.core.database_access import account_database_access
    from avatar.core.db_session import PostgresSession

    app, client, admin = context
    owner = current_user_id(client)
    other = current_user_id(admin)
    cid = client.post('/api/conversations',json={'channel':'assistant'}).json()['id']
    with app.state.database.connect(write=True) as db:
        left, right = sorted((owner, other))
        db.execute("""INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,created_at,updated_at)
                   VALUES('history-pair',?,?,?,?,?)""",(left,right,owner,now(),now()))
        for task, source, peer in [('owned',owner,other),('foreign',other,owner)]:
            db.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,
                       objective,request_id,created_at,updated_at,status,error,retry_until,session_id,delivery_mode)
                       VALUES(?,?,'a',?,'b','例',?,?,?,'failed',?,to_timestamp(1),'history-pair','message')""",(task,source,peer,task,now(),now(),source))
        message_ids = [insert_message(db, owner, conversation_id=cid, channel='assistant', role='assistant',
                                      content='', created_at=now(), task_event=dump({'kind':'start','task_id':task}))
                       for task in ('owned', 'owned', 'foreign')]
    with pytest.raises(ForeignKeyViolation), app.state.database.connect(write=True) as db:
        insert_message(db, other, conversation_id=cid, channel='assistant', role='assistant',
                       content='', created_at=now(), task_event=dump({'kind':'start','task_id':'foreign'}))
    current=client.get('/api/auth/me').json()['user']
    data=b'history original'
    own_copy=upload_profile(client,'copy.txt',data).json()['id']
    upload_profile(admin,'other-copy.txt',data)
    with account_database_access(owner):
        generated=asyncio.run(app.state.chat.chat_files.upload(current,cid,'answer.txt',data,origin='generated'))['file_id']
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE chat_files SET generated_message_id=? WHERE id=?', (message_ids[0],generated))
    original = PostgresSession.query_all
    task_queries = []

    def query_all(db, statement, params=()):
        if statement.name == 'conversation_thread_task_states':
            task_queries.append(statement.name)
        return original(db, statement, params)

    monkeypatch.setattr(PostgresSession, 'query_all', query_all)
    with account_database_access(owner):
        rows = app.state.chat.history(owner, 'assistant', cid, personal=True)
    assert len(task_queries) == 1
    assert len(rows) == 3 and all(row['user_id']==owner for row in rows)
    assert [r['task_event'].get('reason') for r in rows] == [owner,owner,None]
    assert rows[0]['task_event']['can_retry']
    assert [(row['task_event'].get('session_id'),row['task_event'].get('mode')) for row in rows] == [
        ('history-pair','message'),('history-pair','message'),(None,None)]
    assert rows[0]['attachments'][0]['promoted_id']==own_copy
    with account_database_access(owner):
        assert app.state.chat.chat_files.list(owner,cid)[0]['promoted_id']==own_copy


def test_model_attachment_catalog_is_bounded_and_public_profile_is_complete(provisioned_context):
    from avatar.core.database_access import account_database_access
    from avatar.core.db import now
    from avatar.core.tokens import estimate

    app, client, _ = provisioned_context
    user = client.get('/api/auth/me').json()['user']
    stamp = now()
    with app.state.database.connect(write=True) as db:
        for i in range(81):
            db.execute("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,extraction_status,
                created_at,saved_at,visibility,relative_path) VALUES(?,?,?,'text/plain',1,?,'ready',?,?,?,?)""",
                (f'file-{i}', user['id'], f'material-{i}.txt', f'{i:064x}', stamp, stamp,
                 'public' if i < 80 else 'private', f'material-{i}.txt'))
    req = ChatRequest(channel='avatar', message='请介绍 material-79.txt')
    from avatar.conversation.tools.builtin import MERMAID_INSTRUCTIONS
    with account_database_access(user['id']):
        overview, model = app.state.chat.context(user, req, temporary=True)
    assert MERMAID_INSTRUCTIONS not in model[2]
    background = json.loads(model[2].split('\n', 1)[1])
    shown = background['attachments']
    assert len(shown) <= 12 and shown[0]['id'] == 'file-79'
    catalog = {key:background[key] for key in ('attachments','attachments_summary')}
    assert estimate(json.dumps(catalog, ensure_ascii=False)) <= 800
    assert not any({'text_excerpt','excerpt_only','download_url'} & row.keys() for row in shown)
    assert background['attachments_summary']['total'] == 80
    assert background['attachments_summary']['shown'] == len(shown)
    aic = overview['agent']['aic']
    files = app.state.service.public_avatar(aic)['profile']['attachments']
    assert len(files) == 80 and {row['id'] for row in files} == {f'file-{i}' for i in range(80)}
    assert all(row['download_url'] == f"/api/avatars/{aic}/attachments/{row['id']}" for row in files)
