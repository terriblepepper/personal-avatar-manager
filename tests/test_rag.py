"""资料检索、索引发布、PostgreSQL 向量与历史索引导入。"""
import asyncio
from dataclasses import replace

import pytest

from avatar.core.database_access import account_database_access
from avatar.core.resource_budget import ResourceController, ResourcePolicy, ResourceSample
from avatar.rag.query import FileQuery
from tests.support import MODEL, current_user_id, saved_file, upload


# RAG lifecycle, resource isolation and retrieval contracts; no paid API calls

GiB=1024**3


def test_file_type_filters_match_all_upload_suffixes_and_media_families():
    from avatar.files.uploads.validation import TYPES

    for suffix, mime in TYPES.items():
        item = {'filename': 'Example' + suffix.upper()}
        assert FileQuery(query='q', file_type=suffix[1:]).matches(item)
        for family in ('image', 'audio', 'video'):
            assert FileQuery(query='q', file_type=family).matches(item) == mime.startswith(family + '/')


def test_public_material_requires_saved_permission_through_delivery(context):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from avatar.conversation.jobs.pipeline import capture_authorization
    from avatar.conversation.loop.personal import source_snapshot
    from avatar.core.db import dump
    from avatar.core.execution import current_generation
    from avatar.files.library.delivery import SavedMaterials

    app, owner_client, visitor_client = context
    owner = current_user_id(owner_client)
    visitor = current_user_id(visitor_client)
    parent = visitor_client.post('/api/conversations', json={'channel':'assistant'}).json()['id']
    unsaved = upload(owner_client, 'draft.txt')['id']
    saved = upload(owner_client, 'published.txt')['id']
    for identifier in (unsaved, saved):
        assert owner_client.patch('/api/me/attachments/'+identifier, json={'visibility':'public'}).status_code == 200
    dbs = app.state.database
    with dbs.connect(write=True) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES(?,'file-owner','{}','{}',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner,))
    rag = app.state.chat.rag
    scope = (owner, 'file-owner', {'id':parent}, [])
    library = SavedMaterials(app.state.service.attachments,owner)
    public_rows = rag.documents(*scope,False)
    public_delivery = library.documents(public_only=True)
    with dbs.connect(write=True) as db:
        db.execute('UPDATE attachments SET saved_at=NULL WHERE id=?', (unsaved,))
    with dbs.connect() as db:
        authorization = capture_authorization(db,visitor,SimpleNamespace(conversation_id=parent))
        assert set(source_snapshot(db,visitor,parent,owner,'file-owner')['materials']) == {saved}
    token = current_generation.set({'authorization':dump(authorization)})
    try:
        assert {row['id'] for row in rag.documents(*scope,False)} == {saved}
    finally:
        current_generation.reset(token)
    published = visitor_client.get('/api/avatars/file-owner/public').json()['profile']['attachments']
    assert {row['id'] for row in published} == {saved}
    assert visitor_client.get('/api/avatars/file-owner/attachments/'+unsaved).status_code == 404
    assert {row['id'] for row in rag.documents(*scope,False)} == {saved}
    with pytest.raises(HTTPException) as error:
        asyncio.run(rag.read_tool((*scope,False), {'file_id':unsaved}))
    assert error.value.status_code == 404
    assert asyncio.run(rag.read_tool((*scope,False), {'file_id':saved})).content['pages'][0]['text'] == 'published.txt'
    assert rag._live_search_keys(public_rows) == rag._live_search_keys(public_delivery) == {('profile',saved)}
    with account_database_access(owner):
        for owner_rows in (rag.documents(*scope,True),library.documents()):
            assert rag._live_search_keys(owner_rows) == {('profile',unsaved),('profile',saved)}
    assert owner_client.get('/api/me/attachments/'+unsaved).content == b'draft.txt'
    assert owner_client.patch('/api/me/attachments/'+saved, json={'visibility':'private'}).status_code == 200
    token = current_generation.set({'authorization':dump(authorization)})
    try:
        assert rag.documents(*scope,False) == []
    finally:
        current_generation.reset(token)


def quiet(**changes):
    return replace(ResourceSample(cpu_percent=10,cpu_cores=80,total_bytes=94*GiB,
        available_bytes=70*GiB,process_bytes=GiB),**changes)


def test_adaptive_budget_respects_host_and_parent_limits():
    policy=ResourcePolicy(max_jobs=16,max_cpu_cores=8,max_memory_gib=16,cache_gib=8)
    controller=ResourceController(policy,sampler=lambda:quiet())
    initial=controller.status()['limits']['index']
    sample=quiet(quota_cpu_cores=4,quota_memory_bytes=8*GiB)
    for _ in range(20):controller.update(sample)
    state=controller.status()
    assert initial<state['limits']['index']<=policy.max_jobs-policy.query_reserved
    assert state['effective_cpu_cores']==4 and state['effective_memory_bytes']==8*GiB
    before=state['limits']['index']
    controller.update(replace(sample,cpu_percent=95,available_bytes=2*GiB,process_bytes=7*GiB))
    pressured=controller.status()
    assert pressured['limits']['index']<before
    assert pressured['cache_budget_bytes']<=state['cache_budget_bytes']
    assert pressured['pressure']


def test_index_admission_preserves_query_capacity_and_cancelled_waiters():
    async def check():
        controller=ResourceController(ResourcePolicy(max_jobs=2,query_reserved=1),sampler=lambda:quiet())
        gate=asyncio.Event();started=asyncio.Event()
        async def indexing(owner):
            async with controller.slot(owner,'index'):
                started.set();await gate.wait()
        first=asyncio.create_task(indexing('A'));await started.wait();started.clear()
        second=asyncio.create_task(indexing('B'));await asyncio.sleep(0)
        async with asyncio.timeout(.3):
            async with controller.slot('C','query'):assert controller.status()['active_jobs']==2
        assert not started.is_set()
        second.cancel();await asyncio.gather(second,return_exceptions=True)
        gate.set();await first
        assert controller.status()['active_jobs']==0
        assert controller.status()['waiting']==0
    asyncio.run(check())


def test_nested_slots_and_blocked_owner_do_not_block_another_owner():
    async def check():
        controller=ResourceController(ResourcePolicy(max_jobs=4,query_reserved=1,max_index_per_user=1),sampler=lambda:quiet())
        gate=asyncio.Event();ready=asyncio.Event()
        async def hold():
            async with controller.slot('A','index'):
                async with controller.slot('A','index'):
                    async with controller.slot('A','embedding'):
                        ready.set();await gate.wait()
        async def blocked():
            async with controller.slot('A','index'):pass
        first=asyncio.create_task(hold());await ready.wait()
        second=asyncio.create_task(blocked());await asyncio.sleep(0)
        async with asyncio.timeout(.3):
            async with controller.slot('B','index'):pass
        second.cancel();await asyncio.gather(second,return_exceptions=True)
        gate.set();await first
        assert controller.status()['active_jobs']==0
    asyncio.run(check())


def test_resource_settings_are_admin_only_and_save_atomically(context):
    app,user,admin=context
    assert user.get('/api/admin/rag-resources').status_code==403
    original=admin.get('/api/admin/rag-resources').json()['policy']
    result=admin.put('/api/admin/rag-resources',json={**original,'max_cpu_cores':6})
    assert result.status_code==200,result.text
    assert result.json()['policy']['max_cpu_cores']==6
    path='/api/admin/rag-resources'
    assert original['sandbox']['storage_mib']==5120
    sandbox={**original['sandbox'],'storage_mib':5120,'per_user':48,'concurrency':64}
    assert user.put(path,json={**original,'sandbox':sandbox}).status_code==403
    assert admin.put(path,json={**original,'sandbox':sandbox}).json()['policy']['sandbox']['concurrency']==64
    assert admin.put(path,json={**original,'sandbox':{**sandbox,'concurrency':0}}).status_code==422
    older_client={k:v for k,v in sandbox.items() if k!='concurrency'}
    assert admin.put(path,json={**original,'sandbox':older_client}).json()['policy']['sandbox']==sandbox
    assert app.state.chat.sandbox.policy.storage_mib==5120
    legacy={k:v for k,v in result.json()['policy'].items() if k!='sandbox'}
    assert admin.put(path,json=legacy).json()['policy']['sandbox']==sandbox
    assert admin.put(path,json={**legacy,'sandbox':{**sandbox,'per_user':257}}).status_code==422
    assert admin.put(path,json={**legacy,'sandbox':{**sandbox,'storage_mib':65537}}).status_code==422
    from avatar.runtime.ops_repository import OpsRepository
    assert OpsRepository(app.state.database).resource_policy().sandbox.model_dump()==sandbox
    invalid=admin.put('/api/admin/rag-resources',json={**original,'max_jobs':0})
    assert invalid.status_code==422
    state=admin.get('/api/admin/rag-resources').json()
    assert state['policy']['max_cpu_cores']==6
    assert state['enforcement']['mode']=='soft'
    assert 'encrypted_key' not in str(state)


def test_failed_os_limit_change_keeps_previous_settings(context,monkeypatch):
    from fastapi import HTTPException
    from avatar.core.resource_limits import ServiceLimits
    app,_,admin=context
    original=admin.get('/api/admin/rag-resources').json()['policy']
    def denied(*args):raise HTTPException(503,'simulated systemd permission denial')
    monkeypatch.setattr(ServiceLimits,'apply',denied)
    response=admin.put('/api/admin/rag-resources',json={**original,'enforce_systemd':True})
    assert response.status_code==503
    state=admin.get('/api/admin/rag-resources').json()
    assert state['policy']==original and state['enforcement']['mode']=='soft'


def test_small_parent_cpu_quota_still_allows_background_progress():
    controller=ResourceController(sampler=lambda:quiet(quota_cpu_cores=.5,quota_memory_bytes=2*GiB))
    for _ in range(5):controller.update(quiet(quota_cpu_cores=.5,quota_memory_bytes=2*GiB))
    assert controller.status()['limits']['index']>=1


def test_os_enforcement_refuses_to_change_an_unrelated_service(monkeypatch):
    import os
    from types import SimpleNamespace
    from fastapi import HTTPException
    import avatar.core.resource_limits as limits
    calls=[]
    def run(command,**kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0,stdout=str(os.getpid()+1),stderr='')
    monkeypatch.setattr(limits.subprocess,'run',run)
    with pytest.raises(HTTPException):limits.ServiceLimits().apply(ResourcePolicy(enforce_systemd=True),quiet())
    assert all('set-property' not in command for command in calls)


def test_index_dispatch_is_globally_bounded_and_fair(pg_database):
    from avatar.rag.indexing.service import FileRag

    policy = ResourcePolicy(max_jobs=8, query_reserved=2)
    users = [f"owner-{index:03}" for index in range(policy.max_jobs + 1)]
    with pg_database.connect(write=True) as db:
        db.executemany(
            "INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'hash','user','2026-01-01')",
            [(uid, uid) for uid in users],
        )
        db.executemany(
            "INSERT INTO file_rag_documents(source,file_id,user_id,status,updated_at) "
            "VALUES('profile',?,?,'queued','2026-01-01')",
            [(f"{uid}-{file_index}", uid) for uid in users for file_index in range(3)],
        )

    async def check():
        controller = ResourceController(policy, sampler=quiet)
        capacity = controller.available('index')
        assert 1 < capacity < len(users)
        async def wait(row,lease=None):await asyncio.Event().wait()
        rag=FileRag.__new__(FileRag)
        rag.database, rag.running, rag.resources, rag.queued_index = pg_database, {}, controller, wait
        pending={}
        try:
            await rag.dispatch(pending)
            assert len(pending) == capacity
            assert len({row[2] for row in pending.values()}) == capacity
            scheduled = pending.copy()
            await rag.dispatch(pending)
            assert pending == scheduled
        finally:
            for task in pending:task.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
    asyncio.run(check())


def test_query_budget_is_independent_of_busy_account_index_slots():
    from avatar.rag.indexing.work import AccountIndexWork
    async def check():
        controller=ResourceController(ResourcePolicy(max_jobs=4,query_reserved=1),sampler=lambda:quiet())
        work=AccountIndexWork(controller);gate=asyncio.Event();ready=[]
        async def index():
            async with work.slot('A'):
                ready.append(1);await gate.wait()
        tasks=[asyncio.create_task(index()) for _ in range(2)]
        try:
            for _ in range(100):
                if len(ready)==2:break
                await asyncio.sleep(.001)
            assert len(ready)==2
            async with asyncio.timeout(.3):
                async with work.slot('A','query'):pass
        finally:
            gate.set();await asyncio.gather(*tasks)
    asyncio.run(check())


def test_index_consumer_survives_unexpected_task_failure(context,monkeypatch):
    from unittest.mock import Mock
    app,client,_=context;rag=app.state.chat.rag
    startup = Mock(side_effect=[ConnectionError('database starting'), None])
    recover = rag.recover_queue
    def flaky_recovery():
        startup()
        recover()
    monkeypatch.setattr(rag, 'recover_queue', flaky_recovery)
    bad=saved_file(client,'bad.txt',b'bad');good=saved_file(client,'good.txt',b'good')
    async def index(source,identifier,uid):
        if identifier==bad:raise RuntimeError('simulated isolated parser failure')
        with app.state.database.connect(write=True) as db:
            db.execute("UPDATE file_rag_documents SET status='ready' WHERE file_id=?",(identifier,))
        return True
    monkeypatch.setattr(rag,'index',index)
    async def check():
        worker=asyncio.create_task(rag.run())
        try:
            for _ in range(400):
                with app.state.database.connect() as db:
                    states=dict(db.execute('SELECT file_id,status FROM file_rag_documents'))
                if states.get(good)=='ready' and states.get(bad)=='failed':break
                if worker.done():break
                await asyncio.sleep(.02)
            assert not worker.done() and startup.call_count == 2
            assert states[good]=='ready' and states[bad]=='failed'
        finally:
            worker.cancel();await asyncio.gather(worker,return_exceptions=True)
    asyncio.run(check())


def test_soul_progress_is_isolated_between_concurrent_builds(context):
    app,_,_=context;service=app.state.soul_builds
    async def check():
        ready=asyncio.Event();release=asyncio.Event();values=[]
        async def first():
            service.percent,service.stage=12,'first'
            ready.set();await release.wait();values.append((service.percent,service.stage))
        async def second():
            await ready.wait();service.percent,service.stage=65,'second';release.set()
        await asyncio.gather(first(),second())
        assert values==[(12,'first')]
    asyncio.run(check())


def insert_soul(database,identifier,uid,status='queued'):
    from avatar.core.db import now
    with database.connect(write=True) as db:
        db.execute("INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at) VALUES(?,?,?,'[]','{}','',?,'',?,?)",(identifier,uid,'test',status,now(),now()))


def test_soul_consumer_starts_other_users_without_waiting_for_first(context,monkeypatch):
    from avatar.core.execution import run_blocking
    app,client,admin=context;service=app.state.soul_builds
    service.chat.rag.resources.update(quiet())
    ids=[current_user_id(client),current_user_id(admin)]
    for i,uid in enumerate(ids):insert_soul(app.state.database,'parallel-'+str(i),uid)
    async def check():
        gate=asyncio.Event();both_started=asyncio.Event();started=[]
        def transition(identifier,user_id,status):
            with app.state.database.connect(write=True,account_scope=user_id) as db:
                assert db.execute('UPDATE soul_builds SET status=? WHERE id=? AND user_id=?',
                                  (status,identifier,user_id)).rowcount==1
        async def once(identifier,*,user_id):
            await run_blocking(transition,identifier,user_id,'running')
            started.append((identifier,user_id))
            if len(started)==2:both_started.set()
            await gate.wait()
            await run_blocking(transition,identifier,user_id,'ready')
            return True
        monkeypatch.setattr(service,'once',once);monkeypatch.setattr(service.learning,'schedule',lambda:None)
        worker=asyncio.create_task(service.run())
        try:
            await asyncio.wait_for(both_started.wait(),5)
            assert set(started)=={('parallel-0',ids[0]),('parallel-1',ids[1])}
        finally:
            gate.set();worker.cancel();await asyncio.gather(worker,return_exceptions=True)
    asyncio.run(check())


def test_soul_material_analysis_uses_bounded_workers(context,monkeypatch):
    app,client,_=context;service=app.state.soul_builds;uid=current_user_id(client)
    insert_soul(app.state.database,'materials',uid,status='running')
    async def check():
        active=0;peak=0;gate=asyncio.Event()
        async def analyse(row,identifier,*args):
            nonlocal active,peak
            active+=1;peak=max(peak,active);await gate.wait();active-=1
            return {'id':identifier},['observation']
        monkeypatch.setattr(service,'analyse_asset',analyse)
        task=asyncio.create_task(service.analyse_assets({'id':'materials','user_id':uid,'asset_ids':[str(i) for i in range(50)]},{},'',{},[],[]))
        try:
            await asyncio.sleep(.05);assert 0<peak<=10
        finally:gate.set();await asyncio.gather(task,return_exceptions=True)
    asyncio.run(check())



def prepared_index(context,monkeypatch):
    app,client,_=context;rag=app.state.chat.rag;uid=current_user_id(client)
    fid=saved_file(client,'agent-notes.txt',b'agent evidence')
    store=rag.store
    rag.resources.update(quiet())
    async def prepare(row,*args):
        return [{'page':1,'text':'智能体协议 agent development ACPS','modality':'text','section':'协议'},
                {'page':2,'text':'retry_request handles HTTP timeout','modality':'text','section':'代码'}],'native_text'
    async def vectors(uid,config,inputs,**kwargs):return [[1.0]+[0.0]*63 for _ in inputs]
    monkeypatch.setattr(rag,'prepare',prepare);monkeypatch.setattr(rag,'vectors',vectors)
    return rag,uid,fid,store


def test_search_materials_returns_exact_query_evidence_and_notices(context, monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import Mock

    app, client, _ = context
    rag = app.state.chat.rag
    owner = current_user_id(client)
    good = saved_file(client, 'retry.txt', b'Retry after a timeout.')
    failed = saved_file(client, 'unavailable.txt', b'Unavailable content.')
    excluded = saved_file(client, 'other.txt', b'Retry after a timeout.')
    with rag.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES(?,'fixture-aic','{}','{}',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""", (owner,))
        db.execute("UPDATE attachments SET relative_path='notes/' || filename WHERE id IN (?,?)", (good, failed))
        db.execute("UPDATE file_rag_documents SET status='failed',error='parse failed' WHERE file_id=?", (failed,))

    with account_database_access(owner):
        asyncio.run(rag.index('profile', good, owner))

    async def generate(*args, **kwargs):
        pytest.fail('material search called a generative model')

    monkeypatch.setattr(rag.chat.model_client, 'generate', generate)
    search = Mock(wraps=rag.store.search)
    monkeypatch.setattr(rag.store, 'search', search)
    scope = (owner, 'fixture-aic', {'id':'session'}, [], True)
    read=rag.database.read
    def off_loop(*args,**kwargs):
        try:asyncio.get_running_loop()
        except RuntimeError:return read(*args,**kwargs)
        raise AssertionError('RAG retrieval opened a blocking DB connection on its event loop')
    monkeypatch.setattr(rag.database,'read',off_loop)
    with account_database_access(owner):
        result = asyncio.run(rag.search_tool(scope, {'query':' retry after timeout ', 'folder':'notes'}))

        async def stale_stream(*args):
            yield {'type':'delta', 'text':'unreachable'}

        async def read_stale():
            proof = {'scope':scope, 'revisions':[(('profile', good), 'old-version')]}
            async for _ in rag.stream(({'_rag_access':proof}, '', '', []), 'query'):
                pytest.fail('revoked material reached the stream')
        monkeypatch.setattr(rag.chat.model_client, 'stream', stale_stream)
        with pytest.raises(HTTPException) as denied:
            asyncio.run(read_stale())
        assert denied.value.status_code == 409

    assert search.call_args.args[3] == ['retry after timeout']
    assert {(row['file_id'], row['relative_path']) for row in result.content['evidence']} == {(good, 'notes/retry.txt')}
    assert any('Retry after a timeout.' in row['text'] for row in result.content['evidence'])
    assert {row['file_id'] for row in result.content['catalog']} == {good, failed}
    assert any('parse failed' in notice and 'unavailable.txt' in notice for notice in result.content['notices'])
    assert {(source, uid) for (source, uid), _ in result.revisions} == {('profile', good), ('profile', failed)}
    assert result.sources == [{'file_id':good, 'filename':'retry.txt', 'type':'RAG'}]
    assert excluded not in str(result.content)


def test_index_does_not_publish_when_vector_write_is_incomplete(context,monkeypatch):
    rag,uid,fid,store=prepared_index(context,monkeypatch)
    monkeypatch.setattr(store,'contains',lambda *args:False)
    with account_database_access(uid):
        asyncio.run(rag.index('profile',fid,uid))
    with rag.database.connect() as db:
        assert db.execute('SELECT status FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()[0]=='failed'



def test_sync_only_requeues_incomplete_publications(context,monkeypatch):
    postgres = context[0].state.chat.rag.store
    rag,owner,identifier,_ = prepared_index(context,monkeypatch)
    monkeypatch.setattr(rag,'store',postgres)
    with account_database_access(owner):
        asyncio.run(rag.index('profile',identifier,owner))
    def sync_status():
        with account_database_access(owner):
            status = rag.sync({'id':owner})
        return next(item['status'] for item in status['items'] if item['file_id']==identifier)
    assert sync_status() == 'ready'
    with rag.database.connect(write=True) as db:
        db.execute("""DELETE FROM file_rag_vectors
            WHERE user_id=? AND node_id=(SELECT record_id FROM file_rag_nodes WHERE file_id=? LIMIT 1)""",
            (owner,identifier))
    assert sync_status() == 'queued'

def test_legacy_filename_revisions_migrate_once_in_the_schema_transaction(postgres_url):
    import json
    from hashlib import sha256
    import psycopg
    from tests.test_database import seed_flat_legacy_accounts, upgrade_legacy_fixture

    legacy = 'a' * 64
    filenames = {'kept': ('原名.txt', '原名.txt'), 'renamed': ('新名.txt', '原名.txt')}
    expected = legacy + ':' + sha256('原名.txt'.encode()).hexdigest()
    with psycopg.connect(postgres_url) as raw, raw.transaction(force_rollback=True):
        seed_flat_legacy_accounts(raw)
        raw.execute("""
            CREATE TABLE attachments(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,filename TEXT NOT NULL,
                content_type TEXT NOT NULL,size BIGINT NOT NULL,sha256 TEXT NOT NULL,extraction_status TEXT NOT NULL,
                created_at TEXT NOT NULL);
            CREATE TABLE file_rag_documents(source TEXT NOT NULL,file_id TEXT NOT NULL,user_id TEXT NOT NULL,
                status TEXT NOT NULL,revision TEXT NOT NULL,active_publication TEXT NOT NULL,error TEXT NOT NULL DEFAULT '',
                generation BIGINT NOT NULL DEFAULT 0,PRIMARY KEY(source,file_id));
            CREATE TABLE rag_publications(id TEXT PRIMARY KEY,user_id TEXT NOT NULL,source TEXT NOT NULL,file_id TEXT NOT NULL,
                revision TEXT NOT NULL,signature TEXT NOT NULL,collection TEXT NOT NULL,coverage TEXT NOT NULL,
                record_ids TEXT NOT NULL,manifest TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE rag_vector_records(user_id TEXT NOT NULL,collection TEXT NOT NULL,record_id TEXT NOT NULL,
                document TEXT NOT NULL,metadata JSONB NOT NULL,embedding REAL[] NOT NULL,PRIMARY KEY(user_id,collection,record_id))
        """)
        for identifier, (filename, embedded) in filenames.items():
            raw.execute("""INSERT INTO attachments VALUES
                (%s,'a',%s,'text/plain',4,'checksum','ready','2026-12-07Z')""", (identifier, filename))
            raw.execute("""INSERT INTO file_rag_documents(source,file_id,user_id,status,revision,active_publication)
                VALUES('profile',%s,'a','ready',%s,%s)""", (identifier,legacy,identifier))
            raw.execute("""INSERT INTO rag_publications VALUES
                (%s,'a','profile',%s,%s,'sig','old-collection','full',%s,'{}','2026-12-07Z')""",
                        (identifier,identifier,legacy,json.dumps([identifier])))
            raw.execute("""INSERT INTO rag_vector_records VALUES
                ('a','old-collection',%s,'indexed text',%s::jsonb,ARRAY[1,0]::real[])""",
                        (identifier,json.dumps({'filename':embedded},ensure_ascii=False)))
        with raw.transaction(force_rollback=True):
            assert upgrade_legacy_fixture(raw)
            assert raw.execute("SELECT revision FROM file_rag_documents WHERE file_id='kept'").fetchone() == (expected,)
        assert raw.execute("SELECT to_regclass('data_migrations'),to_regclass('file_rag_publications')").fetchone() == (None,None)
        assert raw.execute("SELECT DISTINCT status,revision FROM file_rag_documents").fetchall() == [('ready',legacy)]
        assert upgrade_legacy_fixture(raw)
        query = """SELECT d.file_id,d.status,d.revision,p.revision,d.generation
            FROM file_rag_documents d JOIN file_rag_publications p
                ON (d.user_id,d.active_publication)=(p.user_id,p.id)
            WHERE d.user_id='a' ORDER BY d.file_id"""
        after = [('kept','ready',expected,expected,0), ('renamed','queued',legacy,expected,1)]
        assert raw.execute(query).fetchall() == after
        assert raw.execute("""SELECT node_id,vector_document,embedding FROM file_rag_vectors
            WHERE user_id='a' ORDER BY node_id""").fetchall() == [
                ('kept','indexed text',[1.0,0.0]), ('renamed','indexed text',[1.0,0.0])]
        assert upgrade_legacy_fixture(raw) == []
        assert raw.execute(query).fetchall() == after


def test_published_index_survives_failed_same_content_rebuild(context,monkeypatch):
    from avatar.rag.indexing.service import revision,signature
    from avatar.models.embedding import EmbeddingSettings
    rag,uid,fid,store=prepared_index(context,monkeypatch)
    with account_database_access(uid):
        asyncio.run(rag.index('profile',fid,uid))
    with rag.database.connect() as db:
        row=rag.file(db,'profile',fid,uid)
        token=signature(EmbeddingSettings.current(db,uid),rag.chat.service.models.current(db,uid))
    with account_database_access(uid):
        active=rag.active_index('profile',fid,uid,revision(row),token)
        assert active and active['manifest']['expected_chunks']==2
        with account_database_access(uid):
            rag.sync({'id':uid},force=True)
        assert rag.active_index('profile',fid,uid,revision(row),token)['id']==active['id']
        def fail(*args):raise RuntimeError('simulated vector storage outage')
        with monkeypatch.context() as failed_storage, account_database_access(uid):
            failed_storage.setattr(store,'write',fail)
            asyncio.run(rag.index('profile',fid,uid))
        assert rag.active_index('profile',fid,uid,revision(row),token)['id']==active['id']

        with rag.database.connect(write=True) as db:
            db.execute("UPDATE attachments SET caption='changed' WHERE id=?",(fid,))
            changed=rag.file(db,'profile',fid,uid)
        assert rag.active_index('profile',fid,uid,revision(changed),token) is None
        with account_database_access(uid):
            rag.sync({'id':uid})
            asyncio.run(rag.index('profile',fid,uid))
        replacement=rag.active_index('profile',fid,uid,revision(changed),token)
        assert replacement and replacement['id'] != active['id']
        with rag.database.connect() as db:
            assert db.execute('SELECT id FROM file_rag_publications WHERE id=?', (active['id'],)).fetchone()
            assert not db.execute('SELECT 1 FROM file_rag_vectors WHERE publication_id=?', (active['id'],)).fetchone()


def test_lexical_index_finds_cjk_and_code_and_hides_staging(context,monkeypatch):
    from avatar.rag.stores.lexical import LexicalStore
    rag,uid,fid,store=prepared_index(context,monkeypatch);lexical=LexicalStore(rag.database)
    with account_database_access(uid):
        asyncio.run(rag.index('profile',fid,uid))
    with rag.database.connect() as db:
        document=db.execute('SELECT collection FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()
        ids=[row[0] for row in db.execute('SELECT record_id FROM file_rag_nodes WHERE file_id=?',(fid,))]
    collection=document[0]
    with account_database_access(uid):
        assert lexical.search(uid,collection,ids,['智能体协议'],12)
        assert lexical.search(uid,collection,ids,['retry_request'],12)
        assert lexical.search('another-user',collection,ids,['智能体协议'],12)==[]
        assert lexical.search(uid,collection,[],['retry_request'],12)==[]
        staged=(['not-published'],[{'file_id':fid,'source':'profile','filename':'new.txt'}],['hidden secret'])
        with account_database_access('another-user'), pytest.raises(PermissionError):
            lexical.stage(uid,collection,staged)
        with account_database_access(uid):
            lexical.stage(uid,collection,staged)
        assert lexical.search(uid,collection,['not-published'],['hidden'],12)==[]


def test_lexical_incomplete_write_does_not_publish(context,monkeypatch):
    from avatar.rag.stores.lexical import LexicalStore
    rag,uid,fid,_=prepared_index(context,monkeypatch)
    monkeypatch.setattr(LexicalStore,'contains',lambda *args,**kwargs:False)
    with account_database_access(uid):
        asyncio.run(rag.index('profile',fid,uid))
    with rag.database.connect() as db:assert db.execute('SELECT status FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()[0]=='failed'


def test_gc_cannot_delete_staging_records_during_publication(context,monkeypatch):
    import threading
    rag,uid,fid,store=prepared_index(context,monkeypatch)
    verified=threading.Event();resume=threading.Event();write=store.write;contains=store.contains
    def staged(*args):
        write(*args)
        with rag.database.connect(write=True) as db:db.execute('UPDATE file_rag_gc SET delete_after=to_timestamp(0) WHERE file_id=?',(fid,))
    def check(*args):
        result=contains(*args);verified.set();resume.wait(3);return result
    monkeypatch.setattr(store,'write',staged);monkeypatch.setattr(store,'contains',check)
    async def run():
        with account_database_access(uid):
            index=asyncio.create_task(rag.index('profile',fid,uid));prune=None
        try:
            assert await asyncio.to_thread(verified.wait,3)
            prune=asyncio.create_task(asyncio.to_thread(rag.prune))
            await asyncio.sleep(.05)
        finally:
            resume.set();await index
            if prune:await prune
    asyncio.run(run())
    with rag.database.connect() as db:
        doc=db.execute('SELECT status,collection FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()
        ids=[r[0] for r in db.execute('SELECT record_id FROM file_rag_nodes WHERE file_id=?',(fid,))]
    assert doc['status']=='ready' and ids
    with rag.database.connect() as db:
        assert ('profile',fid) in store.complete_publications(db,uid)


def test_worker_renews_foreground_index_lease(context,monkeypatch):
    from types import SimpleNamespace
    import avatar.rag.indexing.service as module
    rag,uid,fid,_=prepared_index(context,monkeypatch)
    clock=[1000.0]
    monkeypatch.setattr(module,'time',SimpleNamespace(time=lambda:clock[0],monotonic=lambda:clock[0]))
    original_vectors=rag.vectors
    async def check():
        cycle=asyncio.Event();started=asyncio.Event();release=asyncio.Event()
        async def dispatch(pending):
            cycle.set()
        monkeypatch.setattr(rag,'dispatch',dispatch)
        async def vectors(*args):
            started.set();await release.wait();return await original_vectors(*args)
        monkeypatch.setattr(rag,'vectors',vectors)
        worker=asyncio.create_task(rag.run());foreground=None
        try:
            await asyncio.wait_for(cycle.wait(),3)
            with account_database_access(uid):
                foreground=asyncio.create_task(rag.index('profile',fid,uid))
            await asyncio.wait_for(started.wait(),3)
            with rag.database.connect(write=True) as db:
                db.execute("UPDATE file_rag_documents SET lease_until=CURRENT_TIMESTAMP-interval '1 second' WHERE file_id=?", (fid,))
            clock[0]+=40
            for _ in range(150):
                with rag.database.connect() as db:
                    row=db.execute('SELECT status,lease_until>CURRENT_TIMESTAMP AS valid FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()
                if row['status']!='running' or row['valid']:break
                await asyncio.sleep(.02)
            assert row['status']=='running' and row['valid']
        finally:
            release.set()
            if foreground:await foreground
            worker.cancel();await asyncio.gather(worker,return_exceptions=True)
        with rag.database.connect() as db:
            assert db.execute('SELECT status FROM file_rag_documents WHERE file_id=?',(fid,)).fetchone()[0]=='ready'
    asyncio.run(check())


def test_startup_only_fails_expired_index_leases(context, monkeypatch):
    from datetime import UTC, datetime, timedelta

    rag, _, first, _ = prepared_index(context, monkeypatch)
    second = saved_file(context[1], 'expired.txt', b'expired')
    with rag.database.connect(write=True) as db:
        db.executemany("UPDATE file_rag_documents SET status='running',lease_until=? WHERE file_id=?",
                       [(datetime.now(UTC) + timedelta(seconds=300), first), (datetime.now(UTC) - timedelta(seconds=1), second)])

    async def check():
        started = asyncio.Event()
        monkeypatch.setattr(rag, 'dispatch', lambda pending: started.set())
        worker = asyncio.create_task(rag.run())
        try:
            await asyncio.wait_for(started.wait(), 3)
            with rag.database.connect() as db:
                states = dict(db.execute('SELECT file_id,status FROM file_rag_documents'))
            assert states[first] == 'running'
            assert states[second] == 'failed'
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(check())


@pytest.mark.parametrize('outcome', ['success', 'error', 'cancel'])
def test_old_index_completion_preserves_new_running_generation(context, monkeypatch, outcome):
    rag, owner, fid, _ = prepared_index(context, monkeypatch)
    prepare = rag.prepare

    async def replace_generation(*args):
        with rag.database.connect(write=True) as db:
            db.execute("UPDATE file_rag_documents SET generation=generation+1 WHERE file_id=?", (fid,))
        if outcome == 'error':
            raise ValueError('obsolete job')
        if outcome == 'cancel':
            raise asyncio.CancelledError()
        return await prepare(*args)

    monkeypatch.setattr(rag, 'prepare', replace_generation)
    if outcome == 'cancel':
        with pytest.raises(asyncio.CancelledError), account_database_access(owner):
            asyncio.run(rag.index('profile', fid, owner))
    else:
        with account_database_access(owner):
            asyncio.run(rag.index('profile', fid, owner))
    with rag.database.connect() as db:
        assert db.execute('SELECT status FROM file_rag_documents WHERE file_id=?', (fid,)).fetchone()[0] == 'running'


@pytest.mark.parametrize('status_code', [404, 503])
def test_unclaimed_index_error_leaves_claimed_job_alone(context, monkeypatch, status_code):
    from fastapi import HTTPException

    rag, owner, fid, _ = prepared_index(context, monkeypatch)

    async def other_worker_claimed(*args):
        with rag.database.connect(write=True) as db:
            db.execute("UPDATE file_rag_documents SET status='running' WHERE file_id=?", (fid,))
        raise HTTPException(status_code, 'stale lookup')

    monkeypatch.setattr(rag, 'index', other_worker_claimed)
    asyncio.run(rag.queued_index(('profile', fid, owner)))
    with rag.database.connect() as db:
        assert db.execute('SELECT status FROM file_rag_documents WHERE file_id=?', (fid,)).fetchone()[0] == 'running'


def test_index_status_can_read_profile_only_and_counts_partial(context, monkeypatch):
    app, user, _ = context
    file_id = saved_file(user, 'partial.txt', b'partial')
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE file_rag_documents SET status='partial' WHERE source='profile' AND file_id=?", (file_id,))
    def no_status_disk_scan(*args):
        raise AssertionError('Polling touched original storage')
    monkeypatch.setattr(app.state.chat.rag, 'original_available', no_status_disk_scan)
    url = '/api/me/file-index'
    value = user.get(url, params={'source': 'profile'}).json()
    assert set(value['summary']) == {'profile'}
    assert value['summary']['profile']['partial'] == 1
    assert all(row['source'] == 'profile' for row in value['items'])
    assert set(user.get(url).json()['summary']) == {'profile', 'chat'}
    assert user.get(url, params={'source': 'invalid'}).status_code == 422
    monkeypatch.setattr(app.state.chat.rag, 'original_available', lambda *a:False)
    missing = user.post(url+'/sync', json={}).json()
    assert any(r['file_id']==file_id and r['status']=='failed' and '原件' in r['error'] for r in missing['items'])
    monkeypatch.undo()
    restored = user.post(url+'/sync', json={}).json()
    assert any(r['file_id']==file_id and r['status']=='queued' for r in restored['items'])


# PostgreSQL exact-cosine retrieval and transactional pruning

def _publish_test_vectors(database, store, uid, collection, records, vectors):
    from avatar.rag.stores.lexical import LexicalStore
    from avatar.rag.stores.repository import init_documents, publish_in

    source, file_id = (records[1][0][field] for field in ('source','file_id'))
    with account_database_access(uid):
        store.write(uid,collection,records,vectors)
    assert store.contains(uid,collection,records[0])
    with database.connect(write=True) as db:
        init_documents(db,uid,source,[file_id])
        LexicalStore.stage_in(db,uid,collection,records)
        publish_in(db,publication=uid+'-publication',user_id=uid,source=source,file_id=file_id,
                   revision='r1',signature='sig',collection=collection,coverage='full',
                   record_ids=records[0],manifest={'complete':True})


def test_vectors_rank_only_visible_chunks_and_prune_atomically(pg_database):
    from avatar.rag.stores.postgres import PostgresFiles

    with pg_database.connect(write=True) as conn:
        for uid in ('alice','bob'):
            conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,?,'user',CURRENT_TIMESTAMP)",
                         (uid,uid,'hash'))
    store = PostgresFiles(pg_database)
    rows = [{'text':text,'page':page,'modality':'text'} for text,page in
            [('best',2),('second',3),('wrong page',1),('not granted',2)]]
    vectors = [[9.,0.],[1.,1.],[1.,0.],[1.,0.]]
    records = store.pack('profile','file-1','a.txt',rows,vectors,'full')
    ids = records[0]
    with account_database_access('alice'):
        store.write('alice','col',records,vectors)
    assert store.contains('alice','col',ids)
    assert not store.contains('alice','other-col',ids)
    assert not store.contains('unknown-user','col',ids)
    assert store.search('alice','col',ids,['second'],[[1.,0.]],FileQuery(query='q')) == []
    _publish_test_vectors(pg_database,store,'alice','col',records,vectors)
    _publish_test_vectors(pg_database,store,'bob','col',(ids,records[1],['private']*len(ids)),list(reversed(vectors)))
    plan = FileQuery(query='unmatched',page_start=2)
    found = store.search('alice','col',ids[:3],['unmatched'],[[1.,0.]],plan)
    assert [row['text'] for row in found] == ['best','second']
    assert store.search('unknown-user','col',ids,['second'],[[1.,0.]],plan) == []
    fused = store.search('alice','col',ids[:3],['second'],[[1.,0.]],plan)
    assert fused[0]['text'] == 'second'
    with pytest.raises(RuntimeError):
        with pg_database.connect(write=True) as conn:
            conn.execute('DELETE FROM file_rag_vectors WHERE user_id=? AND node_id=?',('alice',ids[0]))
            raise RuntimeError('rollback')
    assert [row['text'] for row in store.search('alice','col',ids[:3],[],[[1.,0.]],plan)] == ['best','second']
    with pg_database.connect(write=True) as conn:
        conn.execute('DELETE FROM file_rag_vectors WHERE user_id=? AND node_id=?',('alice',ids[0]))
    assert [row['text'] for row in store.search('alice','col',ids[:3],[],[[1.,0.]],plan)] == ['second']
    assert store.search('bob','col',ids,[],[[1.,0.]],plan)


def test_ranking_reads_current_published_vectors_and_lexical_terms(pg_database):
    from avatar.rag.stores.postgres import PostgresFiles

    with pg_database.connect(write=True) as conn:
        for uid in ('alice','bob'):
            conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,?,'user',CURRENT_TIMESTAMP)",
                         (uid,uid,'hash'))
    store = PostgresFiles(pg_database)
    rows = [dict(text=t, modality='text') for t in ('one','two')]
    records = store.pack('profile','f','f.txt',rows,[[1.,0.],[0.,1.]],'full')
    ids = records[0]
    for uid,vectors in [('alice',[[1.,0.],[0.,1.]]),('bob',[[0.,1.],[1.,0.]])]:
        _publish_test_vectors(pg_database,store,uid,'c',records,vectors)

    def first(uid,vector,allowed=ids):
        return store.search(uid,'c',allowed,[],[vector],FileQuery(query='q'))[0]['text']

    assert first('alice',[1.,0.])=='one'
    assert first('alice',[0.,1.])=='two'
    assert first('bob',[1.,0.])=='two'
    assert first('alice',[1.,0.],ids[1:])=='two'
    for _ in range(3):
        assert store.search('alice','c',ids,['two'],[],FileQuery(query='two'))[0]['text']=='two'
    with pg_database.connect(write=True) as conn:
        conn.execute("UPDATE file_rag_vectors SET tokens='changed',version=version+1 WHERE user_id=? AND node_id=?",
                     ('alice',ids[1]))
    assert store.search('alice','c',ids,['two'],[],FileQuery(query='two'))==[]
    assert store.search('alice','c',ids,['changed'],[],FileQuery(query='changed'))[0]['text']=='two'

    with pg_database.connect(write=True) as conn:
        conn.execute('UPDATE file_rag_vectors SET embedding=?,version=version+1 WHERE user_id=? AND node_id=?',
                     ([-1.,0.],'alice',ids[0]))
    assert first('alice',[1.,0.])=='two'
    with pg_database.connect(write=True) as conn:
        conn.execute('DELETE FROM file_rag_vectors WHERE user_id=? AND node_id=ANY(?::text[])',('alice',ids))
    assert store.search('alice','c',ids,[],[[1.,0.]],FileQuery(query='q'))==[]


def test_visual_index_preserves_errors_and_uses_non_thinking_budget(context,tmp_path,monkeypatch):
    from PIL import Image
    from types import SimpleNamespace
    from fastapi import HTTPException
    from avatar.models.client import ModelClient
    app,user,_=context;uid=current_user_id(user);rag=app.state.chat.rag
    path=tmp_path/'visual.png';Image.new('RGB',(20,20),'white').save(path)
    config={'provider':'custom','api_format':'openai','base_url':'http://10.0.0.23:5000/v1','model':'qwen3.8','vision_enabled':True,'max_tokens':16384,'context_tokens':32768,'encrypted_key':app.state.service.vault.encrypt('local')}
    row={'user_id':uid,'sha256':'test-visual-source'};seen=[]
    monkeypatch.setattr(rag.cache,'get',lambda *args:None)
    monkeypatch.setattr(rag.cache,'put',lambda *args:seen.append(args))
    async def success(settings,key,system,history,message):
        assert settings['max_tokens']==config['max_tokens']
        body=ModelClient().build_request(settings,key,system,history,message)[3]
        assert body['enable_thinking'] is False and body['chat_template_kwargs']=={'enable_thinking':False}
        return SimpleNamespace(text='图片文字',usage={},finish_reason='stop')
    monkeypatch.setattr(app.state.chat.model_client,'generate',success)
    with account_database_access(uid):
        assert asyncio.run(rag.describe(row,path,config))==('图片文字','llm_vision')
        assert asyncio.run(rag.describe(row,path.read_bytes(),config))==('图片文字','llm_vision')
        assert seen[0][3]==seen[1][3]
        seen.pop()
        assert len(seen)==1
        async def truncated(*args,**kwargs):return SimpleNamespace(text='未完成',usage={},finish_reason='length')
        monkeypatch.setattr(app.state.chat.model_client,'generate',truncated)
        with pytest.raises(HTTPException,match='Token 上限'):asyncio.run(rag.describe(row,path,config))
        assert len(seen)==1
        error=HTTPException(502,'上游具体解析错误')
        async def failed(*args,**kwargs):raise error
        monkeypatch.setattr(app.state.chat.model_client,'generate',failed)
        with pytest.raises(HTTPException) as caught:asyncio.run(rag.describe(row,path,config))
        assert caught.value is error and len(seen)==1


def test_model_configuration_probe_failure_preserves_settings_and_index(context,monkeypatch):
    from fastapi import HTTPException
    app,user,_=context
    first=user.put('/api/me/model-settings',json={'model_config_input':MODEL})
    assert first.status_code==200,first.text
    upload(user,'probe-preserve.txt')
    old_chat=user.get('/api/me/model-settings').json()
    old_embedding=user.get('/api/me/embedding-settings').json()
    uid=current_user_id(user)
    def snapshot():
        with app.state.database.connect() as db:
            return [tuple(row) for row in db.execute('SELECT * FROM file_rag_documents WHERE user_id=?',(uid,))]
    before=snapshot()
    async def fail(*args,**kwargs):raise HTTPException(502,'upstream unavailable')
    monkeypatch.setattr(app.state.chat.model_client,'generate',fail)
    response=user.put('/api/me/model-settings',json={'model_config_input':{**MODEL,'model':'unavailable-model'},'updated_at':old_chat['updated_at']})
    assert response.status_code==502 and '未保存配置' in response.json()['detail']
    assert user.get('/api/me/model-settings').json()==old_chat
    assert snapshot()==before
    monkeypatch.setattr('avatar.models.embedding.embed',fail)
    response=user.put('/api/me/embedding-settings',json={'provider':'custom','base_url':'https://example.com/v1','model':'unavailable','api_key':'local','dimensions':64,'updated_at':old_embedding['updated_at']})
    assert response.status_code==502
    assert user.get('/api/me/embedding-settings').json()==old_embedding
    assert snapshot()==before


def test_source_footer_uses_observed_sources_and_honors_omission():
    from avatar.rag.service import MaterialRag

    sources = [{'file_id':'pdf', 'filename':'report_[final].pdf', 'type':'RAG'},
               {'file_id':'pdf', 'filename':'report_[final].pdf', 'type':'源文件'}]
    config = {'_material_sources':sources}
    footer = MaterialRag.source_footer((config, '', '', []))
    assert footer.count('report\\_\\[final\\].pdf') == 2
    assert '· RAG' in footer and '· 源文件' in footer
    assert MaterialRag.source_footer(({**config, '_omit_source_citations':True}, '', '', [])) == ''


def test_embedding_retries_only_transient_failures(monkeypatch):
    from avatar.models import embedding
    from avatar.models.diagnostics import transport_error
    from fastapi import HTTPException
    calls=[];delays=[]
    async def once(*args):
        calls.append(1)
        if len(calls)<4:raise transport_error(502,'connection lost')
        return [[1.0]],{}
    async def delay(value):delays.append(value)
    monkeypatch.setattr(embedding,'_embed_once',once)
    monkeypatch.setattr(embedding.asyncio,'sleep',delay)
    assert asyncio.run(embedding.embed(None,{},'local',['query']))==([[1.0]],{})
    assert len(calls)==4 and delays==[2,5,10]
    async def permanent(*args):raise HTTPException(502,'invalid dimension')
    monkeypatch.setattr(embedding,'_embed_once',permanent)
    with pytest.raises(HTTPException,match='invalid dimension'):
        asyncio.run(embedding.embed(None,{},'local',['query']))
    assert delays==[2,5,10]


@pytest.mark.parametrize(('supported','expected'),[
    ('image','image'),
    ('content-parts','content-parts'),
])
def test_multimodal_embedding_probes_provider_format(supported,expected):
    from avatar.models import embedding
    from avatar.models.client import ModelClient
    from tests.support import fake_dns
    import httpx,json
    seen=[]
    def upstream(request):
        body=json.loads(request.content);item=body['input'][0]
        actual='content-parts' if 'content' in item else 'image'
        seen.append((actual,item))
        if actual!=supported:
            return httpx.Response(400,json={'error':{'code':'400','type':'invalid_request_error',
                                                     'message':'unsupported input shape'}})
        return httpx.Response(200,json={'data':[{'index':0,'embedding':[0.5]}],
                                        'usage':{'total_tokens':2}})
    config={'model':'vision-embed','base_url':'https://example.com/v1','dimensions':1,
            'context_tokens':4096,'multimodal_enabled':True}
    client=ModelClient(httpx.MockTransport(upstream),resolver=fake_dns)
    image={'image':'data:image/jpeg;base64,AAAA'}
    assert asyncio.run(embedding.probe_image_format(client,config,'key'))==expected
    assert [mode for mode,_ in seen]==(['image'] if supported=='image' else ['image','content-parts'])
    seen.clear()
    runtime_config=dict(config)
    vectors,usage=asyncio.run(embedding.embed(client,runtime_config,'key',[image]))
    assert vectors==[[0.5]] and usage=={'total_tokens':2} and seen[-1][0]==expected
    assert runtime_config['_embedding_image_format']==expected
    from types import SimpleNamespace
    saved=dict(config,encrypted_key='mock')
    vault=SimpleNamespace(decrypt=lambda value:'key')
    seen.clear()
    for batch in (['text'],[image],[image]):
        asyncio.run(embedding.prepare_image_format(client,vault,saved,batch))
    assert saved['_embedding_image_format']==expected
    assert [mode for mode,_ in seen]==(['image'] if supported=='image' else ['image','content-parts'])


def test_verify_api_stores_probed_multimodal_embedding_format(monkeypatch):
    from avatar.models import embedding as embedding_api
    from avatar.models import model_settings
    calls=[]
    async def embed(*args):calls.append('text')
    async def probe(*args):calls.append('probe');return 'content-parts'
    monkeypatch.setattr(embedding_api,'embed',embed)
    monkeypatch.setattr(embedding_api,'probe_image_format',probe)
    monkeypatch.setattr(model_settings,'model_key',lambda vault,config:'key')
    config={'model':'vision','base_url':'https://example.com/v1','encrypted_key':'encrypted',
            'multimodal_enabled':True}
    asyncio.run(model_settings.verify_api(None,config,None,embedding=True))
    assert config['_embedding_image_format']=='content-parts' and calls==['text','probe']


def test_direct_image_embedding_input_is_bounded(tmp_path):
    from PIL import Image
    from avatar.files.parsing.images import image_input
    import base64,random
    path=tmp_path/'noise.jpg'
    raw=random.Random(7).randbytes(900*900*3)
    Image.frombytes('RGB',(900,900),raw).save(path,quality=95)
    item=image_input(path)
    assert set(item)=={'image'}
    url=item['image']
    assert url.startswith('data:image/jpeg;base64,')
    assert len(base64.b64decode(url.split(',',1)[1]))<=512*1024


def test_cached_embedding_batches_fit_request_body_limit(monkeypatch):
    import json
    from contextlib import nullcontext
    from types import SimpleNamespace
    from avatar.models import artifact_cache
    database=SimpleNamespace(write=lambda scope:nullcontext(None))
    cache=artifact_cache.ArtifactCache(database)
    saved={}
    def read(owner,kind,signature,digests):
        return {d:saved[d] for d in digests if d in saved}
    def write(owner,kind,signature,pairs,**kwargs):
        saved.update((artifact_cache.fingerprint(key),value) for key,value in pairs)
    monkeypatch.setattr(cache,'_read',read)
    monkeypatch.setattr(cache,'_put_batch',write)
    monkeypatch.setattr(artifact_cache,'prune',lambda *args: None)
    owner='cache-owner'
    inputs=['x'*260_000+str(index) for index in range(4)]
    inputs.extend([{'image':'first'},{'image':'second'},'short text'])
    seen=[]
    async def generate(batch):
        seen.append(list(batch))
        return [[len(item)] for item in batch]
    config={'provider':'custom','api_format':'openai','base_url':'http://example.invalid/v1',
            'model':'embedding','dimensions':1,'_embedding_image_format':'image'}
    vectors=asyncio.run(cache.vectors(owner,config,inputs,generate))
    assert vectors==[[len(item)] for item in inputs]
    assert [item for batch in seen for item in batch]==inputs
    for batch in seen:
        assert len(batch)<=8
        if any(isinstance(item,dict) for item in batch):
            assert len(batch)==1
        payload={'model':'x'*160,'input':batch,'encoding_format':'float'}
        assert len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())<=900*1024
    seen.clear()
    alternate={**config,'_embedding_image_format':'content-parts'}
    for current in (alternate,alternate,config):
        assert asyncio.run(cache.vectors(owner,current,inputs,generate))==vectors
    assert seen==[[inputs[-3]],[inputs[-2]]]


def test_embedding_capability_refresh_preserves_probed_format(monkeypatch):
    from avatar.models.capabilities import apply_capabilities
    config={'provider':'custom','api_format':'openai','base_url':'https://example.com/v1',
            'model':'vision-embed','dimensions':64,'multimodal_enabled':False}
    info={'category':'embedding','embedding_input':'multimodal','embedding_source':'api',
          'input_modalities':['text','image'],'embedding_image_format':'image'}
    result=apply_capabilities(config,info,embedding=True)
    assert result['multimodal_enabled'] and result['_embedding_image_format']=='image'
    verified={**config,'_embedding_image_format':'content-parts'}
    assert apply_capabilities(verified,info,embedding=True)['_embedding_image_format']=='content-parts'
    from avatar.runtime import model_changes
    calls=[]
    monkeypatch.setattr(model_changes,'invalidate',lambda db,owner,force:calls.append(('index',force)))
    monkeypatch.setattr(model_changes,'schedule',lambda db,owner,embedding:calls.append(('soul',embedding)))
    model_changes.model_changed(None,'owner',result,{**result,'_embedding_image_format':'content-parts'},embedding=True)
    assert calls==[('index',False),('soul',True)]


def test_multimodal_embedding_requests_are_serialized_per_model(monkeypatch):
    from avatar.models import embedding
    active=max_active=0
    async def once(*args):
        nonlocal active,max_active
        active+=1;max_active=max(max_active,active)
        await asyncio.sleep(.03)
        active-=1
        return [[1.0]],{}
    monkeypatch.setattr(embedding,'_embed_once',once)
    config={'provider':'custom','api_format':'openai','base_url':'https://example.com/v1',
            'model':'vision-embed','dimensions':1,'multimodal_enabled':True,
            '_embedding_image_format':'image'}
    image={'image':'data:image/jpeg;base64,AAAA'}
    async def check():
        await asyncio.gather(*(embedding.embed(None,dict(config),'key',[image]) for _ in range(4)))
    asyncio.run(check())
    asyncio.run(check())
    assert max_active==1


def test_atomic_original_read_preserves_cursor_and_checks_private_access(provisioned_context, monkeypatch):
    from fastapi import HTTPException

    app, user, _ = provisioned_context
    content = 'Native text. ' * 1500
    identifier = saved_file(user, 'private-notes.txt', content.encode())
    uid = current_user_id(user)
    with app.state.database.connect(write=True) as db:
        aic = db.execute('SELECT aic FROM avatars WHERE user_id=?', (uid,)).fetchone()[0]
        db.execute("UPDATE attachments SET visibility='private' WHERE id=?", (identifier,))

    async def generate(*args, **kwargs):
        pytest.fail('original read called a generative model')

    rag = app.state.chat.rag
    monkeypatch.setattr(rag.chat.model_client, 'generate', generate)
    scope = (uid, aic, {'id':'named-read'}, [], True)
    with account_database_access(uid):
        first = asyncio.run(rag.read_tool(scope, {'file_id':identifier}))
        assert not first.content['complete']
        second = asyncio.run(rag.read_tool(scope, {'file_id':identifier, **first.content['next']}))
        assert first.content['pages'][0]['text'] + second.content['pages'][0]['text'] == content
        assert second.content['complete']
        assert first.sources == [{'file_id':identifier, 'filename':'private-notes.txt', 'type':'源文件'}]
        assert first.revisions == second.revisions
        with pytest.raises(HTTPException) as denied:
            asyncio.run(rag.read_tool((*scope[:-1], False), {'file_id':identifier}))
        assert denied.value.status_code == 404


def test_atomic_pdf_read_keeps_a_cursor_through_blank_pages(tmp_path):
    from pypdf import PdfWriter
    from avatar.rag.reading import ReadRequest, read_original_tool

    path = tmp_path / 'blank.pdf'
    writer = PdfWriter()
    for _ in range(17):
        writer.add_blank_page(width=100, height=100)
    writer.write(path)

    request = ReadRequest(file_id='pdf', mode='full')
    first, images, audio = asyncio.run(read_original_tool(path, path.name, 'application/pdf',
                                                         request, vision=False, audio=False))
    assert len(first['pages']) == 16 and not first['complete']
    assert first['next'] == {'start':17, 'offset':0}
    assert not (images or audio)
    second, _, _ = asyncio.run(read_original_tool(path, path.name, 'application/pdf',
                                                 ReadRequest(file_id='pdf', **first['next']),
                                                 vision=False, audio=False))
    assert second['complete'] and second['empty_pages'] == [17]


def test_encrypted_pdf_publishes_metadata_and_filename_changes_revision(tmp_path):
    from types import SimpleNamespace
    from pypdf import PdfWriter
    from avatar.rag.indexing.service import FileRag, native_text, revision

    path = tmp_path / 'private.pdf'
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt('fixture-password')
    writer.write(path)
    parsed = native_text(path, '.pdf')
    assert parsed['status'] == 'encrypted'
    assert parsed['text'] == '' and parsed['pages_read'] == 0
    row = {'user_id':'owner', 'sha256':'abc', 'filename':'private.pdf',
           'caption':'会议', 'content_type':'application/pdf'}
    assert revision(row) != revision({**row, 'filename':'renamed.pdf'})
    assert revision(row) == revision({**row, 'relative_path':'moved/private.pdf'})
    from avatar.rag.service import _read_revision
    assert _read_revision(row) != _read_revision({**row, 'relative_path':'moved/private.pdf'})

    async def execute(owner, stage, function, *args):
        return function(*args)
    rag = SimpleNamespace(work=SimpleNamespace(perform=execute),
                          cache=SimpleNamespace(get=lambda *a:parsed, put=lambda *a:None))
    rows, coverage = asyncio.run(FileRag._prepare(rag, row, {}, {}, path, '.pdf', vector=True, coverage=[]))
    assert coverage == 'metadata_only:encrypted'
    assert len(rows) == 1 and '会议' in rows[0]['text'] and '已加密' in rows[0]['text']


def test_pdf_visuals_ignore_page_rules_and_keep_charts(tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject
    from avatar.files.parsing.document_images import pdf_images, pdf_visual_pages
    from PIL import Image
    from io import BytesIO

    path = tmp_path / 'chart.pdf'
    writer = PdfWriter()
    for ops in (b'0 0 200 200 re f 10 190 m 110 190 l S 1 1 20 40 re S',
                b'2 30 m 30 40 l 55 30 l 60 55 l S',
                b'3 4 m 20 50 80 20 120 35 c S',
                b'40 30 22 50 re f 95 30 22 90 re f',
                b'20 40 m 60 40 l 60 70 l 100 70 l 100 120 l S',
                b'10 30 30 12 re f 40 30 49 12 re f 89 30 66 12 re f'):
        page = writer.add_blank_page(width=200, height=200)
        stream = DecodedStreamObject()
        stream.set_data(ops)
        page[NameObject('/Contents')] = writer._add_object(stream)
    writer.write(path)
    assert list(pdf_visual_pages(PdfReader(path))) == [2, 3, 4, 5]
    pictures = list(pdf_images(path))
    assert [p['page'] for p in pictures] == [2, 3, 4, 5]
    for item in pictures:
        assert max(Image.open(BytesIO(item['data'])).size) <= 1600
        assert len(item['data']) <= 1024**2


def test_pdf_visual_batch_uses_spare_capacity_and_drains_cancellation():
    from types import SimpleNamespace
    from avatar.rag.indexing.service import FileRag

    async def check():
        controller = ResourceController(ResourcePolicy(max_jobs=8, query_reserved=1), sampler=lambda:quiet())
        peak, active = 0, 0
        hold = asyncio.Event()
        started = asyncio.Event()

        async def describe(row, data, model, *, bounded_jpeg):
            nonlocal active, peak
            assert bounded_jpeg
            async with controller.slot(row['user_id'], 'vision'):
                active += 1
                peak = max(active, peak)
                try:
                    started.set()
                    if model.get('wait'):
                        await hold.wait()
                    await asyncio.sleep(.01)
                    return str(data), 'llm_vision'
                finally:
                    active -= 1

        rag = SimpleNamespace(resources=controller, describe=describe)
        batch = [{'data':i} for i in range(3)]
        async def process(model):
            async with controller.slot('owner', 'index'):
                return await FileRag._describe_batch(rag, {'user_id':'owner'}, batch, model, bounded_jpeg=True)

        assert await process({}) == [(str(i), 'llm_vision') for i in range(3)]
        assert 1 < peak <= 3
        assert not controller.active_jobs
        started.clear()
        task = asyncio.create_task(process({'wait':True}))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not active and not controller.active_jobs

        controller.current_jobs = 12
        controller.limits['vision'] = 10
        leases = [controller.try_reserve('owner', 'vision') for _ in range(3)]
        assert all(leases) and controller.try_reserve('owner', 'vision') is None
        other = controller.try_reserve('peer', 'vision')
        assert other is not None
        other.release()
        for lease in leases:
            lease.release()

        controller.current_jobs = 2
        controller.reserved = 1
        peak = 0
        assert len(await asyncio.wait_for(process({}), 2)) == 3
        assert peak == 1 and not controller.active_jobs

    asyncio.run(check())
