"""跨分身协作的创建、共享、恢复与回执。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from avatar.core.db import dump, now
from avatar.core.database_access import account_database_access
from avatar.conversation.schemas import ChatRequest
from avatar.conversation.collaboration.results import confirmed_message
from avatar.protocols.tasks.dialogues import PeerDialogueTasks
from avatar.protocols.tasks.store import ManagementTaskError
from avatar.protocols.transport.peer import PeerAcpsTransport
from avatar.core.execution import AgentNeedsInput
from tests.support import (
    MODEL,
    _react_probe_call,
    _react_probe_receipt,
    current_user_id,
    login,
    saved_file,
)


def seed_wire_identities(database, *aics):

    with database.connect(write=True) as db:
        for aic in aics:
            owner = 'wire-fixture-' + aic
            db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'fixture','user','2026-12-07T00:00:00+00:00')",
                       (owner, owner))
            db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                          VALUES(?,?,'{}','{}','2026-12-07T00:00:00+00:00','2026-12-07T00:00:00+00:00','2026-12-07T00:00:00+00:00')""", (owner, aic))


def test_peer_protocol_accepts_before_generation_and_deduplicates(context,monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from avatar.protocols.tasks.dialogues import PeerDialogueTasks
    app,_,_=context;calls=[]
    seed_wire_identities(app.state.database, 'right-aic')
    owner = 'wire-fixture-right-aic'
    async def check():
        gate=asyncio.Event()
        async def answer(*args):
            calls.append(1);await gate.wait()
            return SimpleNamespace(text='peer answer',usage=None,task_action=None)
        import threading
        event_thread = threading.get_ident()
        def threaded(method):
            def call(*args, **kwargs):
                assert threading.get_ident() != event_thread
                return method(*args, **kwargs)
            return call
        for operation in ('read','write'):
            monkeypatch.setattr(app.state.database, operation, threaded(getattr(app.state.database, operation)))
        handler=PeerDialogueTasks(SimpleNamespace(database=app.state.database, executor=SimpleNamespace(answer_peer=answer)),app.state.settings)
        handler.dialogues.confirmed_message = lambda *_: None
        handler.scope=lambda *args:dict(user_id='left',target_user_id=owner,next_speaker=1,status='running')
        wire=SimpleNamespace(local_aic='right-aic',peer_aic='left-aic')
        command=dict(id='peer-command',taskId='peer-task',sessionId='peer-session',command='start')
        try:
            initial=await asyncio.wait_for(handler.handle(command,wire,owner),5)
            assert initial['status']['state']=='working'
            assert (await handler.handle(command,wire,owner))['status']['state']=='working'
            from avatar.protocols.tasks.store import ManagementTaskError
            with pytest.raises(ManagementTaskError):
                await handler.handle({**command,'id':'parallel-command'},wire,owner)
            gate.set()
            for _ in range(100):
                result=await handler.handle({**command,'id':'query','command':'get'},wire,owner)
                if result['status']['state']!='working':break
                await asyncio.sleep(.01)
            assert result['status']['state']=='awaiting-completion'
            assert result['products'][0]['dataItems'][0]['text']=='peer answer'
            assert calls==[1]
        finally:
            gate.set()
            for task in list(handler.running.values()):task.cancel()
            await asyncio.gather(*list(handler.running.values()),return_exceptions=True)
    asyncio.run(check())


def test_peer_sender_replays_postgres_command_and_tracks_changed_results(pg_database, monkeypatch):
    from contextlib import nullcontext
    from datetime import timezone
    from threading import get_ident
    from psycopg_pool import PoolClosed
    from wit.acps.aip.base import AipContext
    from avatar.protocols.transport import peer
    from avatar.protocols.transport.delegated import delegated

    event_thread = get_ident()
    def owner(settings, user_id, *, db):
        assert get_ident() != event_thread
        return {'keycloakSubject':'subject','keycloakIssuer':'issuer'}
    monkeypatch.setattr(peer, 'entity_oidc_identity', owner)
    monkeypatch.setattr(peer, 'use_local_entity', lambda entity: nullcontext())
    result = dict(id='result', taskId='task', sessionId='session', status={'state':'working'})
    final = dict(result, id='final', status={'state':'awaiting-completion','stateChangedAt':'2026-01-02T00:00:00Z'})
    ended = dict(final, id='end', status={'state':'completed','stateChangedAt':'2026-01-03T00:00:00Z'})
    rpc = AsyncMock(side_effect=[ConnectionError('lost response'), result])
    polls = AsyncMock(side_effect=[dict(result,id='poll-a'),dict(result,id='poll-b'),final,dict(final,id='same-state')])
    writes = []
    closed = False
    owner_id = 'wire-fixture-L'

    def scoped(method, write):
        def invoke(*args, **kwargs):
            assert get_ident() != event_thread
            if closed:
                raise PoolClosed('shutting down')
            writes.append(write)
            return method(*args, **kwargs)
        return invoke

    services = {peer.DIRECT_LEADER:SimpleNamespace(start_task=rpc,get_task=polls)}
    runtime = SimpleNamespace(
        settings=SimpleNamespace(),database=SimpleNamespace(read=scoped(pg_database.read,False),
                                                           write=scoped(pg_database.write,True)),
        instances={owner_id:('L', SimpleNamespace(context=services), SimpleNamespace(serving=True), 'local'),
                   'peer':('P',None,SimpleNamespace(serving=True),'remote')},
        directories={owner_id:SimpleNamespace(select=AsyncMock(return_value=object()))})
    job = {'id':'task','session_id':'session'}
    seed_wire_identities(pg_database, 'L')
    ctx = AipContext(local_aic='L',peer_aic='P')
    with pytest.raises(ConnectionError):
        asyncio.run(PeerAcpsTransport(runtime).send(job,owner_id,'peer','start','request'))
    transport = PeerAcpsTransport(runtime)
    assert asyncio.run(transport.send(job,owner_id,'peer','start','request')) == result
    with pytest.raises(ValueError, match='ID reused'):
        asyncio.run(transport.send(dict(job,id='different'),owner_id,'peer','start','request'))
    writes.clear()
    for index in range(4):
        asyncio.run(transport.send(job,owner_id,'peer','get',f'poll-{index}'))
    assert writes.count(True) == 1
    with pg_database.connect() as db:
        assert delegated(db, owner_id, ctx, 'task', session_id='session') == final
        times = db.execute('SELECT command_id,sent_at FROM agent_wire_command_times').fetchall()
        assert [(row[0],row[1].astimezone(timezone.utc).isoformat()) for row in times] == [('request', rpc.await_args.args[0]['sentAt'])]
        assert db.execute('SELECT COUNT(*) FROM agent_wire_delegated_results').fetchone()[0] == 2
    async def stop_during_rpc(*args, **kwargs):
        runtime.instances.clear()
        return ended
    polls.side_effect = stop_during_rpc
    instances = runtime.instances.copy()
    assert asyncio.run(transport.send(job,owner_id,'peer','get','last-poll')) == ended
    with pg_database.connect() as db:
        assert delegated(db, owner_id, ctx, 'task', session_id='session') == ended
    runtime.instances.update(instances)
    async def db_shutdown(*args, **kwargs):
        nonlocal closed
        closed = True
        return ended
    polls.side_effect = db_shutdown
    assert asyncio.run(transport.send(job,owner_id,'peer','get','shutdown-poll')) == ended
    first, repeated = [call.args[0] for call in rpc.await_args_list]
    assert first == repeated
    assert first['commandParams']['requester'] == {'id':'subject','issuer':'issuer'}


def test_peer_postgres_migrates_receipts_and_keeps_terminal_scope(pg_database):
    import hashlib
    import json
    from wit.acps.aip.base import AipContext
    from avatar.protocols.repository import WireRepository
    from avatar.protocols.transport.delegated import delegated, record_command, record_result

    seed_wire_identities(pg_database, 'local', 'peer')
    ctx = AipContext('local','peer')
    owner = 'wire-fixture-local'
    old_stamp = '2024-01-01T00:00:00+00:00'
    command = dict(command='start',taskId='T',sessionId='S',id='first',dataItems=['原文'])
    fields = ('command','taskId','sessionId','groupId','commandParams','dataItems','mentions')
    semantic = {k:command.get(k) for k in fields}
    digest = hashlib.sha256(json.dumps(semantic,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    with pg_database.connect(write=True) as db:
        db.execute('INSERT INTO agent_wire_command_times(user_id,local_aic,peer_aic,command_id,sent_at) VALUES(?,?,?,?,?)',
                   (owner,'local','peer','first',old_stamp))
        db.execute('INSERT INTO agent_wire_receipts(user_id,local_aic,peer_aic,command_id,fingerprint) VALUES(?,?,?,?,?)',
                   ('wire-fixture-peer','peer','local','first',digest))
        def reverse(key):
            return WireRepository.reverse_fingerprint(db, key)

        with pytest.raises(ValueError, match='ID reused'):
            record_command(db, owner, dict(command, dataItems=['changed']), ctx, reverse_fingerprint=reverse)
        assert record_command(db, owner, command, ctx, reverse_fingerprint=reverse)['sentAt'] == old_stamp
    def response(key,state,stamp):
        return dict(id=key,taskId='T',sessionId='S',status=dict(state=state,stateChangedAt=stamp))
    latest = response('new','awaiting-completion','2026-01-02T00:00:00Z')
    stale = response('old','awaiting-input','2026-01-01T12:00:00+08:00')
    terminal = response('end','completed','2026-01-03T00:00:00Z')
    group = AipContext('local','peer','another-group')
    for message in (latest,stale,terminal,dict(latest,id='too-late')):
        record_result(pg_database,owner,ctx,message)
    record_result(pg_database,owner,group,stale)
    with pytest.raises(ValueError, match='Result ID reused'):
        record_result(pg_database,owner,ctx,dict(terminal,sessionId='other'))
    with pg_database.connect() as db:
        assert delegated(db, owner, ctx,'T',session_id='S') == terminal
        assert delegated(db, owner, group,'T',session_id='S') == stale
        assert delegated(db, owner, ctx,'T',session_id='other') is None
        assert db.execute('SELECT COUNT(*) FROM agent_wire_delegated_results').fetchone()[0] == 3


def test_peer_transport_polls_accepted_task_without_resending(context):
    import asyncio
    from types import SimpleNamespace
    from avatar.protocols.transport.peer import PeerAcpsTransport
    app,_,_=context
    transport=PeerAcpsTransport(SimpleNamespace(database=app.state.database),
                                wire_id=app.state.dialogues.wire_id);operations=[]
    async def send(job,left,right,operation,command_id):
        operations.append(operation)
        return {'status':{'state':'accepted' if len(operations)==1 else 'awaiting-completion'},'products':[{'dataItems':[{'type':'text','text':'done'}]}]}
    transport.send=send
    result=asyncio.run(transport.exchange({'id':'task','session_id':'session','revision':1},'left','right'))
    assert result['text']=='done' and operations==['start','get']


@pytest.fixture
def supplemented_task(context,monkeypatch):
    from types import SimpleNamespace
    from avatar.core.db import now,dump
    app,left,right=context;service=app.state.dialogues
    users=[client.get('/api/auth/me').json()['user'] for client in (left,right)]
    with service.database.connect(write=True) as db:
        for index,user in enumerate(users):
            profile = dump({'name':['测试甲','测试乙'][index],'avatar_name':['测试甲的分身','测试乙的分身'][index]})
            db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,public_summary_json,
                last_modified_at,created_at,updated_at,identity_status) VALUES(?,?,?,?,?::jsonb,?,?,?,'active')""",
                (user['id'],'peer-'+str(index),'{}',profile,profile,now(),now(),now()))
    identifier=service.create(users[0],SimpleNamespace(target_aic='peer-1',objective='商定会议时间',request_id='task-test'))
    with service.database.connect(write=True) as db:db.execute("UPDATE agent_dialogues SET accepted=TRUE,status='paused',round_limit=1 WHERE id=?",(identifier,))
    async def no_controls(*args):pass
    monkeypatch.setattr(service.recovery,'flush_controls',no_controls)
    return service,users,identifier


def test_peer_time_retention_preserves_referenced_commands(supplemented_task):
    from avatar.contracts.db import ServiceScope
    from avatar.conversation.collaboration.repository import close_task
    from avatar.runtime.personal_aip import prune_peer_command_times

    service, users, task_id = supplemented_task
    with service.database.write(ServiceScope('Verify task owner prevents an unrelated close')) as db:
        assert close_task(db, users[1]['id'], task_id, 'wrong owner') is None
    seed_wire_identities(service.database, 'L', 'P')
    old = '2000-01-01T00:00:00+00:00'
    with service.database.connect(write=True) as db:
        for local, remote, key, stamp, task in [
                ('L','P','orphan',old,None), ('L','P','recent',now(),None),
                ('L','P','history',old,task_id), ('peer-0','peer-1','active-legacy',old,None),
                ('L','P','old-control',old,None), ('L','P','old-generation',old,None)]:
            owner = db.execute('SELECT user_id FROM avatars WHERE aic=?',(local,)).fetchone()[0]
            db.execute('INSERT INTO agent_wire_command_times(user_id,local_aic,peer_aic,command_id,sent_at,task_id) VALUES(?,?,?,?,?,?)',
                       (owner,local,remote,key,stamp,task))
        db.execute("INSERT INTO agent_wire_receipts(user_id,local_aic,peer_aic,command_id,fingerprint,document) VALUES('wire-fixture-P','P','L','old-control','hash','{}')")
        db.execute("INSERT INTO agent_wire_results(user_id,command_id,local_aic,peer_aic,session_id,task_id,state,document) VALUES('wire-fixture-P','old-generation','P','L','session','other','completed','{}')")
    prune_peer_command_times(service.database)
    with service.database.connect() as db:
        keys = {row[0] for row in db.execute('SELECT command_id FROM agent_wire_command_times')}
    assert keys == {'recent','history','active-legacy','old-control','old-generation'}


def test_prune_old_delegated_snapshots_and_unreferenced_timestamps(supplemented_task):
    from avatar.runtime.personal_aip import prune_peer_command_times
    service, _, linked = supplemented_task
    seed_wire_identities(service.database, 'L', 'other')
    old = '2000-01-01T00:00:00+00:00'
    with service.database.connect(write=True) as db:
        for task, group, session, result, state, timestamp, latest in (
            ('ended', 'group', 'a', 'ended-old', 'working', old, False),
            ('ended', 'group', 'a', 'ended-last', 'completed', old, True),
            ('ended', 'group', 'other', 'other-last', 'working', old, True),
            ('recent', '', 'a', 'recent-last', 'completed', now(), True),
            (linked, '', 'a', 'linked-old', 'working', old, False),
            (linked, '', 'a', 'linked-last', 'completed', old, True),
        ):
            db.execute('''INSERT INTO agent_wire_delegated_results(user_id,local_aic,peer_aic,group_id,
                session_id,task_id,result_id,document,is_latest,sent_at,state) VALUES('wire-fixture-L','L','P',?,?,?,?,?,?<>0,?,?)''',
                (group,session,task,result,dump({'sentAt':timestamp,'status':{'state':state}}),int(latest),timestamp,state))
        for task in ('ended','recent',linked):
            db.execute('''INSERT INTO agent_wire_command_times(user_id,local_aic,peer_aic,command_id,sent_at,task_id)
                VALUES('wire-fixture-L','L','P',?,?,?)''', (task,old,task))
        db.execute('''INSERT INTO agent_wire_command_times(user_id,local_aic,peer_aic,command_id,sent_at,task_id)
            VALUES('wire-fixture-other','other','P','other-owner',?,'ended')''', (old,))
    prune_peer_command_times(service.database)
    with service.database.connect(write=True) as db:
        assert {row[0] for row in db.execute('SELECT result_id FROM agent_wire_delegated_results')} == {
            'other-last','recent-last','linked-last'}
        assert {row[0] for row in db.execute('SELECT command_id FROM agent_wire_command_times')} == {
            'ended','recent',linked}
        db.execute("DELETE FROM agent_wire_delegated_results WHERE result_id='other-last'")
    prune_peer_command_times(service.database)
    with service.database.connect() as db:
        assert {row[0] for row in db.execute('SELECT command_id FROM agent_wire_command_times')} == {
            'recent',linked}


def test_peer_public_material_staging_reuses_verified_receipt(context, supplemented_task):
    from avatar.core.database_access import account_database_access
    from avatar.conversation.loop.peer import PeerTurn
    from avatar.conversation.loop.runtime import load_checkpoint
    from avatar.conversation.loop.public_materials import bind_public_material_tools
    from avatar.files.library.delivery import SavedMaterials
    from avatar.files.library.public import PublicMaterials

    app, _, receiver = context
    service, users, task_id = supplemented_task
    owner = users[1]['id']
    public = saved_file(receiver, '公开原件.txt', b'public')
    private = saved_file(receiver, '私有资料.txt', b'private')
    with service.database.connect(write=True) as db:
        db.execute("UPDATE attachments SET visibility='public' WHERE id=?", (public,))
        db.execute("UPDATE agent_dialogues SET status='running',next_speaker=1 WHERE id=?", (task_id,))
        task = dict(service.session_store.owned(db, users[1], task_id))

    with account_database_access(owner):
        library = SavedMaterials(app.state.chat.service.attachments, owner)

        def bind():
            run = PeerTurn.prepare(service.executor, task, owner)
            store, state = run.open()
            assert state['schema_version'] == 3
            config = {}
            bind_public_material_tools(app.state.chat, config, library, owner, state,
                                       workspace=run.workspace, task_id=task_id)
            return store, config

        store, _ = bind()
        legacy = {key:value for key,value in store.load().items() if key != 'schema_version'}
        store.save({**legacy,
            'phase':'external_handoff',
            'handoff':{'name':'send_public_material'},
            'peer_export':{'exports':[{'id':'legacy'}], 'receipts':[{'prepared_originals':[]}]},
            'history_summary':{'text':'核对旧附件'},
        })
        store, config = bind()
        migrated = asyncio.run(load_checkpoint(store))
        assert migrated['schema_version'] == 3 and migrated['trajectory'] == []
        assert migrated['legacy_summary'] == '核对旧附件' and not migrated.get('peer_export')
        turn = config['_tool_turn']
        send = turn.tools['deliver_materials'].execute
        with pytest.raises(ValueError, match='可见'):
            asyncio.run(send({'file_ids':[public]}))
        found = asyncio.run(turn.browse_materials({}))
        assert [row['file_id'] for row in found['items']] == [public]
        with pytest.raises(ValueError, match='可见'):
            asyncio.run(send({'file_ids':[private]}))
        with account_database_access(owner):
            receipt = asyncio.run(send({'file_ids':[public,public]}))
        assert 'public_files' not in store.load()
        store.merge(turn.checkpoint_patch())

        store, config = bind()
        with account_database_access(owner):
            repeated = asyncio.run(config['_tool_turn'].tools['deliver_materials'].execute({'file_ids':[public]}))
        assert receipt == repeated
        output, = store.load()['public_files']
        assert output['id'] == receipt['files'][0]['id']
        with service.database.connect() as db:
            assert PublicMaterials.validate(db, owner, output)['id'] == public
            assert not db.execute('SELECT 1 FROM chat_files WHERE id=?', (output['id'],)).fetchone()


def test_town_public_material_stages_with_marker_and_releases_outputs_on_completion(context, supplemented_task, monkeypatch):
    from avatar.core.database_access import account_database_access
    import time
    from uuid import uuid4
    from avatar.conversation.loop.store import RunStore
    from avatar.conversation.loop.temporary_tools import bind_temporary_tools
    from avatar.core.db import now
    from avatar.protocols.repository import PersonalTaskRepository
    from avatar.protocols.tasks.personal import PersonalTaskService

    app, _, receiver = context
    service, users, _ = supplemented_task
    owner = users[1]['id']
    public = saved_file(receiver, '公开原件.txt', b'public')
    scope = ('peer-1','town#public:visitor','','town-session','town-task')
    with service.database.connect(write=True) as db:
        db.execute("UPDATE attachments SET visibility='public' WHERE id=?", (public,))
        rowid = PersonalTaskRepository.start(
            db, owner, scope, 'start',
            {'id': 'working', 'sessionId': scope[3], 'sentAt': now(), 'status': {'state':'working'}},
            time.time() + 60,
        )

    chat = app.state.chat
    task_service = PersonalTaskService(chat, app.state.settings)
    files = task_service.files

    async def principal(_):
        return {'visitor_id':'visitor','anonymous':False}

    monkeypatch.setattr(task_service.public_authorization, 'authorize', principal)
    wire = SimpleNamespace(peer_aic='town',group_id='',headers={'x-avatar-access':'public'})
    command = {'taskId':'town-task','sessionId':'town-session'}
    with account_database_access(owner):
        store = RunStore(service.database, owner, 'protocol', str(rowid), 'run', uuid4().hex)
        store.acquire()
        store.merge({'schema_version':2, 'phase':'running'})
        async def run():
            async with files.workspace() as slot:
                config = {'_run_store':store}
                await bind_temporary_tools(chat, (config,'key','test\n{}',[]), {'id':owner,'aic':'peer-1'}, 'town',
                                      {'id':'town-session'}, slot, store, None, {})
                turn = config['_tool_turn']
                assert {'search_materials', 'deliver_materials'} <= turn.tools.keys()
                assert [row['file_id'] for row in (await turn.browse_materials({}))['items']] == [public]
                receipt = await turn.tools['deliver_materials'].execute({'file_ids':[public]})
                original, = turn.public_exports
                assert receipt['files'][0]['marker'] == '[[attachment:'+original['id']+']]'
                assert not config['_generated_files']
                html = {'id':str(uuid4()), 'filename':'town.html', 'data':b'<!doctype html><html>town</html>'}
                (slot/'draft').write_text('working')
                async with files.prepare(rowid, [html], [original]) as staging:
                    with service.database.connect(write=True) as db:
                        delivery, products = files.publish(db, rowid, owner, staging)
                        document = {**command,'id':'reply','sentAt':now(),'status':{'state':'awaiting-completion'},'_file_deliveries':[delivery],
                                    'products':[{'dataItems':[{'type':'text','text':'town'},*products]}]}
                        PersonalTaskRepository.save(db, owner, rowid, document, time.time()+60)
                    result = await task_service.handle({**command,'id':'get','command':'get'}, wire, owner, 'peer-1')
                    text = result['products'][0]['dataItems'][0]['text']
                    assert html['data'].decode() in text
                    stream, _ = files.download(rowid, delivery['token'], original['id'])
                    with stream:
                        assert stream.read() == b'public'
            assert list(slot.iterdir()) == []
            result = await task_service.handle({**command,'id':'complete','command':'complete'}, wire, owner, 'peer-1')
            assert result['status']['state'] == 'completed'
            assert result['products'][0]['dataItems'] == [{'type':'text','text':'town'}]
            assert not files.folder(rowid, delivery['token']).exists()
            with pytest.raises(HTTPException) as failure:
                files.download(rowid, delivery['token'], original['id'])
            assert failure.value.status_code == 404
            assert chat.service.attachments.directory.available(owner, public, len(b'public'))

        asyncio.run(run())


def test_acps_get_revalidates_saved_peer_reply(supplemented_task):
    from hashlib import sha256
    from avatar.conversation.loop.peer import PeerTurn
    from avatar.core.db import dump

    service, users, task_id = supplemented_task
    owner = users[1]['id']
    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='running',next_speaker=1 WHERE id=?", (task_id,))
        task = dict(service.session_store.owned(db, users[1], task_id))
    turn = PeerTurn.prepare(service.executor, task, owner)
    handler = PeerDialogueTasks(service, SimpleNamespace())
    handler.scope = lambda command, context, user_id, db: dict(service.session_store.owned(db, users[1], task_id))
    wire = SimpleNamespace(local_aic=task['target_aic'],peer_aic=task['own_aic'])
    command = dict(id='query',taskId=task_id,sessionId=task['session_id'],command='get')
    receipt = handler.result(command, wire, 'awaiting-completion', '已保存答复')
    delivery = dict(revision=task['revision'],speaker=owner,authority=turn.source,
                    peer_style=turn.style,workspace=turn.workspace,answer={'text':'已保存答复'},
                    reply_sha=sha256('已保存答复'.encode()).hexdigest())
    with service.database.connect(write=True) as db:
        db.execute('UPDATE agent_dialogues SET pending_file_delivery=? WHERE id=?', (dump(delivery),task_id))
        db.execute('''INSERT INTO agent_wire_results(command_id,local_aic,peer_aic,session_id,task_id,state,document,user_id)
                      VALUES(?,?,?,?,?,?,?,?)''',
                   ('reply',wire.local_aic,wire.peer_aic,task['session_id'],task_id,'awaiting-completion',dump(receipt),owner))

    assert asyncio.run(handler.handle(command, wire, owner)) == receipt
    with service.database.connect(write=True) as db:
        db.execute("UPDATE avatars SET last_modified_at='2099-01-01' WHERE user_id=?", (owner,))
    with pytest.raises(ManagementTaskError) as revoked:
        asyncio.run(handler.handle(command, wire, owner))
    assert revoked.value.code == -32009


def test_peer_polling_snapshot_tracks_viewer_history(supplemented_task,context,monkeypatch):
    from avatar.core.db import now
    service, users, identifier = supplemented_task
    app, user, other = context
    response = user.get('/api/agent-dialogues/'+identifier)
    assert response.is_success, response.text
    sid = response.json()['session_id']
    path = '/api/agent-sessions/' + sid
    response = user.get(path)
    assert response.is_success, response.text
    first = response.json()
    assert [t['id'] for t in first['task_page']['items']] == [identifier]
    assert user.get(path,params={'task_search':'absent'}).json()['task_page']['total'] == 0
    task_path = '/api/agent-dialogues/' + identifier
    assert user.get(task_path).json()['history_revision'] == first['history_revision']
    with monkeypatch.context() as patch:
        patch.setattr(service.session_store, 'task_page',
                      lambda *a, **kw: pytest.fail('compact window hydrated task sidebar'))
        for url in (path, task_path):
            response = user.get(url, params={'window': 'true'})
            assert response.is_success, response.text
            compact = response.json()
            assert compact['history_revision'] == first['history_revision']
            assert 'task_page' not in compact
            assert not compact['tasks']
            if url == task_path:
                assert compact['task']['id'] == identifier
        brief = user.get(task_path, params={'summary': 'true'}).json()
        assert brief['session_id'] == sid and brief['task']['delivery_mode'] == 'negotiation'
        assert 'messages' not in brief and 'files' not in brief['task']
    sidebar = user.get(path, params={'window':'true','task_sidebar':'true'}).json()
    assert [t['id'] for t in sidebar['task_page']['items']] == [identifier]
    assert sidebar['tasks'] == sidebar['task_page']['items']
    previous_peer = other.get(path).json()['history_revision']
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET delivery_mode='message' WHERE id=?", (identifier,))
        db.execute('''INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,speaker_role,content,usage,created_at)
                      VALUES(?,?,1,'peer-1','Peer','agent','summary text','null',?)''',(users[0]['id'],identifier,now()))
    previous = service.create(users[0], SimpleNamespace(
        target_aic='peer-1', objective='previous message', request_id='window-previous',
        delivery_mode='message'))
    with app.state.database.connect(write=True) as db:
        db.execute('''INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,speaker_role,content,usage,created_at)
                      VALUES(?,?,1,'peer-1','Peer','agent','earlier message','null',?)''',(users[0]['id'],previous,now()))
    compact = user.get(task_path, params={'window':'true'}).json()
    assert compact['id'] == sid and 'task' not in compact
    assert {row['dialogue_id'] for row in compact['messages']} == {identifier, previous}
    assert [row['dialogue_id'] for row in user.get(task_path).json()['messages']] == [identifier]
    with monkeypatch.context() as patch:
        patch.setattr(service.session_store, 'session', lambda *a, **kw: pytest.fail('compact list hydrated entire session'))
        summary = user.get('/api/agent-sessions?summary=true').json()['items'][0]
        assert summary['messages'] == [{'speaker_role':'agent','content':'earlier message'}]
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE agent_task_members SET hidden=TRUE WHERE user_id=? AND task_id=?',(users[0]['id'],identifier))
    hidden = user.get(path).json()
    assert user.get('/api/agent-sessions?summary=true').json()['items'][0]['messages'] == [
        {'speaker_role':'agent','content':'earlier message'}]
    assert user.get(task_path, params={'summary':'true'}).status_code == 404
    assert user.get(task_path, params={'window':'true'}).status_code == 404
    assert hidden['history_revision'] != first['history_revision'] and hidden['task_page']['items'] == []
    assert other.get(path).json()['history_revision'] == previous_peer
    assert user.get('/api/agent-dialogues/'+identifier).status_code == 404
    assert user.post(path+'/clear').is_success
    assert user.get(path).json()['history_revision'] != hidden['history_revision']


@pytest.mark.parametrize('side',[0,1])
def test_task_supplement_is_attributed_and_peer_replies_before_end(supplemented_task,side):
    import asyncio
    from types import SimpleNamespace
    service,users,identifier=supplemented_task
    with service.database.connect(write=True) as db:
        db.execute("INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES(?,?,?,?)",(identifier,users[side]['id'],'confirm','有空，答应老师就行'))
        service.apply_inputs(db,identifier)
    # Both viewers must see the same author, with opposite ownership.
    for index,user in enumerate(users):
        with account_database_access(user['id']):
            message=service.session_store.get(user,identifier)['messages'][-1]
        assert message['is_own']==(index==side)
        assert message['speaker_name']==['测试甲','测试乙'][side]
    # Legacy rows without speaker_user_id still resolve by the task's original AIC.
    with service.database.connect(write=True) as db:
        db.execute('UPDATE agent_dialogue_messages SET speaker_user_id=NULL WHERE dialogue_id=?',(identifier,))
    with account_database_access(users[1-side]['id']):
        legacy=service.session_store.get(users[1-side],identifier)['messages'][-1]
    assert not legacy['is_own'] and legacy['speaker_name']==['测试甲','测试乙'][side]
    speakers=[]
    async def exchange(job,peer_id,speaker_id):
        speakers.append(speaker_id)
        text='我有空，请转告对方' if len(speakers)==1 else '收到，会议时间确认'
        return {'text':text,'task_action':{'name':'end_task','arguments':{'content':text,'reason':'已确认'}},'usage':None}
    service.transport=SimpleNamespace(exchange=exchange)
    async def advance():
        with service.database.connect(write=True) as db:
            db.execute("UPDATE agent_dialogues SET status='running' WHERE id=?",(identifier,))
            job=dict(db.execute('SELECT * FROM agent_dialogues WHERE id=?',(identifier,)).fetchone())
        await service.executor.turn(job)
    asyncio.run(advance())
    with service.database.connect() as db:
        task=dict(db.execute('SELECT * FROM agent_dialogues WHERE id=?',(identifier,)).fetchone())
        last=db.execute('SELECT state,task_action FROM agent_dialogue_messages WHERE dialogue_id=? ORDER BY id DESC LIMIT 1',(identifier,)).fetchone()
        assert task['status']=='queued' and last['state']=='queued' and last['task_action']=='send_message'
        assert not db.execute('SELECT 1 FROM agent_protocol_controls WHERE task_id=?',(identifier,)).fetchone()
    asyncio.run(advance())
    with service.database.connect() as db:
        assert db.execute('SELECT status FROM agent_dialogues WHERE id=?',(identifier,)).fetchone()[0]=='ended'
    assert speakers==[users[side]['id'],users[1-side]['id']]


def test_task_supplement_during_final_answer_keeps_task_running(supplemented_task):
    import asyncio
    from types import SimpleNamespace
    service,users,identifier=supplemented_task
    async def exchange(*args):
        with service.database.connect(write=True) as db:
            db.execute("INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES(?,?,?,?)",(identifier,users[1]['id'],'late','改成四点'))
        return {'text':'原时间已确认','task_action':{'name':'end_task','arguments':{'content':'原时间已确认','reason':'完成'}}}
    service.transport=SimpleNamespace(exchange=exchange)
    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='running' WHERE id=?",(identifier,))
        job=dict(db.execute('SELECT * FROM agent_dialogues WHERE id=?',(identifier,)).fetchone())
    asyncio.run(service.executor.turn(job))
    with service.database.connect() as db:
        task=db.execute('SELECT status,next_speaker FROM agent_dialogues WHERE id=?',(identifier,)).fetchone()
        assert tuple(task)==('queued',1)
        assert not db.execute("SELECT 1 FROM agent_dialogue_messages WHERE dialogue_id=? AND state='ended'",(identifier,)).fetchone()


def test_task_supplement_requires_actual_peer_reply_not_empty_end(supplemented_task):
    import asyncio
    from types import SimpleNamespace
    from avatar.core.db import now
    service,users,identifier=supplemented_task
    with service.database.connect(write=True) as db:
        db.execute("INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES(?,?,?,?)",(identifier,users[0]['id'],'confirm','有空'))
        service.apply_inputs(db,identifier)
        db.execute("INSERT INTO agent_dialogue_messages(user_id,dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at) VALUES(?,?,2,'peer-0','测试甲的分身','本人已确认有空','null',?)",(users[0]['id'],identifier,now()))
        db.execute("UPDATE agent_dialogues SET status='running',next_speaker=1 WHERE id=?",(identifier,))
        job=dict(db.execute('SELECT * FROM agent_dialogues WHERE id=?',(identifier,)).fetchone())
    async def exchange(*args):return {'text':'','task_action':{'name':'end_task','arguments':{'reason':'结束'}}}
    service.transport=SimpleNamespace(exchange=exchange)
    with pytest.raises(HTTPException) as error:asyncio.run(service.executor.turn(job))
    assert error.value.status_code==502
    with service.database.connect() as db:
        assert db.execute('SELECT status FROM agent_dialogues WHERE id=?',(identifier,)).fetchone()[0]!='ended'


# Peer request receipts cover the public creation, supplement and session routes

@pytest.fixture
def peers(context, monkeypatch):
    app, actor, peer = context
    with app.state.database.connect(write=True) as db:
        for row in db.execute('SELECT id,username FROM users').fetchall():
            db.execute('INSERT INTO avatars(user_id,aic,profile,certificate,last_modified_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                       (row['id'], row['username'], '{}', '{}', now(), now(), now()))
    monkeypatch.setattr(app.state.dialogues.intent, 'requires_confirmation', AsyncMock(return_value=False))
    return app, actor, peer


@pytest.fixture
def unrelated_peer(peers, request):
    from fastapi.testclient import TestClient

    app, _, _ = peers
    client = TestClient(app)
    request.addfinalizer(client.close)
    created = client.post('/api/auth/register', json={
        'username': 'peer-outsider', 'password': 'outsider-password123',
        'student_id': '20260002', 'email': 'peer-outsider@example.com', 'phone': '13800000002',
    })
    assert created.status_code == 201, created.text
    login(client, 'peer-outsider', 'outsider-password123')
    return client


@pytest.fixture
def public_peers(peers):
    app, _, _ = peers
    with app.state.database.connect(write=True) as db:
        profile = {'avatar_name': 'Public admin', 'visibility': {'avatar_name': 'public'}}
        db.execute("UPDATE avatars SET profile=?,public_summary_json=?::jsonb,is_published=TRUE,avatar_name=? WHERE aic='admin'",
                   (dump(profile),dump({'avatar_name':'Public admin'}),'Public admin'))
    return peers


def test_peer_directory_preferences_and_membership_http(public_peers, unrelated_peer):
    _, actor, peer = public_peers
    settings = '/api/agent-dialogue-settings'
    changed = actor.put(settings, json={'max_rounds': 4})
    assert changed.status_code == 200 and changed.json() == {'max_rounds': 4}, changed.text
    assert actor.get(settings).json() == {'max_rounds': 4}
    assert unrelated_peer.get(settings).json() == {'max_rounds': 10}
    targets = actor.get('/api/agent-dialogues/targets')
    assert targets.status_code == 200 and [item['aic'] for item in targets.json()] == ['admin'], targets.text

    created = actor.post('/api/agent-dialogues', json={
        'target_aic': 'admin', 'objective': 'route directory', 'request_id': 'route-directory',
    })
    assert created.status_code == 202, created.text
    task_id = created.json()['id']
    detail = actor.get(f'/api/agent-dialogues/{task_id}')
    assert detail.status_code == 200, detail.text
    session_id = detail.json()['session_id']
    session = f'/api/agent-sessions/{session_id}'
    assert actor.get('/api/agent-dialogues').json()[0]['id'] == session_id
    assert unrelated_peer.get('/api/agent-dialogues').json() == []
    assert unrelated_peer.get('/api/agent-sessions').json()['items'] == []
    assert unrelated_peer.get(session).status_code == 404
    assert unrelated_peer.get(session + '/tasks').status_code == 404
    assert unrelated_peer.post(session + '/messages', json={
        'request_id': 'outside-message', 'message': 'unrelated message',
    }).status_code == 404
    page = peer.get(session + '/tasks')
    assert page.status_code == 200 and [item['id'] for item in page.json()['items']] == [task_id], page.text
    assert unrelated_peer.put(session + '/auto-accept', json={'enabled': True}).status_code == 404
    accept = peer.put(session + '/auto-accept', json={'enabled': True})
    assert accept.status_code == 200 and accept.json() == {'auto_accept': True}, accept.text
    assert actor.get(session).json()['auto_accept'] is False
    assert peer.get(session).json()['auto_accept'] is True


def test_peer_task_lifecycle_http(peers, unrelated_peer):
    app, actor, peer = peers
    body = {'target_aic': 'admin', 'objective': 'route lifecycle', 'request_id': 'route-rejection'}
    rejected = actor.post('/api/agent-dialogues', json=body)
    assert rejected.status_code == 202, rejected.text
    path = '/api/agent-dialogues/' + rejected.json()['id']
    assert unrelated_peer.post(path + '/reject').status_code == 404
    assert actor.post(path + '/reject').status_code == 403
    response = peer.post(path + '/reject')
    assert response.status_code == 200 and response.json()['task']['rejected'], response.text
    assert actor.get(path).json()['task']['status'] == 'ended'

    created = actor.post('/api/agent-dialogues', json={**body, 'request_id': 'route-lifecycle'})
    assert created.status_code == 202, created.text
    task_id = created.json()['id']
    path = '/api/agent-dialogues/' + task_id
    assert unrelated_peer.get(path).status_code == 404
    for action in ('accept', 'cancel', 'confirm', 'end'):
        assert unrelated_peer.post(path + '/' + action).status_code == 404, action
    assert unrelated_peer.post(path + '/resume', json={'request_id': 'outsider'}).status_code == 404
    assert unrelated_peer.delete(path).status_code == 404
    accepted = peer.post(path + '/accept')
    assert accepted.status_code == 200 and accepted.json()['task']['status'] == 'queued', accepted.text
    with app.state.database.connect(write=True) as db:
        db.execute("""UPDATE agent_dialogues SET status='awaiting_input',confirmation_required=1
            WHERE id=?""", (task_id,))
    assert peer.post(path + '/confirm').status_code == 403
    confirmed = actor.post(path + '/confirm')
    assert confirmed.status_code == 200 and confirmed.json()['task']['status'] == 'queued', confirmed.text
    paused = peer.post(path + '/cancel')
    assert paused.status_code == 200 and paused.json()['task']['status'] == 'paused', paused.text
    ended = actor.post(path + '/end')
    assert ended.status_code == 200 and ended.json()['task']['status'] == 'ended', ended.text
    deleted = actor.delete(path)
    assert deleted.status_code == 200 and deleted.json() == {'deleted': True, 'memory_retained': True}, deleted.text
    assert actor.get(path).status_code == 404
    assert peer.get(path).json()['task']['status'] == 'ended'


def test_peer_draft_and_intent_http(public_peers, unrelated_peer):
    app, actor, peer = public_peers
    created = actor.post('/api/agent-dialogues', json={
        'target_aic': 'admin', 'objective': 'retry after a delivery timeout', 'request_id': 'route-retry',
    })
    assert created.status_code == 202, created.text
    task_id = created.json()['id']
    detail = actor.get(f'/api/agent-dialogues/{task_id}')
    session_id = detail.json()['session_id']
    task_draft = f'/api/agent-sessions/{session_id}/task-draft'
    body = {'request_id': 'route-draft', 'message': 'editable task'}
    assert unrelated_peer.post(task_draft, json=body).status_code == 404
    editable = actor.post(task_draft, json=body)
    assert editable.status_code == 200 and editable.json()['status'] == 'editing', editable.text
    assert editable.json()['objective'] == 'editable task'

    owner = current_user_id(actor)
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='failed',retry_until='1970-01-01T00:00:01Z' WHERE id=?", (task_id,))
        pending = app.state.dialogues.intent.save_draft(
            db, owner, editable.json()['conversation_id'], {'objective': 'choose and submit'},
        )
    retry = f'/api/agent-dialogues/{task_id}/retry-draft'
    retry_body = {'request_id': 'route-retry-draft'}
    assert unrelated_peer.post(retry, json=retry_body).status_code == 404
    assert peer.post(retry, json=retry_body).status_code == 403
    reopened = actor.post(retry, json=retry_body)
    assert reopened.status_code == 200 and reopened.json()['retry_of'] == task_id, reopened.text

    path = '/api/agent-intents/' + pending['id']
    choice = {'delivery_mode': 'negotiation'}
    confirmation = {'target_aic': 'admin', 'objective': 'chosen task'}
    for suffix in ('', '/targets'):
        assert unrelated_peer.get(path + suffix).status_code == 404, suffix
    assert unrelated_peer.post(path + '/choose', json=choice).status_code == 404
    assert unrelated_peer.post(path + '/confirm', json=confirmation).status_code == 404
    assert unrelated_peer.post(path + '/cancel').status_code == 404
    assert actor.get(path).json()['status'] == 'pending'
    targets = actor.get(path + '/targets', params={'search': 'admin'})
    assert targets.status_code == 200 and [item['aic'] for item in targets.json()['items']] == ['admin'], targets.text
    chosen = actor.post(path + '/choose', json=choice)
    assert chosen.status_code == 200 and chosen.json()['status'] == 'editing', chosen.text
    receipt = actor.post(path + '/confirm', params={'receipt_only': 'true'}, json=confirmation)
    assert receipt.status_code == 200 and set(receipt.json()) == {'id', 'session_id'}, receipt.text
    assert receipt.json()['session_id'] == session_id
    submitted = actor.post(path + '/confirm', json=confirmation)
    assert submitted.status_code == 200 and submitted.json()['task']['objective'] == 'chosen task', submitted.text
    assert submitted.json()['id'] == receipt.json()['id']
    assert actor.get(path).json()['status'] == 'confirmed'
    cancelled = actor.post('/api/agent-intents/' + reopened.json()['id'] + '/cancel')
    assert cancelled.status_code == 200 and cancelled.json()['status'] == 'cancelled', cancelled.text


def test_peer_session_history_http(peers, unrelated_peer):
    app, actor, peer = peers
    saved = actor.put('/api/me/model-settings', json={'model_config_input': MODEL})
    assert saved.status_code == 200, saved.text
    created = actor.post('/api/agent-dialogues', json={
        'target_aic': 'admin', 'objective': 'session history', 'request_id': 'route-history',
    })
    assert created.status_code == 202, created.text
    task_id = created.json()['id']
    detail = actor.get(f'/api/agent-dialogues/{task_id}').json()
    path = '/api/agent-sessions/' + detail['session_id']
    owner = current_user_id(actor)
    with app.state.database.connect(write=True, account_scope=owner) as db:
        db.execute("""INSERT INTO agent_dialogue_messages
            (user_id,dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at)
            VALUES (?,?,1,'tester','tester','preserve original','null',?)""", (owner, task_id, now()))

    records = '/api/records/dialogues'
    for member in (actor, peer):
        response = member.get(records, params={'search': 'session history', 'offset': 99})
        assert response.status_code == 200 and response.json()['offset'] == 0
        assert [row['id'] for row in response.json()['items']] == [task_id]
    assert unrelated_peer.get(records).json()['items'] == []
    assert unrelated_peer.get(path, params={'window':'true'}).status_code == 404
    assert unrelated_peer.get(f'/api/agent-dialogues/{task_id}', params={'summary':'true'}).status_code == 404

    params = {'task_id': task_id}
    assert unrelated_peer.get(path + '/compact', params=params).status_code == 404
    assert unrelated_peer.post(path + '/compact', params=params, json={'focus': 'original'}).status_code == 404
    assert unrelated_peer.post(path + '/clear').status_code == 404
    assert unrelated_peer.post(path + '/tasks/delete-all').status_code == 404
    assert unrelated_peer.delete(path).status_code == 404
    usage = actor.get(path + '/compact', params=params)
    assert usage.status_code == 200 and usage.json()['used_tokens'] > 0, usage.text
    compacted = actor.post(path + '/compact', params=params, json={'focus': 'original'})
    assert compacted.status_code == 200 and compacted.json()['compressed'] is True, compacted.text
    with app.state.database.connect() as db:
        assert db.execute('SELECT content FROM agent_dialogue_messages WHERE dialogue_id=?', (task_id,)).fetchone()[0] == 'preserve original'
        assert db.execute('SELECT summary FROM agent_task_members WHERE task_id=? AND user_id=?',
                          (task_id, current_user_id(actor))).fetchone()[0]
    assert actor.post(path + '/clear').json() == {'cleared': True}

    assert actor.post(f'/api/agent-dialogues/{task_id}/end').status_code == 200
    assert actor.get(records).json()['items'] == []
    assert [row['id'] for row in peer.get(records).json()['items']] == [task_id]
    deleted = actor.post(path + '/tasks/delete-all')
    assert deleted.status_code == 200 and deleted.json() == {'deleted': 1, 'sessions': 0}, deleted.text
    assert actor.get(f'/api/agent-dialogues/{task_id}').status_code == 404
    assert peer.get(f'/api/agent-dialogues/{task_id}').status_code == 200
    assert unrelated_peer.post('/api/agent-sessions/delete-all').json() == {'deleted': 0, 'sessions': 0}
    history = actor.post('/api/agent-sessions/delete-all')
    assert history.status_code == 200 and history.json() == {'deleted': 0, 'sessions': 1}, history.text
    assert actor.get(path).status_code == 404
    assert peer.get(path).status_code == 200
    assert peer.delete(path).json() == {'cleared': True}
    assert peer.get(path).status_code == 404



def test_member_settings_and_shared_file_lock_their_respective_owners(peers, monkeypatch):
    from avatar.api.chat_file_routes import remove
    from avatar.core import postgres
    from avatar.core.database_access import account_database_access

    app, actor, peer = peers
    db = app.state.database
    sessions = app.state.dialogues.session_store
    files = app.state.chat.chat_files
    first = actor.get('/api/auth/me').json()['user']
    second = peer.get('/api/auth/me').json()['user']
    task = actor.post('/api/agent-dialogues',json={'target_aic':'admin','objective':'scope','request_id':'scope'}).json()['id']
    with db.connect(write=True) as tx:
        sid = tx.execute('SELECT session_id FROM agent_dialogues WHERE id=?',(task,)).fetchone()[0]
        shared = app.state.dialogues.resources.workspace(tx,first['id'],sid)
        tx.execute("""INSERT INTO chat_files(id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at)
            VALUES('scoped-file',?,?,'test.txt','text/plain',1,'ready',?)""",(first['id'],shared,now()))
    path = files.directory.path(first['id'],shared,'scoped-file.blob',create=True)
    path.write_bytes(b'x')
    original = postgres.lock_schema_transaction
    def bounded(raw, *args, **kwargs):
        raw.execute("SET LOCAL lock_timeout='500ms'")
        original(raw,*args,**kwargs)
    monkeypatch.setattr(postgres,'lock_schema_transaction',bounded)
    with db.connect(write=True, account_scope=first['id']), account_database_access(second['id']):
        assert sessions.auto_accept(second,sid,True)['auto_accept']
        sessions.session(second,sid)
    with db.connect() as tx:
        private = tx.execute("""SELECT c.user_id FROM agent_session_members m JOIN chat_conversations c
            ON c.id=m.resource_conversation_id WHERE m.session_id=? AND m.user_id=?""",(sid,second['id'])).fetchone()
        assert private[0] == second['id']
    with account_database_access('not-a-member'), pytest.raises(HTTPException) as denied:
        remove(shared,'scoped-file',SimpleNamespace(app=app),{'id':'not-a-member'})
    assert denied.value.status_code == 404 and path.exists()
    with db.connect(write=True, account_scope=second['id']), account_database_access(second['id']):
        remove(shared,'scoped-file',SimpleNamespace(app=app),second)
    assert not path.exists()


def test_shared_file_promotions_are_owned_by_each_viewer(peers):
    from avatar.core.database_access import account_database_access

    app, actor, peer = peers
    users = [client.get('/api/auth/me').json()['user'] for client in (actor, peer)]
    resources = app.state.dialogues.resources
    files = app.state.chat.chat_files
    task_id = actor.post('/api/agent-dialogues',json={'target_aic':'admin','objective':'share','request_id':'share'}).json()['id']
    with app.state.database.connect(write=True) as tx:
        task = dict(tx.execute('SELECT * FROM agent_dialogues WHERE id=?',(task_id,)).fetchone())
        workspace = resources.workspace(tx,users[0]['id'],task['session_id'],task_id)
    with account_database_access(users[0]['id']):
        item, = asyncio.run(files.upload(users[0],workspace,'shared.txt',b'one original'))['items']
    with app.state.database.connect(write=True) as tx:
        resources.share(tx, users[0], task_id, [item['id']])
    promoted = []
    for user in users:
        with account_database_access(user['id']):
            result = asyncio.run(files.promote(user,workspace,item['id'],'','private'))
        promoted.append(result['attachment_id'])
    assert len(set(promoted)) == 2
    with app.state.database.connect() as tx:
        for user, identifier in zip(users,promoted,strict=True):
            cards = resources.metadata_many(tx,[task],user['id'])
            assert cards[task_id][0]['promoted_id'] == identifier
            assert resources.metadata_many(tx,[task],user['id'],workspace=workspace) == cards
            with account_database_access(user['id']):
                assert files.list(user['id'],workspace)[0]['promoted_id'] == identifier
        assert tx.execute('SELECT promoted_id FROM chat_files WHERE id=?',(item['id'],)).fetchone()[0] == promoted[0]

    dialogue_service = app.state.dialogues

    def deliver(identifier, file_id, *, ordinary=False):
        with app.state.database.connect(write=True) as tx:
            tx.execute("UPDATE chat_files SET origin='generated' WHERE id=?", (file_id,))
            tx.execute("UPDATE agent_dialogues SET status='running',accepted=TRUE WHERE id=?", (identifier,))
            job = dict(tx.execute('SELECT * FROM agent_dialogues WHERE id=?', (identifier,)).fetchone())
        speaker = {'user_id': users[0]['id'], 'aic': job['own_aic'], 'profile': '{}'}
        receiver = {'user_id': users[1]['id'], 'aic': job['target_aic']}
        result = {'text': 'file', 'usage': None}
        if not ordinary:
            result['task_action'] = {'name': 'send_message', 'arguments': {'content': 'file'}}
        assert dialogue_service.executor.deliver(job, speaker, receiver, result) is False
        with app.state.database.connect() as tx:
            row = tx.execute("""SELECT a.message_id FROM agent_task_files a JOIN agent_dialogue_messages m
                ON m.id=a.message_id AND m.dialogue_id=a.task_id WHERE a.task_id=? AND a.file_id=?""",
                (identifier, file_id)).fetchone()
            assert row is not None
            return row['message_id']

    message_id = deliver(task_id, item['id'])
    task_url = f'/api/agent-dialogues/{task_id}'
    link = f'[shared](/api/conversations/{workspace}/files/{item["id"]})'
    with app.state.database.connect(write=True) as tx:
        tx.execute('UPDATE agent_dialogue_messages SET content=? WHERE id=?', (link,message_id))
    for viewer in (actor,peer):
        window = viewer.get(task_url,params={'window':'true'}).json()
        legacy = viewer.get(task_url).json()
        assert window['task']['files'] == legacy['task']['files']
        assert window['messages'][0]['content'] == legacy['messages'][0]['content'] == link
    original = files.directory.path(users[0]['id'], workspace, item['id'] + '.blob')
    assert original.read_bytes() == b'one original'
    with app.state.database.connect(write=True) as tx:
        tx.execute("UPDATE agent_dialogues SET status='ended',expires_at='2000-01-01' WHERE id=?", (task_id,))
        resources.sync_task_expiry(tx, task_id)
        assert tx.execute("SELECT expires_at='2000-01-01' FROM chat_files WHERE id=?", (item['id'],)).fetchone()[0]
        with pytest.raises(HTTPException) as expired:
            files.owned(tx, users[1]['id'], workspace, item['id'])
        assert expired.value.status_code == 410
    resources.cleanup()
    assert not original.exists()
    with app.state.database.connect() as tx:
        assert tx.execute("SELECT 1 FROM agent_task_files WHERE task_id=?", (task_id,)).fetchone() is None
        expired_task = dict(tx.execute('SELECT * FROM agent_dialogues WHERE id=?', (task_id,)).fetchone())
        for user in users:
            card, = resources.metadata_many(tx, [expired_task], user['id'])[task_id]
            assert (card['id'], card['message_id'], card['expired']) == (item['id'], message_id, True)
    for user, identifier in zip(users, promoted, strict=True):
        assert files.attachments.directory.available(user['id'], identifier, len(b'one original'))
    for viewer in (actor,peer):
        assert viewer.get(task_url,params={'window':'true'}).json()['task']['files'][0]['expired'] is True

    with account_database_access(users[0]['id']):
        ordinary = dialogue_service.create(users[0], SimpleNamespace(
            target_aic='admin', objective='message', request_id='share-message', delivery_mode='message'))
    with app.state.database.connect(write=True) as tx:
        shared_session = resources.workspace(tx, users[0]['id'], task['session_id'], ordinary)
    with account_database_access(users[0]['id']):
        item, = asyncio.run(files.upload(users[0], shared_session, 'ordinary.txt', b'ordinary'))['items']
    with app.state.database.connect(write=True) as tx:
        resources.share(tx, users[0], ordinary, [item['id']])
    assert deliver(ordinary, item['id'], ordinary=True) != message_id
    with app.state.database.connect() as tx:
        assert tx.execute("SELECT COUNT(*) FROM agent_notifications WHERE task_id=? AND dedupe_key LIKE 'message:%'"
                          " AND dedupe_key<>'message:None'", (ordinary,)).fetchone()[0] == 1


def test_contact_tool_requires_confirmation_and_rejects_foreign_files(peers, monkeypatch):

    app, actor, peer = peers
    assert actor.put('/api/me/model-settings', json={'model_config_input': MODEL}).status_code == 200
    user = actor.get('/api/auth/me').json()['user']
    parent = actor.post('/api/conversations', json={'channel': 'assistant'}).json()
    own_file = saved_file(actor, 'mine.txt', b'my notes')
    other_file = saved_file(peer, 'other.txt', b'private notes')
    ticks = []

    async def stream(config, key, system, history, message):
        ticks.append(config.get('_call_purpose'))
        observed = [row for row in history if row['role'] == 'tool' and row['tool_call_id'] == 'contact']
        if observed:
            assert observed[-1]['tool_call_id'] == 'contact'
            assert observed[-1]['is_error'] and '不可用的文件' in observed[-1]['content']
            yield {'type': 'delta', 'text': '指定附件不可用。'}
            yield {'type': 'usage', 'usage': {}, 'finish_reason': 'stop'}
            return
        active = {tool['name'] for tool in config['_tools']}
        if 'contact_avatar' not in active:
            assert 'enable_tools' in active
            yield _react_probe_receipt(_react_probe_call('contact-enable','enable_tools',{'names':['contact_avatar']}))
            return
        prompt = message or next(row['content'] for row in reversed(history) if row['role'] == 'user')
        called = {'id': 'contact', 'name': 'contact_avatar', 'arguments': {
            'target_query': 'admin', 'content': 'review notes',
            'file_ids': [other_file if 'other' in prompt else own_file],
        }}
        yield {'type': 'usage', 'usage': {}, 'tool_calls': (called,), 'finish_reason': 'tool_calls'}

    async def run(message):
        body = ChatRequest(conversation_id=parent['id'], message=message, personal=True)
        with account_database_access(user['id']):
            events = [event async for event in app.state.chat.stream(user, body)]
        assert events[-1]['type'] == 'done', events[-1]
        return events[-1]

    monkeypatch.setattr(app.state.chat.model_client, 'stream', stream)
    draft = asyncio.run(run('Share my notes for review'))['intent']
    assert draft['status'] == 'pending' and draft['conversation_id'] == parent['id']
    assert draft['requested_files'] == [{'source': 'profile', 'id': own_file}]
    denied = asyncio.run(run('Share the other notes'))
    assert denied['intent'] is None and denied['reply'] == '指定附件不可用。'
    assert 'agent_intent' not in ticks
    with app.state.database.connect() as db:
        intents = db.execute('SELECT id,status,task_id FROM agent_intents WHERE user_id=?', (user['id'],)).fetchall()
        assert [tuple(row) for row in intents] == [(draft['id'], 'pending', None)]
        assert db.execute('SELECT count(*) FROM agent_peer_sessions').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM agent_dialogues').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM agent_task_files').fetchone()[0] == 0


def test_peer_creation_limits_include_pending_and_allow_replay(peers):
    app, actor, peer = peers
    service = app.state.dialogues
    with service.database.connect() as db:
        ids = {row['username']: row['id'] for row in db.execute('SELECT username,id FROM users')}
    actor_id = next(value for name, value in ids.items() if name != 'admin')
    owner = {'id': actor_id}

    def create(key):
        return service.create(owner, SimpleNamespace(target_aic='admin', objective='start', request_id=key))

    first = create('quota-first')
    for index in range(6):
        create('quota-' + str(index))

    def last_slot(key):
        try:
            return create(key)
        except HTTPException as error:
            assert error.status_code == 429
            return None

    with ThreadPoolExecutor(2) as pool:
        assert sum(bool(item) for item in pool.map(last_slot, ['quota-left', 'quota-right'])) == 1
    assert create('quota-first') == first
    with service.database.connect() as db:
        assert db.execute("SELECT count(*) FROM agent_dialogues WHERE status='awaiting_acceptance'").fetchone()[0] == 8

    from avatar.core.database_access import account_database_access

    with account_database_access(owner['id']):
        session = service.session_store.get(owner,first)['session_id']
        expected = service.session_store.session(owner,session)
        assert service.session_store.sessions(owner)['items'] == [expected]
    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='ended' WHERE id=?", (first,))
        db.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,objective,request_id,created_at,updated_at)
            SELECT 'global-'||i,?,'admin',?,'peer','task','global-'||i,?,? FROM generate_series(1,57) i""",
            (ids['admin'],actor_id,now(),now()))
    with pytest.raises(HTTPException, match='队列已满') as full:
        create('quota-platform')
    assert full.value.status_code == 429


def test_legacy_peer_states_migrate_once_without_changing_originals(peers, postgres_schema):
    import psycopg
    from tests.test_database import seed_flat_legacy_accounts, upgrade_legacy_fixture

    fenced = '示例：\n~~~\n[任务结束] 不是状态\n~~~'
    original = '已经完成。\n[任务结束] 原因：已交付'
    with postgres_schema() as dsn, psycopg.connect(dsn) as raw, raw.transaction(force_rollback=True):
        seed_flat_legacy_accounts(raw)
        raw.execute("""
            CREATE TABLE agent_dialogues(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,own_aic TEXT NOT NULL,
                target_user_id TEXT NOT NULL,target_aic TEXT NOT NULL,objective TEXT NOT NULL,status TEXT NOT NULL,
                request_id TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,delivery_mode TEXT NOT NULL,
                agent_checkpoint TEXT);
            INSERT INTO agent_dialogues VALUES
                ('legacy','a','sender','b','admin','legacy','queued','request','2026-12-07Z','2026-12-07Z','negotiation',NULL);
            CREATE TABLE agent_dialogue_messages(id BIGSERIAL PRIMARY KEY,dialogue_id TEXT NOT NULL,turn BIGINT NOT NULL,
                speaker_aic TEXT NOT NULL,speaker_name TEXT NOT NULL,content TEXT NOT NULL,usage TEXT NOT NULL,
                created_at TEXT NOT NULL,speaker_role TEXT NOT NULL DEFAULT 'agent')
        """)
        for turn, body in enumerate((fenced, original), 1):
            raw.execute("""INSERT INTO agent_dialogue_messages(dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at)
                VALUES('legacy',%s,'admin','peer',%s,'null','2026-12-07Z')""", (turn, body))
        assert upgrade_legacy_fixture(raw)
        assert upgrade_legacy_fixture(raw) == []
        rows = raw.execute("""SELECT content,legacy_display_content,state,task_action,state_detail
            FROM agent_dialogue_messages WHERE user_id='a' AND dialogue_id='legacy' ORDER BY id""").fetchall()
        assert rows == [(fenced,None,'','',''), (original,'已经完成。','ended','end_task','已交付')]

    app, actor, _ = peers
    service = app.state.dialogues
    task = actor.post('/api/agent-dialogues',json={'request_id':'legacy','target_aic':'admin','objective':'legacy'}).json()['id']
    with service.database.connect(write=True) as db:
        owner = db.execute("UPDATE agent_dialogues SET status='queued' WHERE id=? RETURNING user_id", (task,)).fetchone()[0]
        for turn, projected in enumerate(rows, 1):
            db.execute("""INSERT INTO agent_dialogue_messages(
                user_id,dialogue_id,turn,speaker_aic,speaker_name,usage,created_at,
                content,legacy_display_content,state,task_action,state_detail)
                VALUES(?,?,?,'admin','peer','null',now(),?,?,?,?,?)""", (owner,task,turn,*projected))
    service.recovery.recover()
    service.recovery.recover()
    with service.database.connect() as db:
        assert tuple(db.execute('SELECT status,end_reason FROM agent_dialogues WHERE id=?',(task,)).fetchone()) == ('ended','已交付')
        assert db.execute('SELECT count(*) FROM agent_protocol_controls WHERE task_id=?',(task,)).fetchone()[0] == 1


def test_create_and_resume_compare_original_payload(peers):
    app, actor, peer = peers
    path = '/api/agent-dialogues'
    body = {'request_id': 'create-1', 'target_aic': 'admin', 'objective': 'original'}
    task = actor.post(path, json=body).json()['id']
    assert actor.post(path, json=body).json()['id'] == task
    for change in ({'objective': 'changed'}, {'kind': 'booking'}, {'max_rounds': 8}, {'file_ids': ['extra']}):
        assert actor.post(path, json={**body, **change}).status_code == 409
    resume = f'{path}/{task}/resume'
    extra = {'request_id': 'supplement-1', 'message': 'first'}
    assert actor.post(resume, json=extra).status_code == 200
    assert actor.post(resume, json=extra).status_code == 200
    assert actor.post(resume, json={**extra, 'file_ids': ['extra']}).status_code == 409
    assert peer.post(resume, json=extra).status_code == 200
    with app.state.database.connect(write=True) as db:
        assert db.execute('SELECT count(*) FROM agent_pending_inputs').fetchone()[0] == 2
        db.execute('DELETE FROM agent_request_receipts')
    assert actor.post(path, json=body).status_code == 409
    assert actor.post(resume, json=extra).status_code == 409


def test_session_replay_keeps_original_task_after_completion(peers):
    app, actor, _ = peers
    task = actor.post('/api/agent-dialogues', json={'request_id':'base', 'target_aic':'admin', 'objective':'start'}).json()['id']
    with app.state.database.connect() as db:
        session = db.execute('SELECT session_id FROM agent_dialogues WHERE id=?', (task,)).fetchone()[0]
    path = f'/api/agent-sessions/{session}/messages'
    body = {'request_id':'session-message', 'message':'more', 'delivery_mode':'negotiation'}
    assert actor.post(path, json=body).json()['id'] == task
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='ended', ended_at=? WHERE id=?", (now(), task))
    assert actor.post(path, json=body).json()['id'] == task
    assert actor.post(path, json={**body,'new_task':True}).status_code == 409
    with app.state.database.connect() as db:
        assert db.execute('SELECT count(*) FROM agent_dialogues').fetchone()[0] == 1


def test_approval_with_input_is_one_receipt(peers):
    app, actor, peer = peers
    task = actor.post('/api/agent-dialogues', json={'request_id':'approve-base','target_aic':'admin','objective':'start'}).json()['id']
    path = f'/api/agent-dialogues/{task}/accept'
    body = {'request_id':'approve-1','message':'ack'}
    assert actor.post(path, json=body).status_code == 403
    assert peer.post(path, json=body).status_code == 200
    assert peer.post(path, json=body).status_code == 200
    assert peer.post(path, json={**body,'message':'change'}).status_code == 409
    with app.state.database.connect() as db:
        assert db.execute('SELECT count(*) FROM agent_pending_inputs WHERE task_id=?', (task,)).fetchone()[0] == 1


def test_concurrent_supplements_classify_once_and_hidden_task_stays_hidden(peers, monkeypatch):
    import asyncio
    from avatar.api.collaboration_routes import DialogueResume
    app, actor, _ = peers
    user = actor.get('/api/auth/me').json()['user']
    body = {'request_id':'concurrent-base', 'target_aic':'admin', 'objective':'start'}
    task = actor.post('/api/agent-dialogues', json=body).json()['id']
    calls = []
    async def classify(*args):
        calls.append(1)
        await asyncio.sleep(0)
        return False
    dialogues = app.state.dialogues
    monkeypatch.setattr(dialogues.intent, 'requires_confirmation', classify)
    request = DialogueResume(request_id='same', message='extra')
    async def concurrent():
        return await asyncio.gather(dialogues.resume(user, task, request), dialogues.resume(user, task, request))
    with account_database_access(user['id']):
        assert all(row['id'] == task for row in asyncio.run(concurrent()))
    assert len(calls) == 1
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE agent_task_members SET hidden=TRUE WHERE task_id=? AND user_id=?', (task, user['id']))
    assert actor.post('/api/agent-dialogues', json=body).status_code == 404


# Peer acknowledgements survive process restarts and never invent terminal states

@pytest.mark.parametrize('action', ['complete', 'cancel'])
def test_control_receipt_survives_lost_response_and_late_generation(pg_database, action):
    seed_wire_identities(pg_database, 'receiver')
    owner = 'wire-fixture-receiver'
    wire = SimpleNamespace(local_aic='receiver', peer_aic='sender')
    async def check():
        gate = asyncio.Event()
        attempts = []
        async def answer(*args):
            attempts.append(1)
            try:
                await gate.wait()
            except asyncio.CancelledError:
                pass
            return SimpleNamespace(text='model output', usage=None, task_action=None)

        def handler():
            h = PeerDialogueTasks(SimpleNamespace(database=pg_database, confirmed_message=confirmed_message, executor=SimpleNamespace(answer_peer=answer)), SimpleNamespace())
            h.scope = lambda *args: dict(user_id='left', target_user_id=owner, next_speaker=1, status='running')
            return h

        h = handler()
        audit = AsyncMock()
        def cmd(operation, identifier):
            return dict(id=identifier, taskId='T', sessionId='S', command=operation)
        async def send(operation, identifier):
            return await h.handle(cmd(operation, identifier), wire, owner, audit=audit)

        with pytest.raises(ManagementTaskError) as missing:
            await send(action, 'missing')
        assert missing.value.code == -32001
        with pytest.raises(ManagementTaskError):
            await send('continue', 'out-of-order')
        starts = await asyncio.gather(send('start', 'generation'), send('start', 'generation'))
        assert starts[0] == starts[1] and starts[0]['status']['state'] == 'working'
        pending = list(h.running.values())[0]
        await asyncio.sleep(0)
        with pytest.raises(ManagementTaskError) as changed:
            await h.handle({**cmd('start','generation'),'dataItems':[{'type':'text','text':'changed'}]},wire,owner)
        assert changed.value.code == -32602
        with pytest.raises(ManagementTaskError) as premature:
            await send('complete', 'premature')
        assert premature.value.code == -32010
        if action == 'complete':
            gate.set()
            await pending
        receipt = await send(action, 'control')
        gate.set()
        await pending
        h = handler()
        h.recover()
        assert await send(action, 'control') == receipt
        assert (await send('get', 'read'))['status']['state'] == ('completed' if action == 'complete' else 'canceled')
        with pytest.raises(ManagementTaskError):
            await send('cancel' if action == 'complete' else 'complete', 'control')
        with pytest.raises(ManagementTaskError):
            await send('continue', 'later')
        with pg_database.connect(write=True) as db:
            db.execute('DELETE FROM agent_wire_receipts WHERE command_id=?', ('generation',))
        with pytest.raises(ManagementTaskError):
            await send('start', 'generation')
        assert (await send('get', 'read'))['status']['state'] == receipt['status']['state']
        assert attempts == [1]
        generation = [(call.args[2], call.args[3] if len(call.args)>3 else None) for call in audit.await_args_list
                      if call.args[0]['id']=='generation']
        assert generation == [('intent',None), ('outcome','awaiting-completion' if action=='complete' else 'canceled'),
                              ('rejected','rejected')]
    asyncio.run(check())


def test_peer_signed_outcomes_recover_without_repeating_business(pg_database):
    seed_wire_identities(pg_database, 'receiver')
    owner = 'wire-fixture-receiver'
    from wit.acps.aip.base import AipContext
    wire = AipContext(local_aic='receiver', peer_aic='sender')
    command = dict(id='first', taskId='T', sessionId='S', command='start')
    events = []
    fail_outcome = True
    async def audit(cmd, context, phase, state=None):
        nonlocal fail_outcome
        assert (context.local_aic, context.peer_aic) == ('receiver','sender')
        if phase == 'outcome' and fail_outcome:
            fail_outcome = False
            raise OSError('unavailable')
        events.append((cmd['id'], cmd['command'], phase, state))
    def handler():
        h = PeerDialogueTasks(SimpleNamespace(database=pg_database, confirmed_message=confirmed_message), SimpleNamespace())
        h.scope = lambda *args: dict(user_id=owner, next_speaker=0, status='running', message_prepared=True,
                                     objective='private content', shared_content='')
        return h
    async def check():
        h = handler()
        with pytest.raises(OSError):
            await h.handle(command, wire, owner, audit=audit)
        h = handler()
        from wit_acps_task_runtime import TASK_AUDIT
        agent = SimpleNamespace(context={TASK_AUDIT:audit})
        await h.retry_audits({owner:('receiver',agent,None,None)})
        assert (await h.handle(command, wire, owner, audit=audit))['status']['state'] == 'awaiting-completion'
        end = dict(command, id='end', command='complete')
        assert (await h.handle(end, wire, owner, audit=audit))['status']['state'] == 'completed'
        assert (await h.handle(end, wire, owner, audit=audit))['status']['state'] == 'completed'
        with pytest.raises(ManagementTaskError):
            await h.handle(dict(command, dataItems=[{}]), wire, owner, audit=audit)
    asyncio.run(check())
    assert events == [('first','start','intent',None), ('first','start','outcome','awaiting-completion'),
                      ('end','complete','intent',None), ('end','complete','outcome','completed'),
                      ('first','start','rejected','rejected')]


def test_peer_recovers_signed_intent_without_replaying_an_interrupted_model(pg_database):
    from avatar.conversation.collaboration.dialogues import AgentDialogues

    seed_wire_identities(pg_database, 'receiver')
    owner = 'wire-fixture-receiver'
    wire = SimpleNamespace(local_aic='receiver', peer_aic='sender')
    command = dict(id='first', taskId='T', sessionId='S', command='start')
    async def check():
        started = asyncio.Event()
        async def answer(*args):
            started.set()
            await asyncio.Future()
        h = PeerDialogueTasks(SimpleNamespace(database=pg_database, confirmed_message=confirmed_message,
                            protocol_task=AgentDialogues.protocol_task, executor=SimpleNamespace(answer_peer=answer)), SimpleNamespace())
        h.scope = lambda *args: dict(user_id='left', target_user_id=owner, next_speaker=1, status='running')
        with pytest.raises(OSError):
            await h.handle(command, wire, owner, audit=AsyncMock(side_effect=OSError('unavailable')))
        assert not started.is_set()
        audit = AsyncMock()
        await h.flush_audits('receiver', audit)
        await h.handle(command, wire, owner, audit=audit)
        await asyncio.wait_for(started.wait(), 1)
        await h.stop('receiver', audit=audit)
        assert (await h.handle(command, wire, owner, audit=audit))['status']['state'] == 'failed'
        assert [(call.args[0]['id'], *call.args[2:]) for call in audit.await_args_list] == [
            ('first','intent'), ('first','outcome','interrupted')]
    asyncio.run(check())


def test_control_delivery_only_visits_participating_direction(context):
    app, _, _ = context
    # Seed only the inbound leg, as happens when a task ends after its first speaker.
    uid, aic = 'wire-fixture-receiver-aic', 'receiver-aic'
    seed_wire_identities(app.state.database, aic)
    with app.state.database.connect(write=True) as db:
        db.execute('INSERT INTO agent_wire_results(user_id,command_id,local_aic,peer_aic,session_id,task_id,state,document) VALUES(?,?,?,?,?,?,?,?)',
                   (uid, 'turn', aic, 'other-aic', 'S', 'T', 'awaiting-completion', '{}'))
    transport = PeerAcpsTransport(SimpleNamespace(database=app.state.database))
    sent = []
    async def record(job, leader, partner, operation, command_id):
        sent.append((leader, partner, operation, command_id))
        return {'status': {'state': 'completed'}, 'taskId':job['id'], 'sessionId':job['session_id']}
    transport.send = record
    job = dict(id='T',session_id='S',own_aic='other-aic',target_aic=aic)
    asyncio.run(transport.complete(job, 'other-user', uid))
    asyncio.run(transport.complete(job, 'other-user', uid))
    assert len(sent) == 2 and sent[0] == sent[1] and sent[0][:3] == ('other-user',uid,'complete')


def test_competing_terminal_commands_across_workers(pg_database):
    seed_wire_identities(pg_database, 'receiver')
    wire = SimpleNamespace(local_aic='receiver', peer_aic='sender')
    barrier = Barrier(2)
    with pg_database.connect(write=True) as db:
        db.execute('INSERT INTO agent_wire_results(user_id,command_id,local_aic,peer_aic,session_id,task_id,state,document) VALUES(?,?,?,?,?,?,?,?)',
                   ('wire-fixture-receiver','generation','receiver','sender','S','T','awaiting-completion','{}'))

    def deliver(action):
        handler = PeerDialogueTasks(SimpleNamespace(database=pg_database), SimpleNamespace())
        handler.scope = lambda *args: {}
        command = dict(id=action, taskId='T', sessionId='S', command=action)
        barrier.wait(timeout=10)
        try:
            return asyncio.run(handler.handle(command,wire,'wire-fixture-receiver'))['status']['state']
        except ManagementTaskError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(deliver, ['complete','cancel']))
    with pg_database.connect() as db:
        state = db.execute('SELECT state FROM agent_wire_results').fetchone()[0]
        assert db.execute('SELECT count(*) FROM agent_wire_receipts').fetchone()[0] == 1
    assert state in ('completed','canceled') and set(states) == {state,-32010}


def test_control_requires_matching_ack_for_each_direction(context):
    app, _, _ = context
    database = app.state.database
    transport = PeerAcpsTransport(SimpleNamespace(database=database))
    job = dict(id='T', session_id='S', own_aic='A', target_aic='B')
    seed_wire_identities(database, 'A', 'B')
    with database.connect(write=True) as db:
        for local, peer in [('A','B'),('B','A')]:
            db.execute('INSERT INTO agent_wire_results(user_id,command_id,local_aic,peer_aic,session_id,task_id,state,document) VALUES(?,?,?,?,?,?,?,?)',
                       ('wire-fixture-'+local,'turn',local,peer,'S','T','awaiting-completion','{}'))
    sent = []
    async def send(job, leader, partner, operation, command_id):
        sent.append((leader,command_id))
        session = 'stale' if len(sent) == 2 else 'S'
        return {'status':{'state':'completed'}, 'sessionId':session,'taskId':'T'}
    transport.send = send
    with pytest.raises(HTTPException) as stale:
        asyncio.run(transport.complete(job,'wire-fixture-A','wire-fixture-B'))
    assert stale.value.status_code == 502
    asyncio.run(transport.complete(job,'wire-fixture-A','wire-fixture-B'))
    assert len(sent) == 4 and sent[:2] == sent[2:] and sent[0] != sent[1]
    with pytest.raises(HTTPException):
        asyncio.run(transport.complete({**job,'target_aic':'changed'},'wire-fixture-A','wire-fixture-B'))


@pytest.mark.parametrize('operation',['cleanup','authority'])
def test_peer_shutdown_drains_work_before_database_close(operation):
    from threading import Event
    from avatar.core.execution import check_execution_async, execution_guard
    from avatar.conversation.collaboration.recovery import PeerRecovery

    async def check():
        entered, release = Event(), Event()
        order = []
        def cleanup():
            entered.set()
            assert release.wait(5)
            order.append('cleanup finished')

        recovery = PeerRecovery(SimpleNamespace(database=None,resources=None,transport=None,close_record=None),{})
        recovery.recover = lambda: None
        recovery.cleanup = cleanup
        recovery.worker = recovery.control_loop = asyncio.Event().wait

        async def lifespan():
            try:
                if operation == 'cleanup':
                    await recovery.run()
                else:
                    with execution_guard(cleanup):
                        await check_execution_async()
            finally:
                order.append('database closed')

        task = asyncio.create_task(lifespan())
        try:
            assert await asyncio.to_thread(entered.wait,3)
            task.cancel()
            done, _ = await asyncio.wait({task},timeout=.1)
            assert not done
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and order == ['cleanup finished','database closed']
    asyncio.run(check())


def test_peer_scheduler_recovers_database_without_replaying_sends(monkeypatch):
    from collections import Counter
    from psycopg import OperationalError
    from psycopg_pool import PoolTimeout
    from avatar.conversation.collaboration import recovery as module

    attempts = Counter()
    def fail_first(name,error,result=None):
        attempts[name] += 1
        if attempts[name] == 1:
            raise error
        return result

    async def check():
        async def turn(job):
            attempts['turn'] += 1
            raise HTTPException(502,'unknown response')
        async def deliver(*args):
            attempts['control'] += 1
        recovery = module.PeerRecovery(SimpleNamespace(database=None,resources=None,
            transport=lambda:SimpleNamespace(complete=deliver),close_record=None,turn=turn),{})
        job = {'id':'task','revision':0,'error':'','status':'queued','retry_until':0}
        control = {'task_id':'task','action':'complete','user_id':'a','target_user_id':'b'}
        recovery.recover = lambda: fail_first('recover',PoolTimeout())
        recovery.claim = lambda *args: fail_first('claim',OperationalError(),job)
        recovery.claim_control = lambda *args: fail_first('claim_control',PoolTimeout(),control)
        recovery.record_failure = lambda *args: fail_first('record_failure',OperationalError())
        recovery.finish_control = lambda *args: fail_first('finish_control',OperationalError())
        async def worker():
            if not attempts['worker']:
                attempts['worker'] += 1
                assert await recovery.once()
        recovery.worker = worker
        recovery.control_loop = recovery.flush_controls
        recovery.cleanup_loop = AsyncMock()
        monkeypatch.setattr(module,'DB_RETRY_DELAY',.001,raising=False)
        await asyncio.wait_for(recovery.run(),3)
        assert attempts == {'recover':2,'claim':2,'claim_control':2,'worker':1,'record_failure':2,
                            'finish_control':2,'control':1,'turn':1}
    asyncio.run(check())


def test_peer_claim_confirms_lost_commit_without_claiming_another_job(pg_database,monkeypatch):
    from contextlib import contextmanager
    from psycopg import OperationalError
    from avatar.contracts.db import StatementSpec
    from avatar.conversation.collaboration import recovery as module

    store = module.PeerRecovery(SimpleNamespace(database=pg_database,resources=None,transport=None,close_record=None),{})
    original = pg_database.write
    with monkeypatch.context() as patch:
        def assert_no_write(*args, **kwargs):
            pytest.fail('Idle peer queues must not open write transactions')

        patch.setattr(pg_database, 'write', assert_no_write)
        assert store.claim() is None
        assert store.claim_control(None) is None
    monkeypatch.setattr(module,'DB_RETRY_DELAY',.001)
    for committed in (True,False):
        key = 'lost-claim-' + str(committed)
        attempts = []
        drop = True
        @contextmanager
        def lose_connection(*args,**kwargs):
            nonlocal drop
            fail,drop = drop,False
            with original(*args,**kwargs) as db:
                yield db
                if fail and not committed:
                    raise OperationalError('rolled back')
            if fail:
                raise OperationalError('commit reply lost')
        def select(db):
            attempts.append(key)
            db.execute(StatementSpec('insert_test_claim', 'INSERT INTO system_settings(key,value) VALUES(%s,%s)'),
                       (key, 'claimed'))
            return {'id':key}
        monkeypatch.setattr(pg_database,'write',lose_connection)
        assert asyncio.run(module.retry_database(store.claim_record, [], select)) == {'id':key}
        assert attempts == [key] * (1 if committed else 2)


def test_peer_shutdown_cancels_database_backoff_after_acknowledged_control(monkeypatch):
    from threading import Event
    from psycopg_pool import PoolTimeout
    from avatar.conversation.collaboration import recovery as module

    async def check():
        failed = Event()
        sent = AsyncMock()
        attempts = []
        def offline(task_id,error=None):
            attempts.append(error)
            failed.set()
            raise PoolTimeout()
        recovery = module.PeerRecovery(SimpleNamespace(database=None,resources=None,close_record=None,
            transport=lambda:SimpleNamespace(complete=sent)),{})
        recovery.claim_control = lambda *args: {'task_id':'T','action':'complete','user_id':'a','target_user_id':'b'}
        recovery.finish_control = offline
        monkeypatch.setattr(module,'DB_RETRY_DELAY',60)
        task=asyncio.create_task(recovery.flush_controls())
        assert await asyncio.to_thread(failed.wait,3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task,.5)
        assert attempts == [None,None] and sent.await_count == 1
    asyncio.run(check())


def test_cancelled_peer_claim_releases_the_persisted_work():
    from threading import Event
    from avatar.conversation.collaboration.recovery import PeerRecovery

    async def check():
        entered, release = Event(), Event()
        assigned = {'id':'task','task_id':'task','status':'queued','error':'','retry_until':0}
        results = []
        def claim(*args):
            entered.set()
            assert release.wait(3)
            return assigned
        recovery = PeerRecovery(SimpleNamespace(database=None,resources=None,transport=None,close_record=None),{})
        recovery.claim = recovery.claim_control = claim
        recovery.record_failure = recovery.finish_control = lambda *args: results.append(args)
        for start in (recovery.once, recovery.flush_controls):
            entered.clear()
            release.clear()
            work = asyncio.create_task(start())
            assert await asyncio.to_thread(entered.wait,3)
            work.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
        assert results == [(assigned,'queued','',0), ('task','CancelledError')]
    asyncio.run(check())


def test_control_queue_recovers_running_delivery_after_restart(peers, monkeypatch):
    app, actor, _ = peers
    service = app.state.dialogues
    owner = current_user_id(actor)
    task = actor.post('/api/agent-dialogues',json={'request_id':'queue','target_aic':'admin','objective':'delivery'}).json()['id']
    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='ended' WHERE id=?", (task,))
        db.execute("INSERT INTO agent_protocol_controls(task_id,user_id,action,status) VALUES(?,?,'cancel','running')",
                   (task,owner))

    calls = []
    async def deliver(job, left, right):
        calls.append((job['id'],left,right))
        if len(calls) == 1:
            raise TimeoutError('lost response')
    async def idle():
        pass
    monkeypatch.setattr(service,'transport',SimpleNamespace(cancel=deliver))
    monkeypatch.setattr(service.recovery,'worker',idle)
    monkeypatch.setattr(service.recovery,'control_loop',lambda: service.recovery.flush_controls(task))
    monkeypatch.setattr(service.recovery,'cleanup_loop',idle)
    asyncio.run(service.recovery.run())
    with service.database.connect(write=True) as db:
        row = db.execute('SELECT status,error FROM agent_protocol_controls WHERE task_id=?',(task,)).fetchone()
        assert tuple(row) == ('queued','TimeoutError')
        db.execute("UPDATE agent_protocol_controls SET next_attempt='1970-01-01' WHERE task_id=?",(task,))
    assert asyncio.run(service.recovery.flush_controls(task))
    with service.database.connect() as db:
        row = db.execute('SELECT status,error FROM agent_protocol_controls WHERE task_id=?',(task,)).fetchone()
        assert tuple(row) == ('done','')
    assert len(calls) == 2 and calls[0] == calls[1]


def test_exchange_replays_first_command_without_changing_operation(context):
    from avatar.conversation.loop.peer import wire_id
    app, actor, peer = context
    leader = current_user_id(actor)
    partner = current_user_id(peer)
    database = app.state.database
    with database.connect(write=True) as db:
        for uid, aic in ((leader,'sender'), (partner,'receiver')):
            db.execute('INSERT INTO avatars(user_id,aic,profile,certificate,last_modified_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                       (uid, aic, '{}', '{}', now(), now(), now()))
    transport = PeerAcpsTransport(SimpleNamespace(database=database), wire_id=wire_id)
    sent = []
    async def send(job, leader, partner, operation, key):
        sent.append((operation,key))
        with database.connect(write=True) as db:
            db.execute("""INSERT INTO agent_wire_results(command_id,local_aic,peer_aic,session_id,task_id,state,document,user_id)
                SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT FROM agent_wire_results
                    WHERE local_aic='receiver' AND peer_aic='sender' AND command_id=?)""",
                       (key, 'receiver', 'sender', 'S', 'T', 'awaiting-completion', '{}', partner, key))
        return {'status': {'state': 'awaiting-completion'}, 'products': []}
    transport.send = send
    job = {'id':'T', 'session_id':'S', 'revision':1, 'user_id':leader, 'target_user_id':partner,
           'own_aic':'sender', 'target_aic':'receiver'}
    for revision in (1,1,2,1):
        asyncio.run(transport.exchange({**job,'revision':revision}, leader, partner))
    assert sent[0] == sent[1] == sent[3]
    assert sent[0][0] == 'start' and sent[2][0] == 'continue'


def test_peer_message_files_persist_within_session_but_not_tasks(pg_database):
    from avatar.contracts.db import StatementSpec
    from avatar.conversation.file_workspace_repository import WorkspaceRepository
    from avatar.files.conversation.peer import PeerResources

    with pg_database.connect(write=True) as db:
        db.executemany(
            "INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'hash','user','2026-01-01')",
            [(uid, uid) for uid in ('recipient', 'sender', 'someone-else')],
        )
        db.executemany(
            "INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,created_at,updated_at) "
            "VALUES(?,'recipient',?,'recipient','2026-01-01','2026-01-01')",
            [('pair', 'sender'), ('elsewhere', 'someone-else')],
        )
        db.executemany(
            "INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,objective,request_id,"
            "created_at,updated_at,session_id,delivery_mode) "
            "VALUES(?,'recipient','recipient-aic',?,'peer-aic','test',?,'2026-01-01','2026-01-01',?,?)",
            [(task, peer, task, session, mode) for task, peer, session, mode in (
                ('old', 'sender', 'pair', 'message'), ('new', 'sender', 'pair', 'message'),
                ('task', 'sender', 'pair', 'task'), ('other', 'someone-else', 'elsewhere', 'message'),
            )],
        )
        db.executemany(
            "INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at) "
            "VALUES(?,'recipient','peer','recipient-aic','recipient','web','','2026-01-01','2026-01-01')",
            [('pair-workspace',), ('elsewhere-workspace',), ('task-workspace',)],
        )
        db.executemany(
            "INSERT INTO agent_session_members(session_id,user_id,resource_conversation_id) VALUES(?,'recipient',?)",
            [('pair', 'pair-workspace'), ('elsewhere', 'elsewhere-workspace')],
        )
        db.executemany(
            "INSERT INTO agent_task_members(task_id,user_id,resource_conversation_id) VALUES(?,'recipient',?)",
            [('old', None), ('new', None), ('task', 'task-workspace'), ('other', None)],
        )
        db.executemany(
            StatementSpec('seed_peer_fixture_files', """INSERT INTO chat_files
                (id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at,referenced)
                VALUES(%s,'recipient',%s,'note.txt','text/plain',1,'ready','2026-01-01',%s)"""),
            [('shared', 'pair-workspace', True), ('disabled', 'pair-workspace', False),
             ('task-only', 'task-workspace', True), ('other-pair', 'elsewhere-workspace', True)],
        )
        db.executemany(
            "INSERT INTO agent_task_files(task_id,file_id,source_user_id,user_id,file_owner_id) VALUES(?,?,?,'recipient','recipient')",
            [('old', 'shared', 'sender'), ('old', 'disabled', 'sender'),
             ('task', 'task-only', 'sender'), ('other', 'other-pair', 'someone-else')],
        )
        service=object.__new__(PeerResources)
        service.workspace_access=WorkspaceRepository
        assert [row['id'] for row in service.selected(db,'new','recipient')]==['shared']
        assert [row['id'] for row in service.selected(db,'task','recipient')]==['task-only']
        assert service.selected(db,'new','someone-else')==[]
        db.execute("UPDATE chat_files SET expires_at='2000-01-01' WHERE id='shared'")
        assert service.selected(db,'new','recipient')==[]


def test_peer_turn_inspects_prepared_workspaces_in_read_only_transaction(supplemented_task, monkeypatch):
    from avatar.contracts.db import StatementSpec
    from avatar.conversation.loop.peer import PeerTurn

    service, users, task_id = supplemented_task
    owner = users[1]
    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='running',next_speaker=1 WHERE id=?", (task_id,))
        task = dict(service.session_store.owned(db, owner, task_id))
        workspace = service.resources.workspace(db, owner['id'], task['session_id'], task_id)
        settings = service.resources.settings_workspace(db, owner['id'], task['session_id'], task_id)
    output_revision = service.executor.output_revision
    transactions = []

    def checked(db, *args, **kwargs):
        transactions.append(db.query_one(StatementSpec('fixture_transaction_read_only', 'SHOW transaction_read_only', prepare=False))['transaction_read_only'])
        return output_revision(db, *args, **kwargs)

    monkeypatch.setattr(service.executor, 'output_revision', checked)
    turn = PeerTurn(service.executor, task, owner['id'])
    assert (turn.workspace, turn.settings_workspace) == (workspace, settings)
    assert transactions == ['on']


def test_react_entry_checkpoints_keep_proofs_written_before_model(context, supplemented_task, monkeypatch):
    import time
    from avatar.conversation.loop import personal
    from avatar.conversation.loop.peer import PeerTurn
    from avatar.conversation.loop.runtime import load_checkpoint
    from avatar.core.database_access import account_database_access
    from avatar.core.db import now
    from avatar.protocols.repository import PersonalTaskRepository
    from avatar.protocols.tasks import personal_turns
    from avatar.protocols.tasks.personal import PersonalTaskService

    app, _, _ = context
    service, users, task_id = supplemented_task
    owner = users[1]
    chat = app.state.chat
    with account_database_access(owner['id']):
        session = chat.session(owner['id'], 'avatar')
        lease = chat.memory.acquire(session['id'], owner=owner['id'])
        proof = {'session_file_reads':{'image':{'sha256':'kept'}}, 'session_image_ids':['image'],
                 'entry_material':{'sources':[{'file_id':'source'}],'revisions':[[['profile','source'],'version']]}}

        async def assert_new(store):
            assert store.load()['schema_version'] == 3
            store.merge(proof)
            state = await load_checkpoint(store)
            assert {key:state[key] for key in proof} == proof

        try:
            with service.database.connect() as db:
                sources = personal.source_snapshot(db, owner['id'], session['id'], owner['id'], 'peer-1')
            overview = {'agent':{'user_id':owner['id'],'aic':'peer-1'}, '_run_sources':sources}
            request = ChatRequest(channel='avatar', message='读取附件')
            model = ({'provider':'custom','model':'test'},'key','system',[])
            config,*_ = personal.attach(chat, owner, request, session, session, overview, model, None, None,
                                        'entry-proof-test', lease, None)
            asyncio.run(assert_new(config['_run_store']))
        finally:
            chat.memory.release(session['id'], lease, owner=owner['id'])

    with service.database.connect(write=True) as db:
        db.execute("UPDATE agent_dialogues SET status='running',next_speaker=1 WHERE id=?", (task_id,))
        task = dict(service.session_store.owned(db, owner, task_id))
    with account_database_access(owner['id']):
        store, _ = PeerTurn.prepare(service.executor, task, owner['id']).open()
        asyncio.run(assert_new(store))

        task_service = PersonalTaskService(chat, app.state.settings)
        scope = ('peer-1','town#public:visitor','','entry-town-session','entry-town-task')
        result = {'id':'entry-writer','taskId':scope[4],'sessionId':scope[3],'sentAt':now()}
        with service.database.connect(write=True) as db:
            run = {'owner':owner['id'],'run_id':'entry-town-run','automatic':False,'skills':{},
                   'sources':personal_turns.source_revision(db, owner['id'], 'peer-1')}
            document = {**result,'status':{'state':'working'},'_agent_resume':run}
            rowid = PersonalTaskRepository.start(db, owner['id'], scope, 'start', document, time.time()+60)

        async def bind(*args, store, **kwargs):
            await assert_new(store)
            raise AgentNeedsInput('保留测试证明')

        monkeypatch.setattr(task_service,'target',lambda *_:owner)
        monkeypatch.setattr(task_service,'approved_skills',lambda *_:[])
        monkeypatch.setattr(task_service,'answer',bind)
        progress = SimpleNamespace(deadline=lambda:time.time()+60, update=None, stream_state=None)
        with account_database_access(owner['id']):
            outcome = asyncio.run(task_service.generate(scope,rowid,result,None,None,run,progress))
        assert outcome['status']['state'] == 'awaiting-input'


def test_peer_mtls_tracks_delegation_and_signs_partner_audits(pg_database, postgres_url, tmp_path):
    from contextlib import closing
    from dataclasses import replace
    from uuid import uuid4
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from avatar.core.database_access import account_database_access, service_database_access
    from avatar.accounts.auth import bootstrap
    from avatar.api.app import create_app
    from avatar.profiles.repository import ProfileRepository
    from avatar.runtime.schema_access import install_target_security
    from wit.acps.aip.base import AipContext
    from avatar.protocols.transport.delegated import delegated
    from avatar.core.config import Settings
    from avatar.protocols.registration.entity import entity_identity_paths
    from tests.test_wit_transport import Identity, issue, new_aic, records, signing_leaves
    from tests.support import OWNED

    ca = issue('Ephemeral peer CA')
    alice = Identity(entity_identity_paths(tmp_path,'alice'), new_aic(5), ca, 'alice')
    bob = Identity(entity_identity_paths(tmp_path,'bob'), new_aic(6), ca, 'bob')
    issuer = 'https://issuer.example.test'
    settings = Settings(data_dir=tmp_path, entity_aip_enabled=True, oidc_issuer=issuer,
                        entity_aip_port=min(alice.port,bob.port), entity_aip_port_end=max(alice.port,bob.port),
                        system_aip_bind_address='127.0.0.1', system_aip_public_url='https://127.0.0.1:10000/aip/rpc')
    payload, job = 'private-peer-message-'+uuid4().hex, dict(id='peer-task',session_id='session')
    negotiation = dict(id='peer-negotiation', session_id='session')
    reply_ready = asyncio.Event()

    async def answer_peer(task, owner):
        assert task['id'] == negotiation['id'] and owner == 'alice'
        await reply_ready.wait()
        return SimpleNamespace(text='verified model fixture', usage=None, task_action=None)
    bootstrap(pg_database, tmp_path, initialize_profile=ProfileRepository.initial_draft)
    with pg_database.connect(write=True) as db:
        for user, identity in [('alice',alice), ('bob',bob)]:
            db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'unused','user','now')", (user,user))
            db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                          VALUES(?,?,'{}','{}','now','now','now')""", (user,identity.aic))
            db.execute('INSERT INTO account_oidc_identities(issuer,subject,user_id,username,verified_at) VALUES(?,?,?,?,now())', (issuer,user,user,user))
            db.execute('INSERT INTO avatar_entity_ports(user_id,port) VALUES(?,?)', (user,identity.port))
        db.execute("""INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,created_at,updated_at)
                      VALUES('session','alice','bob','alice','now','now')""")
        db.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,objective,status,
            request_id,created_at,updated_at,session_id,message_prepared,delivery_mode)
            VALUES('peer-task','alice',?,'bob',?,?,'running','request','now','now','session',TRUE,'message')""",
            (alice.aic,bob.aic,payload))
        db.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,objective,status,
            request_id,created_at,updated_at,session_id,accepted,delivery_mode)
            VALUES('peer-negotiation','alice',?,'bob',?,'fixture task','running','negotiation','now','now','session',TRUE,'negotiation')""",
            (alice.aic,bob.aic))
        for user in ('alice','bob'):
            db.execute("INSERT INTO agent_session_members(session_id,user_id) VALUES('session',?)", (user,))
            for task in (job, negotiation):
                db.execute("INSERT INTO agent_task_members(task_id,user_id) VALUES(?,?)", (task['id'],user))
    suffix = uuid4().hex
    roles = ('runtime_' + suffix, 'service_' + suffix)
    options = conninfo_to_dict(postgres_url)
    with closing(psycopg.connect(postgres_url, autocommit=True)) as admin:
        derived_urls = ()
        try:
            with admin.transaction():
                for role in roles:
                    admin.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
                        sql.Identifier(role), sql.Literal(suffix)))
                install_target_security(admin, *roles)
            assert postgres_url in OWNED
            derived_urls = tuple(make_conninfo(**{**options, 'user': role, 'password': suffix}) for role in roles)
            OWNED.update(derived_urls)
            runtime_url, service_url = derived_urls
            app = create_app(replace(settings, database_url=runtime_url, database_service_url=service_url), run_worker=False)
            with closing(app.state.database) as database:
                runtime = app.state.personal_aip
                dialogues = app.state.dialogues
                dialogues.executor.answer_peer = answer_peer

                async def check():
                    try:
                        with account_database_access('alice'), database.connect() as db:
                            assert db.execute("SELECT subject FROM account_oidc_identities WHERE user_id='bob'").fetchone() is None
                        with service_database_access():
                            await runtime.sync()
                            transport = PeerAcpsTransport(runtime, wire_id=dialogues.wire_id)
                            initial = await transport.send(job,'bob','alice','start','start-id')
                            assert initial['products'][0]['dataItems'][0]['text'] == payload
                            assert await transport.send(job,'bob','alice','start','start-id') == initial
                            final = await transport.send(job,'bob','alice','complete','complete-id')

                            queued = await transport.send(negotiation,'bob','alice','start','task-start')
                            assert queued['status']['state'] == 'working'
                            polled = await transport.send(negotiation,'bob','alice','get','task-get')
                            assert polled['status']['state'] == 'working'
                            reply_ready.set()
                            async with asyncio.timeout(10):
                                while polled['status']['state'] == 'working':
                                    await asyncio.sleep(.05)
                                    polled = await transport.send(negotiation,'bob','alice','get',uuid4().hex)
                            assert polled['status']['state'] == 'awaiting-completion'
                            assert polled['products'][0]['dataItems'][0]['text'] == 'verified model fixture'
                            reply_ready.clear()
                            continued = await transport.send(negotiation,'bob','alice','continue','task-continue')
                            assert continued['status']['state'] == 'working'
                            canceled = await transport.send(negotiation,'bob','alice','cancel','task-cancel')
                            assert canceled['status']['state'] == 'canceled'
                        with account_database_access('bob'), database.connect() as db:
                            assert delegated(db, 'bob', AipContext(bob.aic,alice.aic), job['id'], session_id=job['session_id']) == final
                        assert final['status']['state'] == 'completed'
                    finally:
                        with service_database_access():
                            await runtime.stop()

                asyncio.run(check())
        finally:
            OWNED.difference_update(derived_urls)
            with admin.transaction():
                admin.execute(sql.SQL('DROP OWNED BY {}').format(sql.SQL(',').join(map(sql.Identifier, roles))))
                admin.execute(sql.SQL('DROP ROLE {}').format(sql.SQL(',').join(map(sql.Identifier, roles))))
    audits = records(alice, 'audit', payload)
    assert set(signing_leaves(alice, audits)) == {alice.leaf}
    assert [(row['body']['commandId'],row['body']['phase']) for row in audits if row['correlationId']==job['id']] == [
        ('start-id','intent'), ('start-id','outcome'), ('complete-id','intent'), ('complete-id','outcome')]
    assert {(row['body']['commandId'],row['body']['phase']) for row in audits if
            row['correlationId']==negotiation['id']} >= {('task-start','outcome'), ('task-cancel','outcome')}
    for identity, direction in [(bob,'outbound'), (alice,'inbound')]:
        access = records(identity, 'access', payload)
        assert [r['body']['direction'] for r in access if r['correlationId']==job['id']] == [direction] * 3


def test_native_inbox_preserves_pending_review_visibility_with_runtime_role(postgres_url):
    from contextlib import closing
    from datetime import datetime, timezone
    from uuid import uuid4

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from avatar.conversation.collaboration.inbox import AgentInbox
    from avatar.core.database_access import account_database_access
    from avatar.core.postgres import PostgresDatabase
    from avatar.runtime.domain_schema import install_domain_schema
    from avatar.runtime.schema import verify_schema
    from avatar.runtime.schema_access import install_target_security

    suffix = uuid4().hex
    runtime, worker = 'runtime_' + suffix, 'service_' + suffix
    stamp = datetime.now(timezone.utc)
    options = conninfo_to_dict(postgres_url)
    with psycopg.connect(postgres_url, autocommit=True) as admin:
        if not admin.execute(
            'SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname=current_user'
        ).fetchone()[0]:
            pytest.skip('requires a dedicated PostgreSQL test administrator')
        try:
            with admin.transaction():
                for role in (runtime, worker):
                    admin.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}')
                                  .format(sql.Identifier(role), sql.Literal(suffix)))
                install_domain_schema(admin)
                users = [('applicant', 'user'), ('reviewer', 'admin'), ('unrelated', 'user')]
                for user, role in users:
                    admin.execute("""INSERT INTO users(id,username,password,role,created_at)
                        VALUES (%s,%s,'fixture',%s,%s)""", (user, user, role, stamp))
                admin.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                    VALUES ('submission','applicant',%s,'{}','pending',%s)""", (stamp, stamp))
                admin.execute("""INSERT INTO audit_events(user_id,actor,action,detail,created_at,actor_id)
                    VALUES ('applicant','applicant','提交创建审核', %s,%s,'applicant'),
                           ('applicant','applicant','private event','private detail',%s,'applicant')""",
                    ('资料修改于 ' + stamp.isoformat(),stamp,stamp))
                install_target_security(admin, runtime, worker)
            runtime_url = make_conninfo(**{**options, 'user': runtime, 'password': suffix})
            worker_url = make_conninfo(**{**options, 'user': worker, 'password': suffix})
            with closing(PostgresDatabase(runtime_url, service_url=worker_url, verify_schema=verify_schema)) as db:
                db.initialize()
                inbox = AgentInbox(db)
                with account_database_access('reviewer'):
                    pending = inbox.list('reviewer', category='request')['items']
                    assert [item['title'] for item in pending] == ['提交创建审核']
                    assert inbox.list('reviewer', search='private detail')['items'] == []
                with account_database_access('unrelated'):
                    assert inbox.list('unrelated', category='request')['items'] == []
                admin.execute("UPDATE profile_submissions SET status='approved' WHERE id='submission'")
                with account_database_access('reviewer'):
                    assert inbox.list('reviewer', category='request')['items'] == []
        finally:
            for role in (runtime, worker):
                if admin.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (role,)).fetchone():
                    identifier = sql.Identifier(role)
                    admin.execute(sql.SQL('DROP OWNED BY {}').format(identifier))
                    admin.execute(sql.SQL('DROP ROLE {}').format(identifier))
