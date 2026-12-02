from hashlib import sha256
import json

from wit.acps.aip import AipContext
from wit_acps_task_runtime import TaskStore
from wit_acps_task_runtime.runtime import task_key
from wit_acps_task_runtime.store import encode

from avatar.core.db import dump, now


def test_imports_wit_task_and_receipt_into_original_postgres_rows(pg_database):
    from avatar.protocols.tasks.wit_migration import migrate_wit_tasks

    uid, local, peer = 'target', 'system-test', 'leader-test'
    wire = AipContext(local, peer)
    command = dict(id='start', command='start', taskId='task', sessionId='session', senderId=peer, sentAt=now())
    key = task_key(command, wire)
    document = dict(id='response', taskId='task', sessionId='session', senderId=local, sentAt=now(),
                    status={'state':'awaiting-completion'}, commandHistory=[command],
                    products=[{'id':'product','dataItems':[{'type':'text','text':'已保存的结果'}]}])
    accepted = {**document, 'id':'first', 'status':{'state':'accepted'}, 'products':[]}
    store = TaskStore(pg_database.data_dir/'users'/uid/'identity'/'task-state')
    with store.transaction():
        store.put('task',key, document)
        store.put('personal-owner',key,['public','visitor'])
        store.put('command',encode([local,peer,None,'start']), {'wire':encode(command),'result':accepted})
    store.close()

    with pg_database.connect(write=True) as db:
        task_number = db.execute('''INSERT INTO avatar_aip_tasks
            (local_aic,peer_aic,group_id,session_id,task_id,command_id,document,deadline)
            VALUES(?,?,?,?,?,?,?,?) RETURNING task_number''',
            (local,'wit:'+peer+'#public:visitor','',dump('session'),'task','start',
             dump({'_wit':{'owner':uid,'sources':'revision'},'_file_deliveries':[{'token':'test-file'}]}),
             2000000000)).fetchone()[0]

    migrate_wit_tasks(pg_database)
    migrate_wit_tasks(pg_database)
    with pg_database.connect() as db:
        row = db.execute('SELECT * FROM avatar_aip_tasks WHERE task_number=?',(task_number,)).fetchone()
        assert row['peer_aic'] == peer+'#public:visitor' and row['direct_peer'] == peer
        saved=json.loads(row['document'])
        assert saved['products'] == document['products']
        assert saved['_file_deliveries'] == [{'token':'test-file'}]
        receipt = db.execute('SELECT * FROM avatar_direct_receipts WHERE task_number=?',(task_number,)).fetchone()
        assert receipt['fingerprint'] == sha256(encode(command).encode()).hexdigest()
        assert json.loads(receipt['document']) == accepted


def test_imported_system_worker_is_fenced_and_legacy_rows_remain(pg_database):
    from avatar.protocols.tasks.wit_migration import migrate_wit_tasks

    wire = AipContext('system', 'peer')
    start = dict(id='pending', command='start', taskId='running', senderId='peer', sentAt=now())
    key = task_key(start, wire)
    document = dict(id='in-flight', taskId='running', senderId='system', sentAt=now(),
                    status={'state':'working'}, commandHistory=[start], products=[])
    accepted = {**document, 'status':{'state':'accepted'}}
    store = TaskStore(pg_database.data_dir/'system_identity'/'task-state')
    with store.transaction():
        store.put('task',key,document)
        store.put('command',encode(['system','peer',None,'pending']),{'wire':encode(start),'result':accepted})
    store.close()
    with pg_database.connect(write=True) as db:
        db.execute('''INSERT INTO system_management_tasks(local_aic,peer_aic,group_id,session_key,task_id,
            session_id,command_id,document,deadline) VALUES('system','peer','','','older','older-session','older',?,NULL)''',
            (dump({'status':{'state':'completed'},'products':[{'id':'previous'}]}),))

    migrate_wit_tasks(pg_database)
    with pg_database.connect() as db:
        rows = {r['task_id']:json.loads(r['document']) for r in db.execute('SELECT task_id,document FROM system_management_tasks')}
        assert rows['older']['products'] == [{'id':'previous'}]
        assert rows['running']['status']['state'] == 'failed'
        receipt = db.execute('SELECT response,pending_outcome FROM system_management_receipts').fetchone()
        assert json.loads(receipt['response']) == accepted
        assert receipt['pending_outcome'] == 'interrupted'


def test_system_import_and_upgrade_preserve_original_skill(pg_database):
    import asyncio
    from unittest.mock import AsyncMock

    import pytest
    from wit.acps.aip.direct import DirectRpcError

    from avatar.protocols.tasks.management import SystemManagementService
    from avatar.protocols.tasks.store import SystemTaskStore, initialize_system_tasks
    from avatar.protocols.tasks.wit_migration import migrate_wit_tasks

    wire = AipContext('system', 'peer')
    skill = 'avatar.manager.settings'
    start = dict(id='first', command='start', taskId='skills', sessionId='s', senderId='peer',
                 sentAt=now(), commandParams={'skillId':skill})
    document = dict(id='product', taskId='skills', sessionId='s', senderId='system', sentAt=now(),
                    status={'state':'awaiting-completion'}, commandHistory=[start], products=[])
    store = TaskStore(pg_database.data_dir/'system_identity'/'task-state')
    with store.transaction():
        store.put('task', task_key(start, wire), document)
    store.close()

    migrate_wit_tasks(pg_database)
    with pg_database.connect(write=True) as db:
        saved = json.loads(db.execute("SELECT document FROM system_management_tasks WHERE task_id='skills'").fetchone()[0])
        assert saved.pop('_skill') == skill
        db.execute("UPDATE system_management_tasks SET document=? WHERE task_id='skills'", (dump(saved),))
    # Simulate an installation that had already applied the earlier import.
    with pg_database.pool.connection() as raw:
        initialize_system_tasks(raw)

    async def check():
        audit, authorization = AsyncMock(), AsyncMock()
        runtime = SystemTaskStore(SystemManagementService(pg_database, 'https://example.invalid'),
                                  'system', audit, authorization)
        await runtime.open()
        try:
            continuation = {**start, 'id':'next', 'command':'continue',
                            'dataItems':[{'type':'text','text':'继续配置'}]}
            altered = {**continuation, 'commandParams':{'skillId':'avatar.manager.profile'}}
            with pytest.raises(DirectRpcError) as refused:
                await runtime.execute(altered, wire)
            assert refused.value.error['code'] == -32009
            accepted = await runtime.execute(continuation, wire)
            assert accepted['status']['state'] == 'working'
            await asyncio.gather(*runtime.workers.values())
        finally:
            await runtime.close()

    asyncio.run(check())
