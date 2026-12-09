"""PostgreSQL admission, replay and isolation for personal mTLS tasks."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from wit.acps.aip import AipContext

from avatar.core.db import now
from avatar.protocols.tasks.personal import PersonalTaskService
from avatar.protocols.tasks.store import ManagementTaskError
from tests.support import current_user_id


def command(op, **extra):
    return {'id':uuid4().hex, 'type':'task-command', 'senderRole':'leader', 'senderId':'leader',
            'sentAt':now(), 'sessionId':'session', 'taskId':'task', 'mentions':['local'], 'command':op,
            'dataItems':[{'type':'text','text':'hello'}] if op in ('start','continue') else [], **extra}


@pytest.fixture
def endpoint(context):
    app, client, _ = context
    owner = current_user_id(client)
    service = PersonalTaskService(app.state.chat, app.state.settings)
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status)
                    VALUES(?, 'local','{}','{}',?,?,?,'active')""", (owner,now(),now(),now()))
    return service, owner


async def allow(*args):
    pass


async def send(service, owner, message, *, identity='first', audit=allow, authorize=allow):
    wire = AipContext('local','leader',None)
    return await service.direct.execute_command(message, wire, owner, service.target(owner,'local'),
                                        {'visitor_id':identity}, authorize, audit)


def test_pg_replay_is_owned_and_preserves_the_original_receipt(endpoint, monkeypatch):
    service, owner = endpoint
    stages = []
    async def audit(message, wire, phase, state=None):
        assert wire.peer_aic == 'leader'
        stages.append((message['id'],phase,state))
    async def answer(target, wire, session, *, commit, **kwargs):
        with service.database.connect(write=True, account_scope=owner) as db:
            commit(db,'原答复')
    monkeypatch.setattr(service,'answer',answer)
    async def run():
        start = command('start')
        result = await send(service,owner,start,audit=audit)
        assert result['status']['state']=='accepted'
        await asyncio.gather(*tuple(service.running))
        second = PersonalTaskService(service.chat, service.settings)
        def removed(*args, **kwargs):
            raise AssertionError('已受理的命令不能再次解析技能')
        monkeypatch.setattr(second,'question',removed)
        assert await send(second,owner,start,audit=audit) == result
        for op in ('get','start','continue','cancel','complete'):
            with pytest.raises(ManagementTaskError) as forbidden:
                await send(second,owner,command(op),identity='other')
            assert forbidden.value.code == -32009
        with pytest.raises(ManagementTaskError) as altered:
            await send(second,owner,{**start,'sentAt':now()})
        assert altered.value.code == -32602
        get = await send(second,owner,command('get'),audit=audit)
        assert get['status']['state']=='awaiting-completion'
        complete = command('complete')
        receipt = await send(second,owner,complete,audit=audit)
        assert receipt['status']['state']=='completed'
        assert await send(second,owner,complete,audit=audit) == receipt
        assert stages.count((start['id'],'intent',None)) == 1
        assert stages.count((start['id'],'outcome','awaiting-completion')) == 1
        with service.database.connect() as db:
            assert db.execute("SELECT count(*) FROM town_visitor_requests WHERE user_id=?", (owner,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM avatar_direct_receipts").fetchone()[0] == 2
    asyncio.run(run())


def test_personal_lease_billing_poll_and_cleanup(context, tmp_path, monkeypatch):
    from urllib.parse import urlsplit

    import httpx

    app, client, _ = context
    owner = current_user_id(client)
    service = PersonalTaskService(app.state.chat, app.state.settings)
    monkeypatch.setattr(app.state.personal_aip, 'tasks', service)
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status)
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
    stamp = now()
    monkeypatch.setattr('avatar.protocols.tasks.personal_turns.now', lambda: stamp)

    def changed(result):
        return datetime.fromisoformat(result['status']['stateChangedAt'])

    async def exercise(browser):
        async def issue(op, **kw):
            return await send(service, owner, command(op, **kw))
        try:
            start = command('start')
            accepted = await send(service, owner, start)
            assert accepted['status']['state'] == 'accepted'
            await asyncio.wait_for(issued.wait(), 4)
            progress = await issue('get')
            assert progress['status']['state']=='working' and progress['status']['dataItems']
            assert changed(accepted) < changed(progress)
            second = await issue('get')
            assert changed(second) == changed(progress)
            assert second['id'] != progress['id'] and second['sentAt'] >= progress['sentAt']
            assert await send(service, owner, start) == accepted
            with pytest.raises(ManagementTaskError, match='该访客已有请求正在处理'):
                await issue('start', taskId='duplicate', sessionId='other-session')
            with service.database.connect() as db:
                session = db.execute("SELECT id,extract(epoch FROM lease_until) AS lease_until FROM chat_conversations WHERE user_id=? AND platform='town-public'", (owner,)).fetchone()
                assert session['lease_until'] > 0
            unblock.set()
            await asyncio.gather(*tuple(service.running))
            result = await service.present({'command':'get'}, await issue('get'))
            assert result['status']['state']=='awaiting-completion', result['status']
            assert changed(progress) < changed(result)
            text, file = result['products'][0]['dataItems']
            assert 'report</html>' in text['text']
            location = urlsplit(file['uri']).path
            assert location.startswith('/api/task-files/')
            row, token, identifier = location.split('/')[-3:]
            legacy_delivery = service.files.delivery.with_name('town-products')
            service.files.delivery.rename(legacy_delivery)
            service.files.prepare_directories()
            assert not legacy_delivery.exists() and service.files.delivery.name == 'temp-products'
            downloaded = await browser.get(location)
            assert downloaded.status_code == 200 and downloaded.content == output['data']
            assert downloaded.headers['content-length'] == str(len(output['data']))
            assert downloaded.headers['content-disposition'].endswith("''result.html")
            old_location = f'/api/town/files/{row}/{token}/{identifier}'
            assert (await browser.get(old_location)).content == output['data']
            old_result = await issue('get')
            old_result['products'][0]['dataItems'][1]['uri'] = service.files.public_url.rstrip('/') + old_location
            replayed = await service.present({'command':'get'}, old_result)
            assert 'report</html>' in replayed['products'][0]['dataItems'][0]['text']
            wrong_token = ('1' if token.startswith('0') else '0') + token[1:]
            assert (await browser.get(f'/api/town/files/{row}/{wrong_token}/{identifier}')).status_code == 404
            with service.database.connect() as db:
                bill = db.execute('SELECT user_id,caller_id,caller_user_id FROM model_calls WHERE conversation_id=?',(session['id'],)).fetchone()
                assert (bill['user_id'], bill['caller_id'], bill['caller_user_id']) == (owner, 'visitor:first', None)
            issued.clear()
            unblock.clear()
            continued = await issue('continue')
            assert continued['status']['state'] == 'working'
            assert changed(result) < changed(continued)
            await asyncio.wait_for(issued.wait(), 4)
            assert changed(await issue('get')) == changed(continued)
            def temporary_failure(*args):
                raise OSError('模拟目录暂时不可用')
            monkeypatch.setattr(service.files,'discard_previous',temporary_failure)
            cancel = command('cancel')
            closed = await send(service,owner,cancel)
            assert closed['status']['state']=='canceled' and await send(service,owner,cancel)==closed
            assert changed(continued) < changed(closed)
            with service.database.connect() as db:
                assert db.execute('SELECT extract(epoch FROM lease_until) FROM chat_conversations WHERE id=?',(session['id'],)).fetchone()[0] == 0
                assert db.execute('SELECT count(*) FROM town_visitor_requests WHERE user_id=?', (owner,)).fetchone()[0] == 2
                assert db.execute("SELECT count(*) FROM agent_loop_runs WHERE user_id=? AND scope='protocol'",(owner,)).fetchone()[0] == 0
            assert (await browser.get(location)).status_code == 404
            service.files.reap()
            assert not service.files.folder(int(row), token).exists()
        finally:
            await service.direct.stop('local')
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=app.state.settings.oidc_public_url) as browser:
            await exercise(browser)
    asyncio.run(run())


@pytest.mark.parametrize('enabled', [False, True])
def test_town_http_uses_pg_with_either_personal_listener_setting(context, monkeypatch, enabled):
    from dataclasses import replace

    import httpx
    from wit.acps.identity.acs import validate_registry_acs

    from avatar.core.db import dump
    from avatar.protocols.identity.ontology import build_avatar_ontology_acs
    from avatar.protocols.identity.system import system_aip_endpoint
    from avatar.protocols.registration.entity import build_entity_candidate
    from tests.test_wit_transport import new_aic

    app, client, admin = context
    owner = current_user_id(client)
    other_owner = current_user_id(admin)
    public = 'https://example.test'
    ontology = dict(build_avatar_ontology_acs(public), aic=new_aic(0), active=True)
    identity = {'keycloakIssuer': 'https://issuer.example.test', 'keycloakSubject': other_owner}
    registered = dict(build_entity_candidate(ontology, other_owner, {},
                                             system_aip_endpoint(public + '/aip/rpc'), identity),
                      aic=new_aic(1), active=True, lastModifiedTime=now())
    validate_registry_acs(registered)
    limits = '/api/me/visitor-access-limits'
    unlimited = {'visitor_daily_limit': None, 'total_daily_limit': None}
    limited = {'visitor_daily_limit': 2, 'total_daily_limit': 4}
    assert client.get(limits).json() == unlimited
    saved = client.put(limits, json=limited)
    assert saved.status_code == 200 and saved.json() == limited
    assert client.get(limits).json() == limited and admin.get(limits).json() == unlimited
    assert client.get('/api/me/town-access-limits').json() == limited
    assert client.put(limits, json={**limited, 'owner_id': other_owner}).status_code == 422
    settings = replace(app.state.settings, entity_aip_enabled=enabled, public_visitor_enabled=True)
    monkeypatch.setattr(app.state, 'settings', settings)
    personal = app.state.personal_aip
    service = PersonalTaskService(app.state.chat, settings)
    monkeypatch.setattr(personal, 'tasks', service)
    monkeypatch.setattr(personal, 'settings', settings)
    endpoint = public + '/aip/rpc'
    if enabled:
        monkeypatch.setitem(personal.instances, owner, ('local', object(), SimpleNamespace(serving=True), endpoint))
    profile = {'avatar_name': '公开分身', 'email': 'hidden@example.test', 'visibility': {'email': 'private'}}
    with service.database.connect(write=True) as db:
        db.executemany('''INSERT INTO avatars
            (user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status,acs_document,is_published,public_summary_json)
            VALUES(?,?,'{}',?,?,?,?,'active',?,TRUE,jsonb_build_object('avatar_name','公开分身'))''', [
                (owner, 'local', dump(profile), now(), now(), now(), '{}'),
                (other_owner, registered['aic'], '{}', now(), now(), now(), dump(registered)),
            ])
    async def answer(target, wire, session, *, principal, commit, **kwargs):
        assert principal['anonymous'] and wire.peer_aic == 'town-http'
        with service.database.connect(write=True, account_scope=owner) as db:
            commit(db, 'HTTP 公开问答')
    monkeypatch.setattr(service, 'answer', answer)

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=settings.oidc_public_url) as browser:
            assert (await browser.get(limits)).status_code == 401
            assert (await browser.put(limits, json=limited)).status_code == 401
            avatars = '/api/town/avatars'
            discovery = await browser.get(avatars + '/local')
            assert discovery.status_code == 200, discovery.text
            found = discovery.json()
            assert found['aic'] == 'local' and found['public_id'] == owner
            assert found['available'] and found['public_chat_enabled'] and found['serving'] is enabled
            assert found['endpoint'] == (endpoint if enabled else None)
            assert found['profile']['avatar_name'] == profile['avatar_name'] and 'email' not in found['profile']
            assert (await browser.get(avatars + '/missing')).status_code == 404
            acs = await browser.get(f"{avatars}/{registered['aic']}/acs")
            assert acs.status_code == 200, acs.text
            assert acs.json() == {'source': 'local-validated-copy', 'registry_updated': False, 'acs': registered}
            assert (await browser.get(avatars + '/local/acs')).status_code == 503
            assert (await browser.get(avatars + '/missing/acs')).status_code == 404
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


@pytest.mark.parametrize('kind, message', [
    ('business', '原任务的资料或授权已改变，请重新发起任务'),
    ('timeout', '此次模型或工具调用超时，请重新发起任务'),
    ('unexpected', '模型问答失败，请检查目标分身的模型配置或稍后再试'),
])
def test_wit_personal_reports_safe_failures(endpoint, monkeypatch, kind, message):
    from fastapi import HTTPException
    service, owner = endpoint
    failures = {
        'business': HTTPException(409, message),
        'timeout': TimeoutError('private gateway'),
        'unexpected': ValueError('private provider response'),
    }
    async def fail(*args, **kwargs):
        raise failures[kind]
    monkeypatch.setattr(service,'answer',fail)
    async def run():
        await send(service, owner, command('start'))
        await asyncio.gather(*tuple(service.running))
        result = await send(service, owner, command('get'))
        assert result['status']['state']=='failed'
        assert result['status']['dataItems'] == [{'type':'text','text':message}]
    asyncio.run(run())


def test_omitted_session_alias_and_expired_receipt_retention(endpoint, monkeypatch):
    from avatar.core.db import dump
    from avatar.protocols.tasks.personal_direct import prune_direct
    service, owner = endpoint
    async def answer(target, wire, session, *, commit, **kwargs):
        with service.database.connect(write=True, account_scope=owner) as db:
            commit(db,'已保存')
    monkeypatch.setattr(service,'answer',answer)
    async def run():
        start = command('start')
        start.pop('sessionId')
        accepted = await send(service,owner,start)
        await asyncio.gather(*tuple(service.running))
        session = accepted['sessionId']
        get = command('get',sessionId=session)
        assert (await send(service,owner,get))['status']['state']=='awaiting-completion'
        with pytest.raises(ManagementTaskError) as denied:
            await send(service,owner,get,identity='other')
        assert denied.value.code == -32009
        control = command('complete',sessionId=session)
        final = await send(service,owner,control)
        assert await send(service,owner,control) == final
        old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
        with service.database.connect(write=True) as db:
            doc = {**final,'sentAt':old}
            db.execute('UPDATE avatar_aip_tasks SET document=?,sent_at=?::timestamptz,finished_at=?::timestamptz WHERE direct_peer=?',(dump(doc),doc['sentAt'],doc['sentAt'],'leader'))
            db.execute("UPDATE avatar_direct_receipts SET outcome='completed' WHERE command_id=?", (control['id'],))
        prune_direct(service.database, service.turn_execution)
        with service.database.connect() as db:
            assert db.execute('SELECT count(*) FROM avatar_direct_receipts').fetchone()[0] == 2
        await service.direct.flush('local',allow)
        prune_direct(service.database, service.turn_execution)
        with service.database.connect() as db:
            assert db.execute('SELECT count(*) FROM avatar_direct_receipts').fetchone()[0] == 0
        with pytest.raises(ManagementTaskError) as expired:
            await send(service,owner,{**start,'sentAt':old})
        assert expired.value.code == -32001
    asyncio.run(run())


def test_personal_intent_follows_business_validation_and_failed_audit_rolls_back(endpoint, monkeypatch):
    from unittest.mock import AsyncMock

    service, owner = endpoint

    async def answer(target, wire, session, *, commit, **kwargs):
        with service.database.connect(write=True, account_scope=owner) as db:
            commit(db, '完成')

    monkeypatch.setattr(service, 'answer', answer)

    async def check():
        await send(service, owner, command('start'))
        await asyncio.gather(*tuple(service.running))
        await send(service, owner, command('complete'))
        audit = AsyncMock()
        with pytest.raises(ManagementTaskError) as invalid:
            await send(service, owner, command('cancel'), audit=audit)
        assert invalid.value.code == -32004
        audit.assert_not_awaited()

        with service.database.connect(write=True) as db:
            db.execute('INSERT INTO town_access_limits(user_id, visitor_daily_limit) VALUES(?,0)', (owner,))
        start = command('start', taskId='another')
        with pytest.raises(ManagementTaskError) as quota:
            await send(service, owner, start, audit=audit)
        assert quota.value.code == -32010
        audit.assert_not_awaited()

        with service.database.connect(write=True) as db:
            db.execute('DELETE FROM town_access_limits WHERE user_id=?', (owner,))
        audit.side_effect = OSError('temporary audit failure')
        with pytest.raises(OSError):
            await send(service, owner, start, audit=audit)
        with service.database.connect() as db:
            assert db.execute("SELECT 1 FROM avatar_aip_tasks WHERE task_id='another'").fetchone() is None
            assert db.execute('SELECT count(*) FROM town_visitor_requests WHERE user_id=?',
                              (owner,)).fetchone()[0] == 1
        assert (await send(service, owner, start))['status']['state'] == 'accepted'
        await asyncio.gather(*tuple(service.running))

    asyncio.run(check())


def test_working_poll_refreshes_envelope_and_reports_safe_stages(monkeypatch):
    from avatar.protocols.tasks import personal_progress
    from avatar.protocols.tasks.personal_progress import WorkingProgress

    clock = [100.0]
    monkeypatch.setattr(personal_progress, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    stamp = now()
    result = {'id':'writer', 'taskId':'task', 'sessionId':'s', 'sentAt':stamp,
              'status':{'state':'working', 'stateChangedAt':stamp}}
    progress = WorkingProgress(result, {'run_id':'run'})
    for second, stage, expected in [(1, 'model_stream', '模型响应流已连接'), (2, 'processing', '模型正在推理'),
                                    (5, 'generating', '正在生成答复'), (6, 'model_progress', '正在持续生成答复')]:
        clock[0] = 100 + second
        progress.update({'type':'status', 'stage':stage, 'message':'private upstream details'})
        first = progress.view(result)
        again = progress.view(result)
        assert first['id'] != again['id']
        assert stamp <= first['sentAt'] <= again['sentAt']
        assert again['status']['stateChangedAt'] == stamp
        assert again['status']['dataItems'][0]['text'] == f'{expected}（已等待 {second} 秒）'
    remote = SimpleNamespace(progress={})
    a, b = (PersonalTaskService.working_view(remote, (), result) for _ in range(2))
    assert a['id'] != b['id'] and stamp <= a['sentAt'] <= b['sentAt']
    assert a['status']['stateChangedAt'] == b['status']['stateChangedAt'] == stamp


def test_anonymous_gateway_limits_concurrent_sessions(endpoint, monkeypatch):
    from dataclasses import replace
    service, owner = endpoint
    settings = replace(service.settings, public_visitor_enabled=True)
    service.public_authorization.settings = settings
    service.settings = settings
    hold = asyncio.Event()
    async def wait_for_cancel(*args, **kw):
        await hold.wait()
    monkeypatch.setattr(service, 'answer', wait_for_cancel)

    async def submit(session, task, cookie=''):
        wire = AipContext('local', 'gateway', headers={'x-avatar-visitor-session':cookie} if cookie else {})
        principal = await service.public_authorization.authorize(wire)
        start = command('start', sessionId=session, taskId=task, senderId='gateway')
        return await service.direct.execute_command(start, wire, owner, service.target(owner,'local'), principal, allow, allow)

    async def run():
        try:
            assert (await submit('s1', 'a'))['status']['state'] == 'accepted'
            with pytest.raises(ManagementTaskError) as same:
                await submit('s1', 'b')
            assert same.value.code == -32010
            assert (await submit('s2', 'c'))['status']['state'] == 'accepted'
            service.settings = replace(settings, visitor_gateway_concurrency=2)
            with pytest.raises(ManagementTaskError) as full:
                await submit('s3', 'd')
            assert full.value.code == -32010
            assert (await submit('s4', 'e', 'one'))['status']['state'] == 'accepted'
            with pytest.raises(ManagementTaskError) as individual:
                await submit('s5', 'f', 'one')
            assert individual.value.code == -32010
            with service.database.connect(write=True) as db:
                db.execute('INSERT INTO town_access_limits(user_id,total_daily_limit) VALUES(?,3)', (owner,))
            with pytest.raises(ManagementTaskError, match='额度') as quota:
                await submit('s6', 'g', 'two')
            assert quota.value.code == -32010
            with service.database.connect() as db:
                assert db.execute('SELECT count(*) FROM town_visitor_requests').fetchone()[0] == 3
        finally:
            await service.direct.stop('local')
    asyncio.run(run())


def test_temporary_task_metering_with_native_roles(context, endpoint, postgres_url, monkeypatch, caplog):
    from fastapi import HTTPException
    from avatar.contracts.ports import RunConflict
    from dataclasses import replace

    import httpx
    import jwt
    import psycopg
    from cryptography.hazmat.primitives.asymmetric import rsa

    from avatar.conversation.message_repository import list_conversations
    from avatar.conversation.schemas import ChatRequest
    from avatar.core.database_access import account_database_access
    from avatar.core.execution import AgentNeedsInput
    from avatar.contracts.db import AccountScope

    app, client, _ = context
    original, owner = endpoint
    database = original.database
    issuer = 'https://issuer.example.test'
    settings = replace(original.settings, oidc_enabled=True, oidc_issuer=issuer, oidc_client_id='owner-fixture',
                       public_visitor_enabled=True, visitor_oidc_issuer=issuer, visitor_oidc_client_id='town-fixture',
                       visitor_oidc_audiences=('town-api',))
    service = PersonalTaskService(app.state.chat, settings)
    monkeypatch.setattr(app.state, 'settings', replace(app.state.settings, public_visitor_enabled=True))
    monkeypatch.setattr(app.state.personal_aip, 'tasks', service)
    model = {'provider':'openai', 'model':'rls-fixture', '_direct_chat':True}
    stamp = now()
    overview = {'agent':{'profile':{'avatar_name':'测试分身'}, 'user_id':owner,
                         'model_config':model, 'last_modified_at':stamp}}
    model_context = (model, None, 'fixture', [])
    monkeypatch.setattr(service.chat, 'context', lambda *args, **kwargs: (overview.copy(), model_context))

    async def prepare(model, *_):
        return model

    async def generate(*args):
        if args[-1] == 'pause':
            raise AgentNeedsInput('paused', usage={'total_tokens':3})
        return SimpleNamespace(text='fixture reply', usage={'total_tokens':7})

    async def summarize(*args):
        return SimpleNamespace(text='fixture summary', usage={'total_tokens':4})

    monkeypatch.setattr(service.chat, 'prepare_direct', prepare)
    monkeypatch.setattr(service.chat.model_client, 'generate', generate)
    monkeypatch.setattr(service.chat.memory, 'summarize', summarize)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), 'kid':'fixture'}
    issued = int(datetime.now(UTC).timestamp())
    bearer = 'Bearer ' + jwt.encode(
        {'iss':issuer, 'sub':'bound-owner', 'aud':'town-api', 'azp':'town-fixture',
         'iat':issued, 'exp':issued+300, 'scope':'openid'},
        key, algorithm='RS256', headers={'kid':'fixture'},
    )

    async def discovery():
        return {'jwks_uri':issuer+'/keys', 'userinfo_endpoint':issuer+'/me'}

    async def provider(method, url, **kwargs):
        assert method == 'GET'
        if url == issuer+'/keys':
            return {'keys':[jwk]}
        assert url == issuer+'/me' and kwargs['headers']['Authorization'] == bearer
        return {'sub':'bound-owner'}

    for authorization in (service.public_authorization, service.authorization):
        monkeypatch.setattr(authorization.oidc, 'discovery', discovery)
        monkeypatch.setattr(authorization.oidc, 'request_json', provider)

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as browser:
            for platform, headers in (('town-guest', {}), ('town-public', {'Authorization':bearer})):
                for op, state in (('start','awaiting-completion'), ('get','awaiting-completion'), ('complete','completed')):
                    response = await browser.post('/api/town/avatars/local/tasks', headers=headers, json={
                        'command_id':op, 'task_id':platform, 'session_id':platform,
                        'operation':op, 'message':'fixture question' if op == 'start' else '',
                    })
                    assert response.status_code == 200, response.text
                    assert response.json()['status']['state'] == state, response.text

        wire = SimpleNamespace(local_aic='local', peer_aic='verified-peer', group_id=None,
                               headers={'Authorization':bearer})
        async def direct(op, task='direct', **extra):
            return await service.handle(command(op, taskId=task, sessionId=task, **extra), wire, owner, 'local')

        assert (await direct('start'))['status']['state'] == 'awaiting-completion'
        await asyncio.gather(*tuple(service.running))
        assert (await direct('get'))['status']['state'] == 'awaiting-completion'
        assert (await direct('complete'))['status']['state'] == 'completed'

        pause = {'dataItems':[{'type':'text','text':'pause'}]}
        await direct('start', 'paused', **pause)
        await asyncio.gather(*tuple(service.running))
        assert (await direct('get', 'paused'))['status']['state'] == 'awaiting-input'

        for stage, failure, message in (
            ('save_answer', psycopg.errors.InsufficientPrivilege('private fixture detail'),
             '分身回答已生成，但结果保存失败，请稍后重试'),
            ('save_pause', psycopg.errors.InsufficientPrivilege('private fixture detail'),
             '分身暂停状态保存失败，请稍后重试'),
            ('save_answer', HTTPException(409, '公开资料或权限已变化，文件未发送，请重新请求'),
             '公开资料或权限已变化，文件未发送，请重新请求'),
            ('save_pause', RunConflict('当前任务已结束或已被其他执行者接管'),
             '当前任务已结束或已被其他执行者接管'),
        ):
            def unavailable(*args, **kwargs):
                raise failure

            task = f'{stage}-{type(failure).__name__}'
            with monkeypatch.context() as fault:
                caplog.clear()
                if stage == 'save_answer':
                    fault.setattr(service.chat, 'save', unavailable)
                else:
                    fault.setattr('avatar.conversation.loop.temporary_turn.insert_usage', unavailable)
                await direct('start', task, **(pause if stage == 'save_pause' else {}))
                await asyncio.gather(*tuple(service.running))
                status = (await direct('get', task))['status']
                assert status['state'] == 'failed'
                assert status['dataItems'] == [{'type':'text','text':message}]
                if isinstance(failure, psycopg.Error):
                    assert f'stage={stage} error=InsufficientPrivilege sqlstate=42501' in caplog.text
                else:
                    assert f'stage={stage}' not in caplog.text

    with psycopg.connect(postgres_url, autocommit=True) as admin:
        admin.execute("UPDATE avatars SET is_published=true WHERE user_id=%s", (owner,))
        admin.execute("""INSERT INTO account_oidc_identities(issuer,subject,user_id,username)
                         VALUES (%s,'bound-owner',%s,'tester')""", (issuer, owner))
        with account_database_access(owner), database.read(AccountScope(owner)) as db:
            assert db.connection.info.user != admin.info.user
        assert database.service_pool is not None
        asyncio.run(exercise())
        sessions = admin.execute("""SELECT id,platform,caller_id FROM chat_conversations
            WHERE user_id=%s AND platform<>'web' ORDER BY platform""", (owner,)).fetchall()
        assert {platform for _, platform, _ in sessions} == {'acps-direct','town-public','town-guest'}
        calls = admin.execute("""SELECT c.id,c.platform,m.caller_id,m.caller_user_id
            FROM model_calls m JOIN chat_conversations c ON (c.user_id,c.id)=(m.user_id,m.conversation_id)
            WHERE m.user_id=%s AND m.purpose='answer'""", (owner,)).fetchall()
        assert sorted(platform for _, platform, _, _ in calls) == [
            'acps-direct','acps-direct','town-guest','town-public',
        ]
        callers = {identifier:caller for identifier, _, caller in sessions}
        for identifier, platform, caller, local_caller in calls:
            assert caller == callers[identifier] and local_caller is None
            assert caller == 'verified-peer' if platform == 'acps-direct' else caller.startswith('visitor:')

        monkeypatch.setattr(service.chat.memory, 'compaction_split', lambda config, system, summary, rows, message, **options: len(rows))
        async def compact():
            for identifier, platform, caller, _ in calls:
                if platform == 'acps-direct' and not admin.execute(
                    'SELECT 1 FROM chat_messages WHERE conversation_id=%s', (identifier,)
                ).fetchone():
                    continue  # Paused turns only record usage.
                await service.chat.memory.prepare(
                    {'id':identifier,'user_id':owner,'caller_id':caller}, stamp, model_context,
                    'compact fixture', service.chat.model_client, owner, force=True,
                )

        with account_database_access(owner):
            asyncio.run(compact())
        assert admin.execute("""SELECT count(*) FROM model_calls WHERE user_id=%s AND purpose='memory'
                                AND caller_user_id IS NULL""", (owner,)).fetchone() == (3,)

        web = client.post('/api/conversations', json={'channel':'assistant','title':'Web fixture'})
        assert web.status_code == 201, web.text
        identifier = web.json()['id']
        request = ChatRequest(conversation_id=identifier, channel='assistant', message='web question')
        with account_database_access(owner):
            service.chat.save({'id':owner}, request, {**overview, '_target':{'aic':'local','name':'测试分身'}},
                              'web reply', {'total_tokens':8})
            with database.read(AccountScope(owner)) as db:
                assert [row['id'] for row in list_conversations(db, owner, 'assistant')] == [identifier]
                assert list_conversations(db, owner, 'acps') == []
        history = client.get('/api/chat', params={'channel':'assistant','conversation_id':identifier})
        assert history.status_code == 200, history.text
        assert any(row['content']=='web reply' for row in history.json())
        record = client.get('/api/records/model_calls')
        assert record.status_code == 200, record.text
        assert record.json()['total'] == 8
        assert all(set(row) == {'id','provider','model','usage','created_at','purpose'}
                   for row in record.json()['items'])

def test_shared_mtls_selects_certificate_and_isolates_entities():
    import json
    import ssl
    from contextlib import suppress
    from dataclasses import replace
    from http.client import HTTPResponse
    from io import BytesIO
    from types import SimpleNamespace

    from cryptography.x509.oid import ExtendedKeyUsageOID
    from wit import WitAgent
    from wit.acps.aip.direct import BaseDirectPartnerComponent, DIRECT_MTLS_SERVER, DirectRequest, DirectRpcError
    from wit.acps.identity import LocalEntity, current_local_entity, peer_aic_from_certificate
    from wit.acps.identity.models import IdentityMaterial

    from avatar.protocols.transport.tls_listener import SharedEntityListenerAdapter, SharedMtlsIngress, load_cert_chain
    from tests.test_wit_transport import command as wire_command, issue, key_pem, new_aic, pem

    class Directory:
        async def select(self, aic):
            return self.entities[aic]

    class Partner(BaseDirectPartnerComponent):
        async def _handle(self, command, *, context):
            assert current_local_entity().aic == context.local_aic, command
            raise DirectRpcError({'code': -32001, 'message': context.local_aic})

    async def check():
        ca = issue('Isolated mTLS test CA')
        peer = new_aic(810)
        client_cert, client_key = issue(peer, ca=ca, usage=ExtendedKeyUsageOID.CLIENT_AUTH)
        tls = ssl.create_default_context(cadata=pem(ca[0]))
        load_cert_chain(tls, pem(client_cert), key_pem(client_key))
        ingress = SharedMtlsIngress(bind_address='127.0.0.1')
        await ingress.start()
        agents = []
        directory = Directory()
        directory.entities = {}
        routes = {}

        def log_request(scope, aic, peer_aic, body):
            if b'revoke-during-log' in body:
                directory.entities.pop(aic)

        try:
            for number, host in ((811, 'alpha.example.test'), (812, 'beta.example.test')):
                aic = new_aic(number)
                url = f'https://{host}/aip/rpc'
                server_cert, server_key = issue(aic, ca=ca, usage=ExtendedKeyUsageOID.SERVER_AUTH, dns=(host,))
                source_cert, source_key = issue(aic, ca=ca, usage=ExtendedKeyUsageOID.CLIENT_AUTH)
                material = IdentityMaterial(
                    aic=aic, certificate=pem(source_cert), private_key=key_pem(source_key),
                    server_certificate=pem(server_cert), server_private_key=key_pem(server_key),
                    trust_bundle=pem(ca[0]), acs_fingerprint=f'fixture-{number}', acs={'endPoints': [{'url': url}]})
                directory.entities[aic] = LocalEntity(aic, material, hostname=host)
                listener = SharedEntityListenerAdapter(ingress, directory, local_aic=aic,
                                                       domain_endpoint=url, max_body_bytes=4096, request_log=log_request)
                agent = WitAgent()
                agent.install(Partner(server_name=host, base_path='/aip', public_endpoint=url, listener=listener),
                              required=True)
                agents.append(agent)
                await agent.start()
                routes[host] = (aic, url, agent.context.get(DIRECT_MTLS_SERVER))

            async def request(host, authority=None, *, body=None, path='/aip/rpc', target=None, task='probe'):
                aic, url, _ = routes[host]
                if body is None:
                    cmd = wire_command(SimpleNamespace(aic=peer), SimpleNamespace(aic=target or aic), task, 'get')
                    body = json.dumps(DirectRequest(aic, url, 'rpc', {'command': cmd}).document()).encode()
                reader, writer = await asyncio.open_connection('127.0.0.1', ingress.port,
                                                               ssl=tls, server_hostname=host)
                try:
                    peer_cert = writer.get_extra_info('ssl_object').getpeercert(binary_form=True)
                    assert peer_aic_from_certificate(peer_cert) == aic
                    host_header = authority or f'Host: {host}'
                    writer.write((f'POST {path} HTTP/1.1\r\n{host_header}\r\n'
                                  f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n'
                                  'Connection: close\r\n\r\n').encode() + body)
                    await writer.drain()
                    return await asyncio.wait_for(reader.read(), 3)
                finally:
                    writer.close()
                    with suppress(ConnectionError, ssl.SSLError):
                        await writer.wait_closed()

            first, second = tuple(routes)
            assert all(server.port == ingress.port and server.serving for _, _, server in routes.values())
            for host in routes:
                reply = await request(host)
                response = HTTPResponse(SimpleNamespace(makefile=lambda *args: BytesIO(reply)))
                response.begin()
                assert response.status == 200
                assert json.loads(response.read())['error'] == {
                    'code': -32001, 'message': routes[host][0]}
            binding = replace(ingress.registry.select_for_sni(first), sni=first)
            route = binding.route
            scope = {'path': '/aip/rpc', 'method': 'POST', 'headers': [(b'host', first.encode())]}
            for value, expected in ((b'abc', 400), (b'+3', 400), (b'-3', 400), (b'', 400),
                                    (b'4097', 413), (b'9' * 5000, 413), (b'0' * 5000, None)):
                sent = []
                async def deliver_message(message):
                    sent.append(message)
                async def disconnected():
                    assert expected is None
                    return {'type': 'http.disconnect'}
                await route.adapter.deliver(
                    {**scope, 'headers': [*scope['headers'], (b'content-length', value)]},
                    disconnected, deliver_message, binding, SimpleNamespace(aic=peer))
                assert (sent[0]['status'] if sent else None) == expected
            with pytest.raises(ValueError, match='已绑定'):
                await ingress.registry.register(replace(route, aic=routes[second][0]))
            assert (await request(first, f'Host: {second}')).startswith(b'HTTP/1.1 403')
            assert (await request(first, f'Host: {first}:444')).startswith(b'HTTP/1.1 403')
            assert (await request(first, f'Host: {first}\r\nHost: {first}')).startswith(b'HTTP/1.1 400')
            assert (await request(first, body=b'x' * 4097)).startswith(b'HTTP/1.1 413')
            assert (await request(first, path='/aip-other/rpc')).startswith(b'HTTP/1.1 403')
            assert (await request(first, target=routes[second][0])).startswith(b'HTTP/1.1 403')
            for sni in ('unknown.example.test', ''):
                with pytest.raises((ConnectionError, ssl.SSLError)):
                    await asyncio.open_connection('127.0.0.1', ingress.port, ssl=tls, server_hostname=sni)

            assert (await request(first, task='revoke-during-log')).startswith(b'HTTP/1.1 403')
            async with asyncio.timeout(3):
                while routes[first][2].serving:
                    await asyncio.sleep(.02)
            assert (await request(second)).startswith(b'HTTP/1.1 200')
            await agents[0].stop()
            assert routes[second][2].serving
        finally:
            for agent in agents:
                await agent.stop()
            await ingress.stop()

    asyncio.run(check())


def test_proxy_protocol_consumes_only_trusted_headers():
    import ipaddress
    import socket
    import struct

    from avatar.protocols.transport.proxy_protocol import ProxyProtocolDecoder

    async def check(decoder, payload, source, remaining):
        loop = asyncio.get_running_loop()
        with socket.create_server(('127.0.0.1', 0)) as server, socket.socket() as upstream:
            server.setblocking(False)
            upstream.setblocking(False)
            await loop.sock_connect(upstream, server.getsockname())
            connection, _ = await loop.sock_accept(server)
            with connection:
                await loop.sock_sendall(upstream, payload)
                assert await asyncio.wait_for(decoder.source(connection), 2) == source
                assert await loop.sock_recv(connection, 1) == remaining

    source = ('192.0.2.1', 12345)
    address = socket.inet_aton(source[0]) + socket.inet_aton('192.0.2.2') + struct.pack('!HH', source[1], 443)
    v1 = b'PROXY TCP4 192.0.2.1 192.0.2.2 12345 443\r\n\x16'
    v2 = b'\r\n\r\n\x00\r\nQUIT\n\x21\x11' + struct.pack('!H', len(address)) + address + b'\x16'
    trusted = ProxyProtocolDecoder((ipaddress.ip_network('127.0.0.1/32'),))
    for payload in (v1, v2):
        asyncio.run(check(trusted, payload, source, b'\x16'))
        asyncio.run(check(ProxyProtocolDecoder(), payload, None, payload[:1]))
    asyncio.run(check(trusted, b'\x16', None, b'\x16'))
