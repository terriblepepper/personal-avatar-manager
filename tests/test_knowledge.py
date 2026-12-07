"""Soul 学习、EverOS 队列与快照恢复。"""
import asyncio
from datetime import UTC
import base64
import hashlib
import json
from pathlib import Path

import pytest
from everos.core.persistence import MemoryRoot

from avatar.conversation.message_repository import insert_message
from avatar.core.database_access import account_database_access
from tools.everos import worker
from tests.support import MODEL, current_user_id, login, word_document


# everos resume

OWNER = 'a' * 64
PROJECT = 'build-' + 'b' * 32


def test_seed_validates_all_before_publishing_and_repairs_legacy_prefix(tmp_path):
    root = MemoryRoot(tmp_path)
    source = root.users_dir('avatar-soul', 'learning') / OWNER
    target = root.users_dir('avatar-soul', PROJECT) / OWNER
    episode = Path('episodes/episode-20261118.md')
    (source / episode.parent).mkdir(parents=True)
    (source / episode).write_text('original\n')
    manifest = Path('episodes/.avatar-sources.json')
    (source / manifest).write_text('["old"]')
    (source / 'user.md').symlink_to(tmp_path / 'private')
    with pytest.raises(ValueError):
        asyncio.run(worker.seed_tree(root, OWNER, 'learning', PROJECT))
    assert not target.exists()
    (source / 'user.md').unlink()
    (source / 'user.md').write_text('profile\n')
    (target / episode.parent).mkdir(parents=True)
    (target / episode).write_text('original\n')
    asyncio.run(worker.seed_tree(root, OWNER, 'learning', PROJECT))
    assert (target / episode).read_text() == 'original\n'
    assert (target / 'user.md').read_text() == 'profile\n'
    assert json.loads((target / manifest).read_text()) == ['old']


def test_published_update_recovers_manifest_and_keeps_other_projects(tmp_path, monkeypatch):
    root = MemoryRoot(tmp_path)
    project = worker.ProjectFiles(root, OWNER, PROJECT)
    other = worker.ProjectFiles(root, OWNER, 'learning')
    other.publish({'user.md':'other'})
    project.publish({'user.md':'before'})
    replace = worker.os.replace
    def interrupted(source, destination):
        if Path(destination) == project.directory / 'episodes/.avatar-sources.json':
            raise OSError('interrupted')
        return replace(source, destination)
    with monkeypatch.context() as m:
        m.setattr(worker.os, 'replace', interrupted)
        with pytest.raises(OSError):
            project.publish({'user.md':'after', 'episodes/.avatar-sources.json':'{"processed":["entry"]}'})
    project.recover()
    project.recover()
    assert (project.directory / 'user.md').read_text() == 'after'
    assert json.loads((project.directory / 'episodes/.avatar-sources.json').read_text())['processed'] == ['entry']
    assert (other.directory / 'user.md').read_text() == 'other'


def test_completed_result_replayed_before_index_startup(tmp_path, monkeypatch):
    project = worker.ProjectFiles(MemoryRoot(tmp_path), OWNER, PROJECT)
    payload = dict(owner=OWNER, project=PROJECT, root=str(tmp_path), source_id='c' * 64,
                   dimensions=2, embedding_model='fake', index_signature='d' * 24,
                   embedding_enabled=False, evidence={})
    result = {'memories':{'episodes':[]}}
    project.save_result(payload, result)
    emitted = []
    monkeypatch.setattr(worker, 'emit_done', emitted.append)
    asyncio.run(worker.main(payload))
    assert emitted == [result]
    assert project.result({**payload, 'evidence':{'new':'changed'}}) is None


def test_everos_episode_profile_and_completed_receipt_offline(tmp_path):
    import subprocess
    import sys
    payload = dict(owner=OWNER, project=PROJECT, root=str(tmp_path), source_id='e' * 64,
                   dimensions=8, embedding_model='offline', index_signature='f' * 24,
                   embedding_enabled=True, media=[{'filename':'sample','caption':'synthetic','marker':'fixture'}],
                   evidence={'new_style_observations':['synthetic']})
    files = worker.ProjectFiles(MemoryRoot(tmp_path), OWNER, PROJECT)
    files.save_result(payload, {'Subject':'Recovered','Summary':'summary','Content':'fixture'}, 'episode')
    files.save_result(payload, {'id':'profile_'+OWNER,'user_id':OWNER,'summary':'synthetic','profile_timestamp_ms':1,
                                'implicit_traits':[],'explicit_info':[]}, 'profile')
    command = [sys.executable, '-I', str(Path(worker.__file__))]
    queue = {}
    records = []
    def parent_reply(message):
        kind = message['type']
        if kind == 'embed':
            return {'result':[[1.0]+[0.0]*7 for _ in message['texts']]}
        if kind == 'pg':
            operation = message['operation']
            if operation == 'ensure':
                return {'result':{'ready':True}}
            if operation in ('queue_upsert','queue_sync'):
                for row in message['rows']:
                    queue[row['md_path']] = dict(row, status='pending', change_type=row.get('change_type','modified'), retry_count=0)
                return {'result':{'queued':len(message['rows'])}}
            if operation == 'queue_claim':
                rows = [dict(row, status='processing') for row in queue.values() if row['status'] == 'pending']
                for row in rows:
                    queue[row['md_path']]['status'] = 'processing'
                return {'result':{'rows':rows}}
            if operation == 'existing_vectors':
                return {'result':{'rows':[row for row in records if row.get('md_path') == message.get('md_path')]}}
            if operation == 'has_episode_vectors':
                return {'result':{'ready':any(row['kind']=='episode' and (row.get('embedding') or row.get('subject_embedding')) for row in records)}}
            if operation == 'upsert_file':
                records[:] = [row for row in records if row.get('md_path') != message['md_path']] + message['records']
                return {'result':{'upserted':len(message['records'])}}
            if operation == 'delete_file':
                records[:] = [row for row in records if row.get('md_path') != message['md_path']]
                return {'result':{'deleted':1}}
            if operation == 'vector_begin':
                return {'result':{'begun':True}}
            if operation == 'vector_chunk':
                records.extend(message['records'])
                return {'result':{'staged':len(message['records'])}}
            if operation == 'vector_commit':
                return {'result':{'committed':len(records)}}
            if operation == 'vector_commit_file':
                return {'result':{'committed':len(records)}}
            if operation == 'queue_complete':
                for row in message['rows']:
                    queue[row['md_path']]['status'] = 'done'
                return {'result':{'completed':True}}
            if operation == 'search':
                rows = [{'kind':row['kind'],'record_id':row['record_id'],'group_name':row['group'],
                         'title':row['title'],'summary':row['summary'],'content':row['content'],
                         'metadata':row['metadata'],'score':1.0} for row in records if row['kind']=='episode']
                return {'result':{'rows':rows}}
            if operation == 'profile':
                row=next((row for row in records if row['kind']=='user_profile'),None)
                return {'result':{'row':row}}
        raise AssertionError('unexpected worker RPC: '+kind)
    def call(request):
        process = subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE,text=True)
        try:
            process.stdin.write(json.dumps(request)+'\n');process.stdin.flush()
            while line := process.stdout.readline():
                message = json.loads(line)
                if message['type'] == 'done':
                    return message['result']
                process.stdin.write(json.dumps(parent_reply(message))+'\n');process.stdin.flush()
            raise AssertionError(process.stderr.read()[-2500:])
        finally:
            process.stdin.close();process.wait(timeout=45)
            process.stdout.close();process.stderr.close()
    first = call(payload)
    assert call(payload) == first
    tree = call({**payload,'operation':'tree'})
    assert sorted(node['title'] for node in tree['nodes']) == ['Recovered', 'sample']
    assert (files.directory / 'user.md').is_file()
    assert not list(tmp_path.rglob('*.db'))
    assert not list(tmp_path.rglob('*.sqlite3'))
def test_soul_embedding_uncertain_response_is_single_shot(monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import AsyncMock
    from avatar.models import embedding
    error = HTTPException(502, 'result unconfirmed')
    error.retryable = True
    request = AsyncMock(side_effect=error)
    monkeypatch.setattr(embedding, '_embed_once', request)
    with pytest.raises(HTTPException):
        asyncio.run(embedding.embed(None, {}, None, ['synthetic'], retry_uncertain=False))
    request.assert_awaited_once()


def test_parent_ack_only_accepts_running_owned_build(tmp_path, pg_database):
    from avatar.core.db import now
    from avatar.knowledge.build_worker import SoulBuildWorker
    from avatar.knowledge.service import KnowledgeService
    db = pg_database
    with db.connect(write=True) as conn:
        conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','unused','user',?)", (now(),))
        conn.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at)
                        VALUES('build','owner','','[]','{}','1','canceled','',?,?)""", (now(), now()))
    workspace = KnowledgeService(db, None)
    runner = SoulBuildWorker(workspace)
    bridge = workspace.memory
    owner, private = bridge.scope('owner')
    payload = dict(root=str(private),owner=owner,project=PROJECT,source_id='9'*64)
    result = {'memories':{'episodes':[]}}
    worker.ProjectFiles(MemoryRoot(private),owner,PROJECT).save_result(payload,result)
    row = {'id':'build','user_id':'owner'}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bridge.request(payload,row,fingerprint='verified',worker=runner))
    with db.connect(write=True) as conn:
        assert conn.execute("SELECT memory_fingerprint FROM soul_builds WHERE id='build'").fetchone()[0] == ''
        conn.execute("UPDATE soul_builds SET status='running' WHERE id='build'")
    assert asyncio.run(bridge.request(payload,row,fingerprint='verified',worker=runner)) == result
    with db.connect() as conn:
        assert conn.execute("SELECT memory_fingerprint FROM soul_builds WHERE id='build'").fetchone()[0] == 'verified'


def test_cross_project_tree_reads_while_model_is_pending(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    builds=[]
    async def slow_compile(*args):
        builds.append(args[0]['project'])
        entered.set()
        await release.wait()
        return {'memories':{}}
    monkeypatch.setattr(worker, 'compile_memory', slow_compile)
    monkeypatch.setattr(worker, 'emit_done', lambda result:None)
    args = dict(owner=OWNER, root=str(tmp_path), project=PROJECT)
    async def check():
        running = asyncio.create_task(worker.main(args))
        await asyncio.wait_for(entered.wait(), 4)
        duplicate = asyncio.create_task(worker.main(dict(args)))
        try:
            await asyncio.wait_for(worker.main({**args, 'project':'learning', 'operation':'tree'}), 2)
            assert not duplicate.done()
        finally:
            release.set()
            await asyncio.gather(running,duplicate)
        assert builds == [PROJECT]
    asyncio.run(check())


def test_compile_verifies_effective_seed_and_model_for_both_caches(tmp_path, monkeypatch, pg_database):
    from fastapi import HTTPException
    from avatar.core.db import now
    from avatar.knowledge.build_worker import SoulBuildWorker
    from avatar.knowledge.service import KnowledgeService
    from avatar.knowledge.everos_memory import EmbeddingSettings
    database=pg_database
    with database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','unused','user',?)", (now(),))
        for build,status in [('legacy','approved'),('target','running')]:
            db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at)
                          VALUES(?,'owner','','[]','{}','1',?,'',?,?)""", (build,status,now(),now()))
        db.execute("INSERT INTO active_souls VALUES('owner','legacy')")
    monkeypatch.setattr(EmbeddingSettings,'current',lambda *args:{'encrypted_key':'test','model':'embed','dimensions':2})
    workspace = KnowledgeService(database, None)
    runner = SoulBuildWorker(workspace)
    bridge = workspace.memory
    source=bridge.project({'id':'legacy','origin':'build'})
    row=dict(id='target',user_id='owner',origin='build',memory_tree={'source_project':source})
    calls=[]
    async def request(payload,row,config,key,embedding,fingerprint,media,*,worker):
        assert worker is runner
        calls.append((payload,fingerprint))
        return {'model':config['model']}
    monkeypatch.setattr(bridge,'request',request)
    def compile(model):
        return asyncio.run(bridge.compile(row,{'model':model},'test',{'fact':'synthetic'},worker=runner))
    connect=database.connect
    def off_loop(*args,**kwargs):
        try:asyncio.get_running_loop()
        except RuntimeError:return connect(*args,**kwargs)
        raise AssertionError('Soul compile accessed DB on the event loop')
    monkeypatch.setattr(database,'connect',off_loop)
    first=compile('a')
    assert calls[0][0]['source_project']==''
    row.update(memory_fingerprint=calls[0][1],memory_context=first)
    assert compile('a')==first and len(calls)==1
    assert compile('b')=={'model':'b'} and len(calls)==2
    assert all(worker.ProjectFiles.fingerprint(payload)==fingerprint for payload,fingerprint in calls)
    with database.connect(write=True) as db:
        db.execute("UPDATE soul_builds SET memory_fingerprint='confirmed' WHERE id='legacy'")
    with pytest.raises(HTTPException,match='记忆'):
        compile('a')


def test_postgres_bridge_scope_and_vector_round_trip(pg_database,monkeypatch):
    from types import SimpleNamespace
    from avatar.contracts.db import AccountScope
    from avatar.knowledge.everos_memory import EverOSMemory
    bridge=EverOSMemory(SimpleNamespace(database=pg_database))
    transactions=[]
    connect=pg_database.connect
    owner='owner'
    with connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'fixture','user','2026-12-07T00:00:00Z')",
                   (owner, owner))
    read, write = pg_database.read, pg_database.write

    def tracked_read(scope, **kwargs):
        transactions.append(('read', scope))
        return read(scope, **kwargs)

    def tracked_write(scope, **kwargs):
        transactions.append(('write', scope))
        return write(scope, **kwargs)

    monkeypatch.setattr(pg_database,'read',tracked_read)
    monkeypatch.setattr(pg_database,'write',tracked_write)
    index='3'*24
    project='build-'+'4'*32
    assert bridge.postgres(owner,{'operation':'ensure','project':project,'index_signature':index})=={'ready':True}
    assert bridge.postgres(owner,{'operation':'ensure','project':project,'index_signature':index})=={'ready':True}
    bridge.postgres(owner,{'operation':'vector_begin','project':project,'index_signature':index,'generation':'5'*32})
    bridge.postgres(owner,{'operation':'vector_chunk','project':project,'index_signature':index,'generation':'5'*32,
        'records':[{'kind':'episode','record_id':'one','group':'daily','title':'T','summary':'S','content':'C','metadata':{'synthetic':True},'embedding':[1.0,0.0]}]})
    assert bridge.postgres(owner,{'operation':'vector_commit','project':project,'index_signature':index,'generation':'5'*32})=={'committed':1}
    found=bridge.postgres(owner,{'operation':'search','project':project,'index_signature':index,'query':'C','method':'hybrid','embedding':[1.0,0.0]})
    assert found['rows'][0]['record_id']=='one'
    assert transactions==[('write',AccountScope(owner))]*3+[('read',AccountScope(owner))]


# PostgreSQL-only EverOS queue, real[] vectors, and scope isolation

@pytest.fixture
def pg_connection(postgres_url):
    from avatar.core.postgres import PostgresDatabase
    from avatar.runtime.schema import install_schema
    database=PostgresDatabase(postgres_url,schema=install_schema)
    try:
        database.initialize()
        with database.connect(write=True) as connection:
            connection.executemany("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'fixture','user','2026-12-07T00:00:00Z')",
                                   [('everos-a','everos-a'),('everos-b','everos-b')])
            yield connection
    finally:
        database.close()


def test_scoped_queue_claim_and_real_array_vectors(pg_connection):
    from avatar.knowledge import everos_repository

    owner_a, owner_b = hashlib.sha256(b'everos-a').hexdigest(), hashlib.sha256(b'everos-b').hexdigest()
    index = 'c' * 24
    project = 'build-' + 'd' * 32
    other_project = 'build-' + 'e' * 32
    everos_repository.queue_upsert(pg_connection, everos_repository.EverOSScope('everos-a', index), project, [{'md_path':'episodes/a.md','kind':'episode','mtime':1}])
    everos_repository.queue_upsert(pg_connection, everos_repository.EverOSScope('everos-a', index), other_project, [{'md_path':'episodes/a.md','kind':'episode','mtime':2}])
    everos_repository.queue_upsert(pg_connection, everos_repository.EverOSScope('everos-b', index), project, [{'md_path':'episodes/a.md','kind':'episode','mtime':3}])
    pg_connection.raw.commit()
    claimed = everos_repository.queue_claim(pg_connection, everos_repository.EverOSScope('everos-a', index), project, limit=10)
    assert [(row['md_path'], row['kind']) for row in claimed] == [('episodes/a.md', 'episode')]
    everos_repository.replace_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project, [{
        'kind':'episode','record_id':'record-a','group':'daily','title':'A','summary':'S','content':'A style',
        'metadata':{'synthetic':True},'embedding':[1.0,0.0,0.0],
    }])
    found = everos_repository.search_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project, 'A style', method='hybrid', embedding=[1.0,0.0,0.0])
    assert found[0]['record_id'] == 'record-a' and found[0]['score'] > 0
    assert everos_repository.search_vectors(pg_connection, everos_repository.EverOSScope('everos-b', index), project, 'A style', method='hybrid', embedding=[1.0,0.0,0.0]) == []
    assert 'embedding' not in found[0] and 'subject_embedding' not in found[0]
    kinds = {'everos_vectors': 'p', **{table: 'r' for table in
             ('everos_queue', 'everos_archive_rows', 'everos_archive_blobs', 'everos_vector_stage')}}
    assert all(pg_connection.execute("SELECT relkind FROM pg_class WHERE oid=CAST(? AS regclass)", (table,))
               .fetchone()[0] == kind for table, kind in kinds.items())
    declared = pg_connection.execute("SELECT pg_typeof(embedding) AS kind FROM everos_vectors LIMIT 1").fetchone()['kind']
    assert str(declared) == 'real[]'


def test_vector_replacement_removes_only_current_project(pg_connection):
    from avatar.knowledge import everos_repository

    owner, index = hashlib.sha256(b'everos-a').hexdigest(), '1' * 24
    project_a, project_b = 'build-' + '2' * 32, 'build-' + '3' * 32
    base = {'kind':'episode','group':'daily','title':'T','summary':'S','content':'C','metadata':{},'embedding':[1.0,0.0]}
    everos_repository.replace_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project_a, [{**base,'record_id':'a'}])
    everos_repository.replace_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project_b, [{**base,'record_id':'b'}])
    everos_repository.replace_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project_a, [{**base,'record_id':'new'}])
    assert [row['record_id'] for row in everos_repository.search_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project_a, 'C', method='hybrid', embedding=[1.0,0.0])] == ['new']
    assert [row['record_id'] for row in everos_repository.search_vectors(pg_connection, everos_repository.EverOSScope('everos-a', index), project_b, 'C', method='hybrid', embedding=[1.0,0.0])] == ['b']


def test_worker_entry_has_no_sqlite_or_lancedb_startup():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'tools/everos/worker.py').read_text()
    for forbidden in ('SqliteLifespanProvider','LanceDBLifespanProvider','CascadeOrchestrator','memory.search','service import search'):
        assert forbidden not in source


def test_staged_vector_generation_leaves_live_index_unchanged_on_abort(pg_connection):
    from avatar.knowledge import everos_repository
    owner, index = hashlib.sha256(b'everos-a').hexdigest(), '5' * 24
    project = 'build-' + '6' * 32
    base = {'kind':'episode','group':'daily','title':'old','summary':'old','content':'old','metadata':{},'embedding':[1.0,0.0]}
    everos_repository.replace_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[{**base,'record_id':'old'}])
    everos_repository.vector_begin(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'7'*32)
    everos_repository.vector_chunk(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'7'*32,[{**base,'record_id':'staged','content':'staged'}])
    assert [row['record_id'] for row in everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'old',method='keyword')] == ['old']


def test_import_queue_preserves_retry_and_resets_processing(pg_connection):
    from avatar.knowledge import everos_repository
    owner, index = hashlib.sha256(b'everos-a').hexdigest(), '9' * 24
    project = 'build-' + 'a' * 32
    everos_repository.import_queue_rows(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[
        {'md_path':'episodes/failed.md','kind':'episode','change_type':'modified','lsn':9,'mtime':1,'status':'failed','retryable':True,'retry_count':2,'error':'synthetic'},
        {'md_path':'episodes/processing.md','kind':'episode','mtime':2,'status':'processing','retry_count':1,'error':''},
    ])
    rows=pg_connection.execute('SELECT md_path,status,retryable,retry_count,error,lease_until,lsn FROM everos_queue ORDER BY md_path').fetchall()
    assert [(row['md_path'],row['status'],row['retryable'],row['retry_count'],row['error'],row['lease_until'].timestamp(),row['lsn']) for row in rows] == [
        ('episodes/failed.md','failed',True,2,'synthetic',0.0,9),
        ('episodes/processing.md','pending',None,1,'',0.0,0),
    ]


def test_queue_keeps_done_until_file_changes_and_preserves_failed(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'b'*24
    project='build-'+'c'*32
    row={'md_path':'episodes/a.md','kind':'episode','mtime':1,'change_type':'modified'}
    everos_repository.queue_upsert(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[row]);pg_connection.raw.commit()
    claimed=everos_repository.queue_claim(pg_connection,everos_repository.EverOSScope('everos-a', index),project);pg_connection.raw.commit()
    everos_repository.queue_complete(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[{'md_path':row['md_path'],'status':'done'}]);pg_connection.raw.commit()
    assert everos_repository.queue_upsert(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[row])==0
    assert everos_repository.queue_claim(pg_connection,everos_repository.EverOSScope('everos-a', index),project)==[]
    everos_repository.import_queue_rows(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[
        {'md_path':'episodes/f.md','kind':'episode','mtime':2,'status':'failed','retryable':True,'retry_count':3,'error':'network'},
        {'md_path':'episodes/p.md','kind':'episode','mtime':3,'status':'pending'},
    ])
    pg_connection.raw.commit();rows=everos_repository.queue_claim(pg_connection,everos_repository.EverOSScope('everos-a', index),project,limit=10);pg_connection.raw.commit()
    assert [row['md_path'] for row in rows]==['episodes/p.md']
    failed=pg_connection.execute("SELECT status,retryable,retry_count,error FROM everos_queue WHERE md_path='episodes/f.md'").fetchone()
    assert tuple(failed)==('failed',True,3,'network')


def test_keyword_hybrid_profiles_and_no_embedding_leak(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'b'*24
    project='build-'+'c'*32
    base={'kind':'episode','group':'daily','title':'风格','summary':'说话简洁','content':'表达喜欢直接和简短',
          'metadata':{'owner_id':owner},'content_sha256':'x','md_path':'episodes/1.md'}
    everos_repository.upsert_file_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'episodes/1.md',[
        {**base,'record_id':owner+'_ep_1','embedding':[1.0,0.0],'subject_embedding':[1.0,0.0]},
        {**base,'record_id':owner+'_ep_2','content_sha256':'y','content':'另一种叙述','embedding':[0.0,1.0],'subject_embedding':None},
    ])
    everos_repository.upsert_file_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'user.md',[
        {'kind':'user_profile','record_id':owner,'entry_id':'','md_path':'user.md','content_sha256':'p','group':'profile','title':'画像','summary':'简洁','content':'简洁','metadata':{'owner_id':owner,'profile_data':{'summary':'简洁'}},'embedding':None,'subject_embedding':None}
    ])
    keyword=everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'表达风格',method='keyword')
    hybrid=everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'表达风格',method='hybrid',embedding=[1.0,0.0])
    assert keyword and hybrid
    assert keyword[0]['record_id']==owner+'_ep_1'
    assert all('embedding' not in row and 'subject_embedding' not in row for row in hybrid)
    profile=everos_repository.get_profile(pg_connection,everos_repository.EverOSScope('everos-a', index),project)
    assert profile['record_id']==owner and profile['metadata']['profile_data']['summary']=='简洁'


def test_copy_vectors_preserves_history_for_new_project(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'e'*24;source='build-'+'1'*32;target='build-'+'2'*32
    record={'kind':'episode','record_id':owner+'_ep_1','entry_id':'ep_1','md_path':'episodes/a.md','content_sha256':'same','group':'daily','title':'T','summary':'S','content':'C','metadata':{},'embedding':[1.0,2.0],'subject_embedding':[2.0,1.0]}
    everos_repository.upsert_file_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),source,'episodes/a.md',[record])
    assert everos_repository.copy_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),source,target)==1
    copied=everos_repository.existing_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),target)[0]
    assert copied['embedding']==[1.0,2.0] and copied['subject_embedding']==[2.0,1.0] and copied['record_id']==owner+'_ep_1'
    assert copied['group_name']=='daily'
    assert everos_repository.copy_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),source,target)==1
    rows=[{**record,'record_id':f'v-{n:03}','embedding':[1.0,0.0],'subject_embedding':None} for n in range(65)]
    rows.extend([{**record,'record_id':'z-best','embedding':[0.0,1.0],'subject_embedding':None},
                 {**record,'record_id':'wrong-dim','embedding':[1.0],'subject_embedding':None}])
    everos_repository.upsert_file_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),target,'episodes/a.md',rows)
    results=everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),target,'',method='vector',embedding=[0,1],limit=3)
    assert [row['record_id'] for row in results]==['z-best','v-000','v-001']


def test_keyword_works_without_embeddings_and_hybrid_uses_dense_history(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'2'*24;project='build-'+'3'*32
    everos_repository.upsert_file_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'episodes/a.md',[
        {'kind':'episode','record_id':owner+'_a','entry_id':'a','md_path':'episodes/a.md','content_sha256':'a','group':'daily','title':'口语','summary':'简短','content':'吃饭了吗？','metadata':{},'embedding':None,'subject_embedding':None},
        {'kind':'episode','record_id':owner+'_b','entry_id':'b','md_path':'episodes/a.md','content_sha256':'b','group':'daily','title':'正式','summary':'long','content':'Please provide a formal answer.','metadata':{},'embedding':[0.0,1.0],'subject_embedding':[0.0,1.0]},
    ])
    keyword=everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'口语',method='keyword')
    hybrid=everos_repository.search_vectors(pg_connection,everos_repository.EverOSScope('everos-a', index),project,'formal answer',method='hybrid',embedding=[0.0,1.0])
    assert keyword[0]['record_id']==owner+'_a'
    assert hybrid[0]['record_id']==owner+'_b'


def _worker_vector(text):
    import hashlib
    digest=hashlib.sha256(text.encode()).digest()
    vector=[float(digest[i])+1.0 for i in range(8)]
    scale=sum(value*value for value in vector)**0.5
    return [value/scale for value in vector]


def _storage_reply(conn,message):
    from avatar.knowledge import everos_repository
    operation=message['operation']
    scope=everos_repository.EverOSScope('everos-a',message['index_signature'])
    assert scope.owner_hash == message['owner']
    project=message['project']
    if operation=='ensure':return {'ready':True}
    elif operation=='queue_sync':everos_repository.queue_sync(conn,scope,project,message['rows'])
    elif operation=='queue_claim':return {'rows':everos_repository.queue_claim(conn,scope,project,message.get('limit',50))}
    elif operation=='queue_complete':everos_repository.queue_complete(conn,scope,project,message['rows'])
    elif operation=='existing_vectors':return {'rows':everos_repository.existing_vectors(conn,scope,project,message.get('md_path'))}
    elif operation=='has_episode_vectors':return {'ready':everos_repository.has_episode_vectors(conn,scope,project)}
    elif operation=='vector_begin':everos_repository.vector_begin(conn,scope,project,message['generation'])
    elif operation=='vector_chunk':everos_repository.vector_chunk(conn,scope,project,message['generation'],message['records'])
    elif operation=='vector_commit_file':everos_repository.vector_commit_file(conn,scope,project,message['generation'],message['md_path'])
    elif operation=='upsert_file':everos_repository.upsert_file_vectors(conn,scope,project,message['md_path'],message['records'])
    elif operation=='delete_file':everos_repository.delete_file_vectors(conn,scope,project,message['md_path'])
    elif operation=='copy_vectors':everos_repository.copy_vectors(conn,scope,message['source'],project)
    elif operation=='search':return {'rows':everos_repository.search_vectors(conn,scope,project,message['query'],message.get('method','keyword'),message.get('embedding'),message.get('limit',6),message.get('include_profile',False),message.get('query_tokens'))}
    elif operation=='profile':return {'row':everos_repository.get_profile(conn,scope,project)}
    else:raise AssertionError('unexpected storage operation '+operation)
    conn.raw.commit();return {}


def _run_worker(conn,tmp_path,payload,embedding_calls):
    import json,subprocess,sys
    from pathlib import Path
    from tools.everos import worker
    command=[sys.executable,'-I',str(Path(worker.__file__))]
    process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        process.stdin.write(json.dumps(payload)+'\n');process.stdin.flush()
        while line:=process.stdout.readline():
            message=json.loads(line)
            if message['type']=='done':return message['result']
            if message['type']=='error':
                process.stdin.close();process.wait(timeout=45)
                raise AssertionError(json.dumps(message)+'\n'+process.stderr.read()[-3000:])
            if message['type']=='embed':
                embedding_calls.extend(message['texts'])
                reply={'result':[_worker_vector(text) for text in message['texts']]}
            elif message['type']=='pg':reply={'result':_storage_reply(conn,message)}
            else:raise AssertionError('unexpected RPC '+message['type'])
            process.stdin.write(json.dumps(reply)+'\n');process.stdin.flush()
        raise AssertionError(process.stderr.read()[-3000:])
    finally:
        process.stdin.close();process.wait(timeout=45);process.stdout.close();process.stderr.close()


def test_actual_build_pg_e2e_reuses_vectors_and_restarts(pg_connection,tmp_path):
    from everos.core.persistence import MemoryRoot
    from tools.everos import worker
    owner=hashlib.sha256(b'everos-a').hexdigest();project='build-'+'8'*32;index='9'*24
    payload={'owner':owner,'project':project,'root':str(tmp_path),'source_id':'a'*64,
             'dimensions':8,'embedding_model':'synthetic','index_signature':index,
             'embedding_enabled':True,'media':[{'filename':'sample.txt','caption':'synthetic','marker':'fixture'}],
             'evidence':{'new_style_observations':['concise']}}
    files=worker.ProjectFiles(MemoryRoot(tmp_path),owner,project)
    files.save_result(payload,{'Subject':'合成主题','Summary':'合成摘要','Content':'我通常会简短直接地表达。'},'episode')
    files.save_result(payload,{'id':'profile_'+owner,'user_id':owner,'summary':'简短直接','profile_timestamp_ms':1,
                                'implicit_traits':[],'explicit_info':[]},'profile')
    first_calls=[];first=_run_worker(pg_connection,tmp_path,payload,first_calls)
    assert first['method']=='hybrid'
    assert first['memories']['episodes'] and first['memories']['profiles']
    assert all(row['id'].startswith(owner+'_') for row in first['memories']['episodes'])
    assert first['memories']['profiles'][0]['id']==owner
    assert all('embedding' not in row for row in first['memories']['episodes'])
    vector_rows=pg_connection.execute('SELECT kind,record_id,content_sha256,tokens,embedding,subject_embedding FROM everos_vectors ORDER BY record_id').fetchall()
    assert vector_rows and all(row['embedding'] is not None for row in vector_rows if row['kind']!='user_profile')
    assert all(row['tokens'] for row in vector_rows if row['kind']!='user_profile')
    files.state.joinpath('result.json').unlink()
    second_calls=[];second=_run_worker(pg_connection,tmp_path,payload,second_calls)
    assert second==first
    assert len(second_calls) <= 1  # query embedding only; all entry vectors were reused
    assert not list(tmp_path.rglob('*.db')) and not list(tmp_path.rglob('*.sqlite3'))


def test_incremental_embedding_reuse_and_missing_history_repair():
    from tools.everos import worker
    unchanged={'kind':'episode','record_id':'owner_ep','content_sha256':'same','title':'subject','content':'content',
               'embedding':'old-body','subject_embedding':'old-subject'}
    record={'kind':'episode','record_id':'owner_ep','content_sha256':'same','title':'subject','content':'content',
            'embedding':None,'subject_embedding':None}
    assert worker._reuse_embeddings([record],[unchanged],True)==([],[])
    missing={**unchanged,'embedding':None,'subject_embedding':None}
    changed,to_embed=worker._reuse_embeddings([record],[missing],True)
    assert changed==[record] and to_embed==[record]
    no_subject={**unchanged,'subject_embedding':None}
    changed,to_embed=worker._reuse_embeddings([record],[no_subject],True)
    assert changed==[record] and to_embed==[record]


def test_import_preserves_all_queue_timestamps(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'e'*24;project='build-'+'f'*32
    everos_repository.import_queue_rows(pg_connection,everos_repository.EverOSScope('everos-a', index),project,[{
        'md_path':'episodes/a.md','kind':'episode','change_type':'modified','lsn':7,'mtime':1.5,
        'status':'failed','retryable':True,'retry_count':2,'error':'synthetic',
        'first_seen_at':'2026-01-01T00:00:00+00:00','last_changed_at':'2026-01-02T00:00:00+00:00',
        'last_attempt_at':'2026-01-03T00:00:00+00:00',
    }]);pg_connection.raw.commit()
    row=pg_connection.execute('SELECT first_seen_at,last_changed_at,last_attempt_at,change_type,lsn,status,retryable,retry_count FROM everos_queue').fetchone()
    assert tuple(value.astimezone(UTC).isoformat() for value in tuple(row)[:3])==(
        '2026-01-01T00:00:00+00:00','2026-01-02T00:00:00+00:00','2026-01-03T00:00:00+00:00')
    assert tuple(row)[3:]==('modified',7,'failed',True,2)


def test_archive_rows_blobs_and_source_summary_round_trip(pg_connection):
    from avatar.knowledge import everos_repository
    owner,index=hashlib.sha256(b'everos-a').hexdigest(),'b'*24
    everos_repository.archive_rows(pg_connection,everos_repository.EverOSScope('everos-a', index),'memorize_inbox',[{
        'source_row_id':'1','row_data':{'status':'success','attempt':1},'digest':'r1'}],'schema-v1')
    payload=b'opaque-lance-index-bytes'
    everos_repository.archive_blob(pg_connection,everos_repository.EverOSScope('everos-a', index),'lance-index','idx',payload,'application/octet-stream')
    everos_repository.archive_source(pg_connection,everos_repository.EverOSScope('everos-a', index),'memorize_inbox','schema-v1',1,'source-digest')
    pg_connection.raw.commit()
    assert everos_repository.load_blob(pg_connection,everos_repository.EverOSScope('everos-a', index),'lance-index','idx')['payload']==payload
    rows=pg_connection.execute("SELECT source_row_id,row_data,digest FROM everos_archive_rows WHERE source_table='memorize_inbox' ORDER BY source_row_id").fetchall()
    assert rows[0]['row_data']=={'attempt':1,'status':'success'} and rows[0]['digest']=='r1'
    assert rows[1]['source_row_id']=='__source__' and rows[1]['row_data']['source_count']==1


def test_actual_build_without_embeddings_stays_keyword_only(pg_connection,tmp_path):
    from everos.core.persistence import MemoryRoot
    from tools.everos import worker
    owner=hashlib.sha256(b'everos-a').hexdigest();project='build-'+'6'*32;index='4'*24
    payload={'owner':owner,'project':project,'root':str(tmp_path),'source_id':'3'*64,
             'dimensions':8,'embedding_model':'keyword-only','index_signature':index,
             'embedding_enabled':False,'media':[],
             'evidence':{'new_style_observations':['direct']}}
    files=worker.ProjectFiles(MemoryRoot(tmp_path),owner,project)
    files.save_result(payload,{'Subject':'直接表达','Summary':'简短','Content':'我说话比较直接。'},'episode')
    files.save_result(payload,{'id':'profile_'+owner,'user_id':owner,'summary':'直接','profile_timestamp_ms':1,
                                'implicit_traits':[],'explicit_info':[]},'profile')
    embedding_calls=[];result=_run_worker(pg_connection,tmp_path,payload,embedding_calls)
    assert embedding_calls==[]
    assert result['method']=='keyword'
    rows=[tuple(row) for row in pg_connection.execute('SELECT kind,tokens,embedding FROM everos_vectors ORDER BY kind').fetchall()]
    assert result['memories']['episodes'] and result['memories']['profiles'], (result,rows)
    assert pg_connection.execute('SELECT count(*) FROM everos_vectors WHERE embedding IS NOT NULL').fetchone()[0]==0


def test_parent_request_hashes_raw_user_id_before_pg_scope(pg_database,tmp_path):
    import asyncio
    import hashlib
    from everos.core.persistence import MemoryRoot
    from avatar.knowledge.build_worker import SoulBuildWorker
    from avatar.knowledge.service import KnowledgeService
    from tools.everos import worker

    raw_uid='stable-user-id'
    owner=hashlib.sha256(raw_uid.encode()).hexdigest()
    project='build-'+'b'*32
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,'synthetic','unused','user',CURRENT_TIMESTAMP)",(raw_uid,))
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at)
          VALUES('parent-request',?,'','[]','{}','','running','',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",(raw_uid,))
    (tmp_path/'users'/raw_uid/'everos').mkdir(parents=True)
    payload={'root':str((tmp_path/'users'/raw_uid/'everos').resolve()),'owner':owner,'project':project,'source_id':'c'*64,
             'dimensions':8,'embedding_model':'keyword-only','index_signature':'d'*24,
             'embedding_enabled':False,'media':[],'evidence':{'prompt':'本人表达风格、语气、措辞、句式、习惯和最新修正'}}
    files=worker.ProjectFiles(MemoryRoot(payload['root']),owner,project)
    files.save_result(payload,{'Subject':'本人表达风格','Summary':'语气措辞句式习惯的最新修正','Content':'本人表达风格、语气、措辞、句式、习惯和最新修正。'},'episode')
    workspace = KnowledgeService(pg_database, None)
    runner = SoulBuildWorker(workspace)
    bridge = workspace.memory
    row={'id':'parent-request','user_id':raw_uid}
    result=asyncio.run(bridge.request(payload,row=row,fingerprint='synthetic-fingerprint',worker=runner))
    assert result['memories']['episodes']
    with pg_database.connect() as db:
        assert db.execute('SELECT count(*) FROM everos_queue WHERE owner_hash=?',(owner,)).fetchone()[0]>0
        assert db.execute('SELECT count(*) FROM everos_queue WHERE owner_hash=?',(raw_uid,)).fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM everos_vectors WHERE owner_hash=?',(owner,)).fetchone()[0]>0
        assert db.execute("SELECT memory_fingerprint FROM soul_builds WHERE id='parent-request'").fetchone()[0]=='synthetic-fingerprint'


def test_cancel_during_claim_drains_transaction_and_recovers_job(monkeypatch):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock
    from avatar.knowledge.build_worker import SoulBuildWorker

    runner=SoulBuildWorker(SimpleNamespace(database=None,chat=None,memory=None,learning=None,file=None,decode=None))
    row={'id':'job','user_id':'owner'}
    failure=Mock()
    monkeypatch.setattr(runner,'_fail',failure)
    async def cancel():
        loop=asyncio.get_running_loop()
        started=asyncio.Event()
        release=threading.Event()
        def claim(identifier,owner):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(3)
            return row,None,None
        monkeypatch.setattr(runner,'_claim',claim)
        job=asyncio.create_task(runner.once('job',user_id='owner'))
        try:
            await asyncio.wait_for(started.wait(),2)
            job.cancel()
            await asyncio.sleep(0)
            assert not job.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):await job
        failure.assert_called_once_with(row,'构建中断','构建中断；未自动重试收费请求')
    asyncio.run(cancel())


def test_legacy_soul_visual_refresh_reads_owned_word_derivative(tmp_path):
    from types import SimpleNamespace
    from PIL import Image
    from avatar.core.execution import run_blocking
    from avatar.knowledge.model_refresh import visual_assets

    path=tmp_path/'original.blob'
    path.write_bytes(b'word original')
    Image.new('RGB',(20,20),'white').save(path.with_suffix('.word-vector.pdf'))
    async def execute(user,stage,call,*args):
        return await run_blocking(call,*args)
    asset={'filename':'document.docx','sha256':'word-sha','mime':'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
    def owned_file(user,identifier):
        assert (user,identifier)==('owner','original')
        return path,asset
    service=SimpleNamespace(asset=lambda *args:asset,file=owned_file,
                            chat=SimpleNamespace(rag=SimpleNamespace(work=SimpleNamespace(perform=execute),
                                cache=SimpleNamespace(get=lambda *args:None,put=lambda *args:None))))
    async def check():
        return [item async for item in visual_assets(service,{'user_id':'owner','asset_ids':['original'],'notes':[]},{})]
    assert asyncio.run(check())==['original']


@pytest.mark.parametrize('operation', ('learn', 'build', 'sync', 'visual_refresh', 'unexpected_error'))
def test_soul_worker_uses_real_workspace_and_everos(context, monkeypatch, caplog, operation):
    from fastapi import HTTPException

    from avatar.core.db import dump, now
    from avatar.knowledge import model_refresh
    from avatar.knowledge.soul_document import FIELDS
    from avatar.models.client import ModelResult

    app, client, _ = context
    database, knowledge, runner = app.state.database, app.state.knowledge, app.state.soul_builds
    actor = client.get('/api/auth/me').json()['user']
    uid = actor['id']
    assert client.put('/api/me/model-settings', json={'model_config_input': {**MODEL,'vision_enabled': operation=='visual_refresh'}}).status_code == 200
    document = dict.fromkeys(FIELDS, '') | {'voice': '平实'}
    traits = {'length': 'short', 'tones': ['direct']}
    calls = set()
    fail_episode = operation == 'learn'

    async def generate(config, key, system, history, message):
        nonlocal fail_episode
        if operation == 'unexpected_error':
            raise RuntimeError('synthetic-private-details')
        if config.get('_image_inputs'):
            calls.add('visual_analysis')
            return ModelResult('图中以蓝色手写标题呈现。',None)
        if config.get('_tools'):
            calls.add('profile')
            return ModelResult('', None, tool_calls=({
                'name': 'write_style_profile',
                'arguments': {'explicit_info': [], 'implicit_traits': [{'traits': traits}]},
            },))
        if '聊天风格特征提取器' in system:
            assert 'observations' not in calls
            calls.add('observations')
            return ModelResult(dump({'observations': [traits]}), None)
        if 'EverOS 记忆整理器' in system:
            if fail_episode:
                fail_episode = False
                raise HTTPException(502, 'fixture episode failure')
            calls.add('episode')
            return ModelResult(dump({'title': '表达习惯', 'summary': '先说结论', 'content': '表达直接且简短。'}), None)
        assert '构建分身 soul' in system
        calls.add('draft')
        return ModelResult(dump(document), None)

    async def vectors(model, config, key, inputs, *, retry_uncertain):
        assert not retry_uncertain
        calls.add('embed')
        return [[1.0] + [0.0] * (config['dimensions'] - 1) for _ in inputs], {'total_tokens': len(inputs)}

    monkeypatch.setattr(app.state.chat.model_client, 'generate', generate)
    monkeypatch.setattr('avatar.knowledge.everos_memory.embed', vectors)

    stamp = now()
    with database.connect(write=True) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                   VALUES(?,'soul-test-aic','{}','{}',?,?,?)""", (uid, stamp, stamp, stamp))
        if operation in ('sync', 'visual_refresh'):
            db.execute("""INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,created_at,relative_path)
                       VALUES('image',?,'sample.png','image/png',1,'synthetic-image','image',?,'sample.png')""", (uid, stamp))
        if operation=='sync':
            db.execute('''INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,created_at,relative_path) VALUES('old',?,'old.zip','application/zip',1,'old','document',?,'old.zip')''',(uid,stamp))
        if operation=='visual_refresh':
            from PIL import Image
            Image.new('RGB',(20,20),'blue').save(knowledge.directory.path(uid,'image.blob',create=True),format='PNG')
        identifier = 'initial'
        queued = operation in ('build', 'unexpected_error')
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at,document)
                      VALUES('initial',?,'采用简短表达',?,'{}',?,?,'',?,?,?)""",
                   (uid, dump(['image'] if operation == 'visual_refresh' else []), stamp,
                    'queued' if queued else 'approved', stamp, stamp, dump(document)))
        if not queued:
            db.execute("INSERT INTO active_souls VALUES(?,'initial')", (uid,))
        if operation == 'learn':
            db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
                       VALUES('owned',?,'assistant','soul-test-aic',?,'web','样本',?,?)""", (uid, uid, stamp, stamp))
            learned_through = insert_message(db, uid, channel='assistant', role='user',
                                             content='好的，先讲结论。', created_at=stamp, conversation_id='owned')
        elif operation == 'sync':
            db.execute("INSERT INTO knowledge_asset_updates(user_id,revision,updated_at) VALUES(?,'r1','2000-01-01T00:00:00+00:00')",
                       (uid,))
        elif operation == 'visual_refresh':
            identifier = model_refresh.schedule(db, uid, visual=True)
            assert identifier

    # Only the loop running the worker is checked; TestClient owns a separate thread.
    import threading
    worker_thread=threading.get_ident()
    def off_loop(transaction):
        def checked(*args,**kwargs):
            if threading.get_ident()==worker_thread:
                try:asyncio.get_running_loop()
                except RuntimeError:pass
                else:raise AssertionError('Soul worker opened a DB connection on its event loop')
            return transaction(*args,**kwargs)
        return checked
    for method in ('read','write'):
        monkeypatch.setattr(database,method,off_loop(getattr(database,method)))

    if operation == 'sync':
        assert [r['user_id'] for r in runner._pending([],10)]==[uid]
        assert not asyncio.run(runner.once('unrelated'))
        with database.connect() as db:
            assert db.execute('SELECT count(*) FROM knowledge_asset_updates WHERE user_id=?', (uid,)).fetchone()[0] == 0
            revision = db.execute("SELECT parent_build,status,asset_ids FROM soul_builds WHERE user_id=? AND origin='refine'",
                                  (uid,)).fetchone()
            assert tuple(revision) == ('initial', 'queued', '["image"]')
        return

    if operation == 'learn':
        with account_database_access(uid):
            failed = knowledge.learning.queue(actor, 'owned')['id']
        assert asyncio.run(runner.once(failed))
        with database.connect() as db:
            assert tuple(db.execute('SELECT status,error FROM soul_builds WHERE id=?', (failed,)).fetchone()) == (
                'failed', 'fixture episode failure')
            assert db.execute("SELECT last_message_id FROM style_learning_settings WHERE conversation_id='owned'").fetchone()[0] == 0
            assert db.execute('SELECT build_id FROM active_souls WHERE user_id=?', (uid,)).fetchone()[0] == 'initial'
        with account_database_access(uid):
            identifier = knowledge.learning.retry(actor)['id']

    assert asyncio.run(runner.once(identifier))
    with database.connect() as db:
        result = db.execute('SELECT status,phase,progress,memory_fingerprint,error FROM soul_builds WHERE id=?',
                            (identifier,)).fetchone()
        if operation == 'unexpected_error':
            assert result['status'] == 'failed'
            assert 'synthetic-private-details' not in result['error'] + caplog.text
            assert identifier in caplog.text and 'RuntimeError' in caplog.text and 'Traceback' in caplog.text
            return
        assert result['status'] == ('pending' if operation == 'build' else 'approved'), result['error']
        assert result['phase'] == 'draft' and result['progress'] == 100 and result['memory_fingerprint']
        if operation in ('learn', 'visual_refresh'):
            assert db.execute('SELECT build_id FROM active_souls WHERE user_id=?', (uid,)).fetchone()[0] == identifier
        if operation == 'learn':
            assert db.execute("SELECT last_message_id FROM style_learning_settings WHERE conversation_id='owned'").fetchone()[0] == learned_through
            assert calls == {'observations', 'episode', 'profile', 'embed'}
        elif operation == 'build':
            assert calls == {'episode', 'embed', 'draft'}
        elif operation=='visual_refresh':
            result=db.execute('SELECT document,observations,notes FROM soul_builds WHERE id=?',(identifier,)).fetchone()
            assert json.loads(result['document'])==document
            assert json.loads(result['observations'])==['图中以蓝色手写标题呈现。']
            assert json.loads(result['notes'])[0]['visual'] and 'visual_analysis' in calls
            assert 'draft' not in calls


def test_soul_pdf_summary_is_bounded_and_cached(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from avatar.knowledge import media
    from avatar.knowledge.build_worker import SoulBuildWorker

    path=tmp_path/'source.blob'
    path.write_bytes(b'%PDF')
    inputs=[]
    def command(args, **kwargs):
        assert args[-1]=='--native-only'
        inputs.append('parse')
        return json.dumps({'text':'[第 1 页]\n'+'facts '*90000,'status':'truncated',
                           'page_count':40,'pages_read':35,'empty_pages':[]}).encode()
    monkeypatch.setattr(media,'command',command)
    @asynccontextmanager
    async def slot(*args):
        yield
    async def execute(uid,kind,action,*args):
        return action(*args)
    values={}
    cache=SimpleNamespace(get=lambda *keys:values.get(keys),put=lambda *args:values.update({args[:-1]:args[-1]}))
    chat=SimpleNamespace(rag=SimpleNamespace(work=SimpleNamespace(slot=slot,perform=execute),cache=cache))
    asset={'filename':'source.pdf','kind':'document','mime':'application/pdf','caption':'','sha256':'pdf-sha'}
    worker=SoulBuildWorker.__new__(SoulBuildWorker)
    worker.chat=chat;worker.file=lambda *args:(path,asset);worker.progress=lambda *args,**kwargs:None
    async def generate(row,config,key,system,message,**kwargs):
        assert '摘要' in system
        inputs.append('model')
        return '摘要结果'
    worker.generate=generate
    args=({'id':'revision','user_id':'owner','asset_captions':{}},'asset',{},'key',{})
    assert media.supports_asset(asset['filename'])
    note,observations=asyncio.run(worker.analyse_asset(*args))
    assert observations==['摘要结果'] and note['visual'] is False
    assert '35' in note['coverage'] and '40' in note['coverage'] and '截' in note['coverage']
    assert 1 < inputs.count('model') <= 7
    before=list(inputs)
    assert asyncio.run(worker.analyse_asset(*args))==(note,observations) and inputs==before


def test_soul_asset_sync_backs_off_and_clears_on_disable(context, monkeypatch):
    from fastapi import HTTPException
    from avatar.core.db import dump,now
    from avatar.knowledge.library import changed,folders,sync_assets
    from avatar.knowledge.soul_document import FIELDS

    app,client,_=context
    service=app.state.knowledge
    actor=client.get('/api/auth/me').json()['user']
    uid=actor['id'];stamp=now()
    with service.database.connect(write=True) as db:
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,
            created_at,updated_at,document) VALUES('active',?,'','[]','{}',?,'approved','',?,?,?)""",
            (uid,stamp,stamp,stamp,dump(dict.fromkeys(FIELDS,'风格'))))
        db.execute("INSERT INTO active_souls VALUES(?,'active')",(uid,))
        db.execute("""INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,created_at,relative_path)
            VALUES('file',?,'new.txt','text/plain',1,'sha','document',?,'new.txt')""",(uid,stamp))
        changed(db,uid)
    def due():
        with service.database.connect(write=True) as db:
            db.execute("UPDATE knowledge_asset_updates SET updated_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",(uid,))
    calls=[]
    def unavailable(*args, **kwargs):
        calls.append(1)
        raise HTTPException(503,'临时不可用')
    monkeypatch.setattr(service,'refine',unavailable)
    with account_database_access(uid):
        due();sync_assets(service);sync_assets(service)
        assert len(calls)==1 and not folders(service,uid)['pending']
        for _ in range(3):
            due();sync_assets(service)
        assert len(calls)==3 and folders(service,uid)['error']=='临时不可用'
        with service.database.connect(write=True) as db:
            changed(db,uid)
        assert folders(service,uid)['pending']
        service.disable(actor)
        assert not folders(service,uid)['pending'] and not folders(service,uid)['error']


def test_soul_pdf_scan_fallback_and_images_require_vision(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from avatar.knowledge import media,pdf_samples
    recognized=[]
    def recognize(path,index):
        recognized.append(index)
        return '扫描件识别到的文字'
    monkeypatch.setattr(pdf_samples,'pdf_page_text',recognize)
    scan=pdf_samples.samples(tmp_path/'source.blob',[1,5,10,12],True)
    assert recognized==[0,4,9] and all('扫描件识别到的文字' in part['text'] and not part.get('images') for part in scan)
    native={'text':'','status':'partial','empty_pages':list(range(1,11)),'page_count':10,'pages_read':10}
    def command(args, **kwargs):
        if '--native-only' in args:
            return json.dumps(native).encode()
        assert json.loads(args[-2])==[1,5,10]
        if args[-1]=='text':
            return b'[]'
        return json.dumps([{'page':5,'text':'中间页','images':[{'data':'sample'}]}]).encode()
    monkeypatch.setattr(media,'command',command)
    path=tmp_path/'document.blob'
    with pytest.raises(HTTPException,match='PDF') as error:
        media.extract(path,'scan.pdf','document',{})
    assert error.value.status_code==422
    parts,coverage=media.extract(path,'scan.pdf','document',{'vision_enabled':True})
    assert parts[0]['images'] and 'OCR' in coverage and '10' in coverage
    native['status']='encrypted'
    with pytest.raises(HTTPException,match='加密'):
        media.extract(path,'scan.pdf','document',{})
    with pytest.raises(HTTPException,match='视觉'):
        media.extract(path,'image.png','image',{'vision_enabled':False})


def test_profile_has_no_vectors_and_unchanged_profile_is_not_rewritten():
    from tools.everos import worker
    profile = {"kind": "user_profile", "record_id": "owner", "content_sha256": "same",
               "title": "profile", "embedding": None, "subject_embedding": None}
    assert worker._reuse_embeddings([dict(profile)], [profile], True) == ([], [])


def test_visual_refresh_skips_deleted_assets():
    from avatar.knowledge import model_refresh
    from fastapi import HTTPException
    from types import SimpleNamespace

    def asset(user_id, identifier):
        if identifier == "deleted":
            raise HTTPException(404)
        return {"mime": "image/png"}

    async def collect():
        row = {"user_id": "owner", "asset_ids": ["deleted", "live"], "notes": []}
        return [item async for item in model_refresh.visual_assets(SimpleNamespace(asset=asset), row, {})]

    assert asyncio.run(collect()) == ["live"]


def test_soul_package_rejects_paths_links_and_false_manifest(tmp_path, monkeypatch):
    import hashlib
    import stat
    from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

    from fastapi import HTTPException
    from avatar.core.db import now
    from avatar.knowledge import portability
    from avatar.knowledge.soul_document import FIELDS

    doc = dict.fromkeys(FIELDS,'') | {'voice':'简短'}
    soul = {'document':doc,'prompt':'','interview_rounds':0,'notes':[],'observations':[],
            'interview':[],'source_meta':{}}
    base = {'soul.json':json.dumps(soul).encode(),'memory/episodes.json':b'[]'}

    def package(changes=None, *, link='', asset_index=None, wrong_hash=False):
        entries = {**base,**(changes or {})}
        if asset_index:
            entries['assets/index.json'] = json.dumps([asset_index]).encode()
        manifest = {'format':'avatar-soul-package','schema_version':1,'exported_at':now(),
                    'app_version':'1.5.2','include_assets':bool(asset_index),'asset_count':int(bool(asset_index)),
                    'total_asset_bytes':asset_index['size'] if asset_index else 0,'missing_assets':[],
                    'memory_episode_count':0,'has_profile':'memory/profile.json' in entries,
                    'files':[{'path':name,'size':len(body),'sha256':'0'*64 if wrong_hash else hashlib.sha256(body).hexdigest()}
                             for name,body in entries.items()]}
        path = tmp_path/'package.zip'
        with ZipFile(path,'w',compression=ZIP_DEFLATED) as bundle:
            for name,body in entries.items():
                if link == name:
                    item=ZipInfo(name)
                    item.create_system=3
                    item.external_attr=(stat.S_IFLNK | 0o600) << 16
                    bundle.writestr(item,body)
                else:
                    bundle.writestr(name,body)
            bundle.writestr('manifest.json',json.dumps(manifest))
        return path

    with package().open('rb') as upload:
        assert portability.read_package(upload,tmp_path)[0].document==doc
    invalid = [
        package({'../soul.json':b'{}'}).read_bytes(),
        package(link='soul.json').read_bytes(),
        package(wrong_hash=True).read_bytes(),
        package({'soul.json':json.dumps({**soul,'document':{'voice':'简短'}}).encode()}).read_bytes(),
        package({'memory/profile.json':b'{"summary":"","profile_timestamp_ms":1,"implicit_traits":[{"traits":{"free_field":"text"}}]}'}).read_bytes(),
    ]
    for blob in invalid:
        import io

        with pytest.raises(HTTPException) as failure:
            portability.read_package(io.BytesIO(blob),tmp_path)
        assert failure.value.status_code==422

    monkeypatch.setitem(portability.JSON_LIMITS,'memory/episodes.json',128)
    with package({'memory/episodes.json':b' '*1024+b'[]'}).open('rb') as upload, pytest.raises(HTTPException) as failure:
        portability.read_package(upload,tmp_path)
    assert failure.value.status_code==413

    raw=b'not a PDF'
    export_id='a'*32
    index={'export_id':export_id,'filename':'original.pdf','relative_path':'original.pdf','mime':'application/pdf',
           'size':len(raw),'sha256':hashlib.sha256(raw).hexdigest(),'caption':'','folder_captions':[]}
    with package({'assets/blobs/'+export_id+'.bin':raw},asset_index=index).open('rb') as upload, pytest.raises(HTTPException) as failure:
        portability.read_package(upload,tmp_path)
    assert failure.value.status_code in (415,422)


def test_soul_cross_account_import_rebuilds_then_requires_review(context, monkeypatch):
    import io
    from zipfile import ZipFile

    from everos.core.persistence.memory_root import MemoryRoot
    from everos.infra.persistence.markdown import EpisodeWriter, ProfileWriter, UserProfileFrontmatter
    from fastapi.testclient import TestClient
    from avatar.core.db import dump, now
    from avatar.knowledge.soul_document import FIELDS

    app, source, admin = context
    source_id = current_user_id(source)
    state = app.state
    stamp = now()
    source_asset = source.post('/api/me/knowledge/assets', files={'file':('shared.txt',b'portable example','text/plain')}).raise_for_status().json()
    extra = source.post('/api/me/knowledge/assets',files={'file':('new.txt',b'new source material','text/plain')},
                        data={'relative_path':'资料/new.txt','caption':'素材说明'}).raise_for_status().json()
    word = word_document('跨服 Word 预览')
    document_asset = source.post('/api/me/knowledge/assets',
        files={'file':('sample.docx',word,'application/vnd.openxmlformats-officedocument.wordprocessingml.document')},
        data={'relative_path':'源目录/sample.docx'}).raise_for_status().json()
    doc = dict.fromkeys(FIELDS,'') | {'voice':'先给结论'}
    with TestClient(app) as target:
        credentials = {'username':'target','password':'anotherpassword123','student_id':'20260002',
                       'email':'target@example.com','phone':'13800000002'}
        target.post('/api/auth/register',json=credentials).raise_for_status()
        login(target,credentials['username'],credentials['password'])
        target_id = current_user_id(target)
        target.put('/api/me/embedding-settings',json={'provider':'siliconflow','model':'BAAI/bge-m3',
            'dimensions':128,'api_key':'other-embedding-key'}).raise_for_status()
        target_asset = target.post('/api/me/knowledge/assets',files={'file':('existing.txt',b'portable example','text/plain')},
            data={'relative_path':'资料/existing.txt'}).raise_for_status().json()
        conflict = target.post('/api/me/knowledge/assets',files={'file':('new.txt',b'target keeps this','text/plain')},
            data={'relative_path':'资料/new.txt'}).raise_for_status().json()
        with state.database.connect(write=True) as db:
            db.execute("UPDATE knowledge_folders SET caption='目标目录说明' WHERE user_id=? AND path='资料'",(target_id,))
            db.execute("UPDATE knowledge_folders SET caption='源目录说明' WHERE user_id=? AND path='源目录'",(source_id,))
            for owner in (source_id,target_id):
                db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                    VALUES(?,?,'{}',?,?,?,?)""",(owner,owner,dump({'avatar_name':'目标分身' if owner==target_id else '源分身'}),stamp,stamp,stamp))
            db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,
                status,stage,created_at,updated_at,document,notes)
                VALUES('source-build',?,'api_key=test-credential',?,?,?,'approved','',?,?,?,?)""",
                (source_id,dump([source_asset['id'],extra['id'],document_asset['id'],'missing']),dump({'avatar_name':'源分身'}),stamp,stamp,stamp,dump(doc),
                 dump([{'id':'missing','filename':'removed.txt','coverage':'原件已删除'}])))
            db.execute("INSERT INTO active_souls VALUES(?,'source-build')",(source_id,))
        owner, root = state.knowledge.memory.scope(source_id)
        project = state.knowledge.memory.project({'id':'source-build','origin':'build'})
        memory = MemoryRoot(root)
        asyncio.run(EpisodeWriter(memory).append_entry(owner,inline={'timestamp':'2026-01-01T12:00:00+00:00','session_id':'source-session'},
            sections={'Subject':'沟通习惯','Summary':'先给结论','Content':'具体、简短'},
            app_id='avatar-soul',project_id=project))
        profile = UserProfileFrontmatter(id='profile_'+owner,user_id=owner,summary='表达直接',profile_timestamp_ms=1,
            implicit_traits=[{'traits':{'tones':['direct']},'description':'表达直接'}])
        asyncio.run(ProfileWriter(memory).write(owner,frontmatter=profile,body=profile.summary,app_id='avatar-soul',project_id=project))

        trees = '/api/me/knowledge'
        tree = source.get(trees + '/memory-tree').raise_for_status().json()
        assert tree['build_id'] == tree['active_build_id'] == 'source-build'
        assert [node['title'] for node in tree['nodes']] == ['沟通习惯']
        revision_tree = trees + '/builds/source-build/memory-tree'
        assert source.get(revision_tree).raise_for_status().json() == tree
        assert target.get(revision_tree).status_code == 404

        exported = source.get('/api/me/knowledge/export').raise_for_status()
        assert exported.headers['cache-control']=='no-store'
        with ZipFile(io.BytesIO(exported.content)) as bundle:
            manifest = json.loads(bundle.read('manifest.json'))
            persisted = b''.join(bundle.read(name) for name in bundle.namelist() if name.endswith('.json'))
            assert manifest['missing_assets']==['removed.txt'] and manifest['asset_count']==3
            assert not any(value.encode() in persisted for value in (source_id,owner,'source-session','test-credential'))
            assert 'memory/profile.json' in bundle.namelist()
        assert target.get('/api/me/knowledge/export?build_id=source-build').status_code==404

        from avatar.knowledge import portability

        with monkeypatch.context() as limits:
            limits.setattr(portability,'MAX_ASSET',max(target_asset['size'],extra['size']))
            assert target.post('/api/me/knowledge/import',files={'file':('soul.zip',exported.content)}).status_code==413
        assert len(target.get('/api/me/knowledge').json()['assets'])==2
        response = target.post('/api/me/knowledge/import',files={'file':('soul.zip',exported.content,'application/zip')})
        result = response.raise_for_status().json()
        assert result=={'id':result['id'],'status':'queued','imported_assets':2,'reused_assets':1,'memory_nodes':1}
        build_id = result['id']
        overview = target.get('/api/me/knowledge').raise_for_status().json()
        assert overview['active_build_id'] is None
        by_hash = {asset['sha256']:asset for asset in overview['assets']}
        renamed = by_hash[extra['sha256']]
        assert renamed['relative_path']=='资料/new (导入-1).txt'
        assert renamed['filename']=='new (导入-1).txt'
        assert target.get('/api/me/knowledge/assets/'+conflict['id']).raise_for_status().content==b'target keeps this'
        word_id = by_hash[document_asset['sha256']]['id']
        preview = target.get('/api/me/knowledge/assets/'+word_id,params={'preview_pdf':True}).raise_for_status()
        assert preview.content.startswith(b'%PDF-')
        assert target.get('/api/me/knowledge/assets/'+word_id).raise_for_status().content==word
        assert target.get('/api/me/knowledge/export', params={'build_id':build_id}).status_code==409
        assert target.post('/api/me/knowledge/import',files={'file':('soul.zip',exported.content)}).status_code==409

        from fastapi import HTTPException

        fail_once = True
        async def vectors(client, config, key, texts, *, retry_uncertain):
            nonlocal fail_once
            assert config['dimensions']==128 and key=='other-embedding-key'
            if fail_once:
                fail_once = False
                raise HTTPException(502,'模拟嵌入暂时失败')
            return [[1.0]+[0.0]*127 for _ in texts],{'total_tokens':len(texts)}
        async def no_llm(*args,**kwargs):
            pytest.fail('Import and embedding-only reindex must not use the chat model')
        monkeypatch.setattr('avatar.knowledge.everos_memory.embed',vectors)
        monkeypatch.setattr(state.chat.model_client,'generate',no_llm)
        assert asyncio.run(state.soul_builds.once(build_id,user_id=target_id))
        failed = target.get('/api/me/knowledge/builds/'+build_id).raise_for_status().json()
        assert failed['status']=='failed' and '模拟嵌入暂时失败' in failed['error']
        assert target.post('/api/me/knowledge/builds/'+build_id+'/retry').raise_for_status().json()['id']==build_id
        assert target.get('/api/me/knowledge/builds/'+build_id).raise_for_status().json()['stage']=='等待重试导入与重建索引'
        assert asyncio.run(state.soul_builds.once(build_id,user_id=target_id))
        revision = target.get('/api/me/knowledge/builds/'+build_id).raise_for_status().json()
        assert revision['status']=='pending',revision['error']
        assert revision['document']==doc and len(revision['asset_ids'])==3 and target_asset['id'] in revision['asset_ids']
        detail_url = '/api/admin/review-queue/soul/' + build_id
        details = admin.get(detail_url, params={'user_id': target_id}).raise_for_status().json()
        assert details['origin']=='import' and any(item['caption']=='素材说明' for item in details['assets'])
        assert admin.get(detail_url, params={'user_id': source_id}).status_code == 404
        review_asset = f'{detail_url}/assets/{word_id}'
        assert admin.get(review_asset).raise_for_status().content == word
        asset_url = next(item['download_url'] for item in details['assets'] if item['id'] == word_id)
        assert asset_url == f'{review_asset}?user_id={target_id}'
        assert admin.get(asset_url).raise_for_status().content == word
        assert admin.get(review_asset, params={'user_id': source_id}).status_code == 404
        assert target.get(asset_url).status_code == 403
        missing_asset = f'/api/admin/review-queue/soul/{build_id}/assets/{source_asset["id"]}'
        assert admin.get(missing_asset).status_code == 404
        target_owner,_ = state.knowledge.memory.scope(target_id)
        with state.database.connect() as db:
            assert not db.execute('SELECT 1 FROM active_souls WHERE user_id=?',(target_id,)).fetchone()
            assert db.execute("SELECT cardinality(embedding) FROM everos_vectors WHERE owner_hash=? AND kind='episode'",(target_owner,)).fetchone()[0]==128
        queued = admin.get('/api/admin/review-queue?category=soul').raise_for_status().json()['items']
        assert any(item['id']==build_id for item in queued)
        update = {'items':[{'kind':'soul','id':build_id,'user_id':source_id}],'approve':True}
        assert admin.post('/api/admin/review-queue/batch', json=update).status_code == 409
        update['items'][0]['user_id'] = target_id
        admin.post('/api/admin/review-queue/batch',json=update).raise_for_status()
        assert target.get('/api/me/knowledge').json()['active_build_id']==build_id
        with state.database.connect() as db:
            captions = json.loads(db.execute('SELECT asset_captions FROM soul_builds WHERE id=?',(build_id,)).fetchone()[0])
        assert '目标目录说明' in captions[target_asset['id']] and '目标目录说明' in captions[renamed['id']]
        assert '源目录说明' in captions[word_id]
        approved = target.get('/api/me/knowledge/builds/'+build_id).raise_for_status().json()
        refined = target.post('/api/me/knowledge/builds/'+build_id+'/refine',json={
            'revision':approved['updated_at'],'document':{**doc,'voice':'先说明结论'},'asset_ids':revision['asset_ids']
        }).raise_for_status().json()
        assert refined['status']=='ready'
        submit_path = f"/api/me/knowledge/builds/{refined['id']}/submit"
        assert source.post(submit_path).status_code == 404
        assert target.post(submit_path).raise_for_status().json() == {'id': refined['id'], 'status': 'pending'}
        target.post('/api/me/knowledge/builds/'+refined['id']+'/cancel').raise_for_status()
        rebuild = target.post('/api/me/knowledge/rebuild').raise_for_status().json()['id']
        assert asyncio.run(state.soul_builds.once(rebuild,user_id=target_id))
        assert target.get('/api/me/knowledge').json()['active_build_id']==rebuild
        reviewed = admin.get('/api/admin/review-queue?category=soul&status=approved').raise_for_status().json()['items']
        assert rebuild not in {row['id'] for row in reviewed}
        _,target_root = state.knowledge.memory.scope(target_id)
        inherited_project = state.knowledge.memory.project({'id':build_id,'origin':'import'})
        target.delete('/api/me/knowledge/builds/'+build_id).raise_for_status()
        assert (target_root/'avatar-soul'/inherited_project).is_dir()

        no_assets = source.get('/api/me/knowledge/export?include_assets=false').raise_for_status()
        with ZipFile(io.BytesIO(no_assets.content)) as bundle:
            assert not any(name.startswith('assets/') for name in bundle.namelist())
        second = target.post('/api/me/knowledge/import',files={'file':('soul.zip',no_assets.content)}).raise_for_status().json()['id']
        assert asyncio.run(state.soul_builds.once(second,user_id=target_id))
        admin.post('/api/admin/review-queue/batch',
            json={'items':[{'kind':'soul','id':second}],'approve':False,'reason':'测试退回'}).raise_for_status()
        assert target.get('/api/me/knowledge').json()['active_build_id']==rebuild
        second_project = state.knowledge.memory.project({'id':second,'origin':'import'})
        target.delete('/api/me/knowledge/builds/'+second).raise_for_status()
        assert not (root.parent.parent/target_id/'everos'/'avatar-soul'/second_project).exists()
        with state.database.connect() as db:
            assert not db.execute('SELECT 1 FROM everos_vectors WHERE owner_hash=? AND project_id=?',
                                  (target_owner,second_project)).fetchone()


def test_explicit_asset_selection_and_long_owned_style_samples(context):
    from avatar.core.db import dump, now
    from avatar.knowledge.soul_document import FIELDS

    app, user, admin = context
    actor = user.get('/api/auth/me').json()['user']
    uid = actor['id']
    stamp = now()
    user.put('/api/me/model-settings',json={'model_config_input':MODEL}).raise_for_status()
    asset = user.post('/api/me/knowledge/assets',files={'file':('chosen.txt',b'example','text/plain')}).raise_for_status().json()
    doc = dict.fromkeys(FIELDS,'') | {'voice':'简短'}
    with app.state.database.connect(write=True,account_scope=uid) as db:
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES(?,'test-avatar','{}','{}',?,?,?)""",(uid,stamp,stamp,stamp))
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,
            created_at,updated_at,document,notes,observations,chat_samples)
            VALUES('original',?,'用简短表达',?,'{}',?,'approved','',?,?,?,?,'["旧素材观察"]',?)""",
            (uid,dump([asset['id']]),stamp,stamp,stamp,dump(doc),dump([{'id':asset['id']}]),dump([{'text':'长'*40000}])))
        db.execute("INSERT INTO active_souls VALUES(?,'original')",(uid,))
        for cid,parent,platform in [('root',None,'web'),('root2',None,'web'),('external','root','town')]:
            db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,
                created_at,updated_at,parent_id) VALUES(?,?,'assistant','test-avatar',?,?,?, ?,?,?)""",
                (cid,uid,uid,platform,cid,stamp,stamp,parent))
        for cid,content in [('external','不可采样'),('root','长'*42000),('root2','后续本人消息')]:
            insert_message(db, uid, channel='assistant', role='user', content=content,
                           created_at=stamp, conversation_id=cid)
    created = user.post('/api/me/knowledge/builds',
        json={'asset_ids':[],'prompt':'用简短表达','interview_rounds':0,
              'conversation_ids':['root2']}).raise_for_status().json()['id']
    with app.state.database.connect() as db:
        samples = json.loads(db.execute('SELECT chat_samples FROM soul_builds WHERE id=?',(created,)).fetchone()[0])
        assert [(item['conversation_id'], item['text']) for item in samples] == [('root2', '后续本人消息')]
    overview = user.get('/api/me/knowledge').raise_for_status()
    assert len(overview.content) < 10000
    assert next(row for row in overview.json()['builds'] if row['id']==created)['asset_ids']==[]
    user.post('/api/me/knowledge/builds/'+created+'/cancel').raise_for_status()
    refined = user.post('/api/me/knowledge/builds/original/refine',
        json={'asset_ids':[],'document':doc,'revision':stamp}).raise_for_status().json()
    assert refined['status']=='queued'
    with app.state.database.connect() as db:
        assert tuple(db.execute('SELECT asset_ids,notes,observations FROM soul_builds WHERE id=?',(refined['id'],)).fetchone())==('[]','[]','[]')
    user.post('/api/me/knowledge/builds/'+refined['id']+'/cancel').raise_for_status()
    with account_database_access(uid):
        queued = app.state.knowledge.learning.queue(actor,conversation_ids=['root','root2'])
    with app.state.database.connect() as db:
        samples = json.loads(db.execute('SELECT samples FROM style_learning_runs WHERE build_id=?',(queued['id'],)).fetchone()[0])
        assert len(samples)==1 and samples[0]['conversation_id']=='root' and len(samples[0]['text'])==40000
        assert db.execute('SELECT count(*) FROM style_learning_settings WHERE user_id=?',(uid,)).fetchone()[0]==2

    with app.state.database.connect(write=True, account_scope=uid) as db:
        db.execute("UPDATE soul_builds SET status='failed' WHERE id=? AND user_id=?", (queued['id'], uid))
    base = '/api/me/knowledge'
    assert admin.post(base + '/learning/retry').status_code == 409
    retry = user.post(base + '/learning/retry')
    assert retry.status_code == 202
    assert retry.json()['queued'] and retry.json()['id'] != queued['id']
    retry_id = retry.json()['id']
    assert user.post(f'{base}/builds/{retry_id}/cancel').raise_for_status().json()['status'] == 'canceled'

    learning = '/api/conversations/root/style-learning'
    assert admin.post(learning + '/learn').status_code == 404
    assert user.patch(learning, json={'enabled': True}).raise_for_status().json()['enabled']
    assert user.get(learning).raise_for_status().json()['can_enable']
    next_run = user.post(learning + '/learn').raise_for_status().json()
    assert next_run['queued'] and next_run['id'] != retry_id
    user.post(f"{base}/builds/{next_run['id']}/cancel").raise_for_status()

    assert user.delete(base + '/active').raise_for_status().json() == {'active_build_id': None}
    assert user.post(base + '/builds/delete-all').raise_for_status().json() == {'deleted': 3}
    assert user.get(base + '/builds/original').status_code == 404



def test_soul_learning_history_preserves_daily_count_after_bulk_delete(pg_database):
    from avatar.contracts.db import AccountScope, StatementSpec
    from avatar.knowledge import repository

    owner = 'learning-owner'
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'fixture','user',now())", (owner,owner))
        db.executemany("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,
            stage,created_at,updated_at) VALUES(?,?,'','[]','{}','','canceled','',now(),now())""",
            [('single',owner),('bulk',owner)])
    with account_database_access(owner), pg_database.write(AccountScope(owner)) as db:
        repository.new_learning_run(db,'single',owner,True,'2026-12-06','[]','[]')
        repository.new_learning_run(db,'bulk',owner,True,'2026-12-07','[]','[]')
        repository.delete_build(db,owner,'single')
        assert not repository.learned_today(db,owner,'2026-12-06')
        assert [row['id'] for row in repository.delete_historical_builds(db,owner)] == ['bulk']
        assert repository.learned_today(db,owner,'2026-12-07')
        assert repository.learning_run(db,owner,'bulk') is None
        row = db.query_one(StatementSpec('retained_learning_history',
            'SELECT build_id,build_ref_id FROM style_learning_runs WHERE user_id=%s'), (owner,))
        assert row == {'build_id':'bulk','build_ref_id':None}


def test_knowledge_asset_and_folder_http_ownership(context):
    from fastapi import HTTPException

    app, user, other = context
    with pytest.raises(HTTPException) as unauthorized:
        app.state.knowledge.review_source({'id': current_user_id(user), 'role': 'user'}, 'build', 'asset')
    assert unauthorized.value.status_code == 403
    folders = '/api/me/knowledge/folders'
    assets = '/api/me/knowledge/assets'
    assert user.post(folders, json={'path': 'notes', 'caption': '项目记录'}).status_code == 201
    uploaded = user.post(assets, files={'file': ('draft.txt', b'private material', 'text/plain')},
                         data={'relative_path': 'notes/draft.txt'}).raise_for_status().json()
    asset = f"{assets}/{uploaded['id']}"
    assert user.patch(asset, json={'caption': '私人草稿'}).raise_for_status().json()['caption'] == '私人草稿'
    assert other.patch(asset, json={'caption': '越权修改'}).status_code == 404
    assert other.patch(asset + '/name', json={'new_name': 'stolen.txt'}).status_code == 404
    assert other.get(asset).status_code == 404
    assert other.delete(asset).status_code == 404
    assert other.patch(folders, json={'path': 'notes', 'new_name': 'stolen'}).status_code == 404
    assert other.get(assets).raise_for_status().json() == []
    assert 'notes' not in other.get(folders).raise_for_status().json()['items']

    renamed = user.patch(asset + '/name', json={'new_name': 'edited.txt'}).raise_for_status().json()
    assert renamed['files'][0]['relative_path'] == 'notes/edited.txt'
    assert user.patch(folders, json={'path': 'notes', 'new_name': 'archive'}).raise_for_status().json()['path'] == 'archive'
    assert user.get(folders).raise_for_status().json()['captions'] == {'archive': '项目记录'}
    listed = user.get(assets).raise_for_status().json()
    assert (listed[0]['id'], listed[0]['relative_path'], listed[0]['caption']) == (
        uploaded['id'], 'archive/edited.txt', '私人草稿')
    assert user.get(asset).raise_for_status().content == b'private material'
    assert user.delete(asset).raise_for_status().json()['changed_count'] == 1
    assert user.request('DELETE', folders, json={'path': 'archive'}).raise_for_status().json()['items'] == []


def test_soul_question_bank_and_interview_through_http(provisioned_context, monkeypatch):
    app, user, admin = provisioned_context
    bank = '/api/admin/soul-question-bank'
    category = {'id': 'tone', 'name': '沟通语气'}
    question = {'id': 'tone-one', 'category': 'tone', 'prompt': '在回答熟悉同事的问题时，我会先直接给出结论。'}
    assert user.get(bank).status_code == 403
    assert user.post(bank + '/categories', json=category).status_code == 403
    assert admin.post(bank + '/categories', json=category).status_code == 201
    assert admin.post(bank + '/questions', json=question).status_code == 201
    edited = {**question, 'prompt': '在回应熟悉同事的提问时，我倾向先明确表达观点。'}
    assert admin.put(bank + '/questions/tone-one', json=edited).raise_for_status().json() == {'saved': True}
    topics = ('陌生客户', '急需帮助的同事', '合作伙伴', '长期朋友')
    package = {'name': '语气素材', 'categories': [category], 'questions': [
        {'id': f'tone-import-{i}', 'category': 'tone', 'prompt': f'和{topic}讨论新想法时，我喜欢先了解对方的期待。'}
        for i, topic in enumerate(topics, 1)
    ]}
    assert admin.post(bank + '/import', json=package).raise_for_status().json() == {'added': 4, 'skipped': 0}
    assert admin.put(bank + '/categories/tone', json={**category, 'active': True}).raise_for_status().json() == {'saved': True}
    page = admin.get(bank, params={'category': 'tone', 'status': 'active'}).raise_for_status().json()
    assert page['total'] == 5
    assert next(item for item in page['items'] if item['id'] == edited['id'])['prompt'] == edited['prompt']

    async def followup(_row, _config, _key, system, _message, **_inputs):
        if '只输出 JSON 对象' in system:
            return json.dumps({'question': '如果同事没听懂，你会怎样重新表达？'})
        assert '风格分析器' in system
        return '用具体例子解释'

    monkeypatch.setattr(app.state.soul_builds, 'generate', followup)
    base = '/api/me/knowledge/builds'
    build = user.post(base, json={'prompt': '简明地提供帮助', 'asset_ids': [], 'interview_rounds': 3})
    assert build.status_code == 202
    identifier = build.json()['id']
    detail_url = f'{base}/{identifier}'
    uid = current_user_id(user)
    assert asyncio.run(app.state.soul_builds.once(identifier, user_id=uid))
    detail = user.get(detail_url).raise_for_status().json()
    assert (detail['status'], detail['phase']) == ('waiting_user', 'questionnaire')
    assert len(detail['question_plan']) == 3
    answers = [{'id': row['id'], 'choice': 'B'} for row in detail['question_plan']]
    response_data = {'revision': detail['updated_at'], 'answers': answers, 'submit': True}
    assert admin.post(detail_url + '/questionnaire', json=response_data).status_code == 404
    result = user.post(detail_url + '/questionnaire', json=response_data).raise_for_status().json()
    assert (result['id'], result['status']) == (identifier, 'queued')

    assert asyncio.run(app.state.soul_builds.once(identifier, user_id=uid))
    detail = user.get(detail_url).raise_for_status().json()
    assert (detail['status'], detail['phase']) == ('waiting_user', 'followup')
    assert detail['interview'][-1]['question'] == '如果同事没听懂，你会怎样重新表达？'
    followup_data = {'revision': detail['updated_at'], 'answer': '我会用身边的实际例子。'}
    assert admin.post(detail_url + '/answer', json=followup_data).status_code == 404
    submitted = user.post(detail_url + '/answer', json=followup_data)
    assert submitted.status_code == 202
    assert submitted.json() == {'id': identifier, 'status': 'queued'}
    assert user.get(detail_url).raise_for_status().json()['interview'][-1]['answer'] == followup_data['answer']


def test_soul_export_preserves_full_questionnaire_and_old_markdown(context):
    import io
    from zipfile import ZipFile

    from everos.core.persistence.memory_root import MemoryRoot
    from everos.infra.persistence.markdown import EpisodeWriter
    from avatar.core.db import dump, now
    from avatar.knowledge.soul_document import FIELDS

    app, client, _ = context
    user = client.get('/api/auth/me').json()['user']
    uid = user['id']
    knowledge = app.state.knowledge
    stamp = now()
    assets = [client.post('/api/me/knowledge/assets',
        files={'file':(f'AVATAR_MEDIA_{label}.txt',f'sample {label}'.encode(),'text/plain')}).raise_for_status().json()['id']
        for label in ('one','two')]
    turns = [{'kind':'interview' if index<150 else 'followup','question':f'第 {index+1} 题','answer':'简短作答'}
             for index in range(155)]
    doc = dict.fromkeys(FIELDS,'') | {'voice':'清楚表达'}
    with app.state.database.connect(write=True,account_scope=uid) as db:
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,
            stage,created_at,updated_at,document,interview,interview_rounds)
            VALUES('long-interview',?,'',?,'{}',?,'approved','',?,?,?,?,5)""",
            (uid,dump(assets),stamp,stamp,stamp,dump(doc),dump(turns)))
        db.execute("INSERT INTO active_souls VALUES(?,'long-interview')",(uid,))
    owner,root = knowledge.memory.scope(uid)
    project = knowledge.memory.project({'id':'long-interview','origin':'build'})
    content = '开头\n\n### 沟通细节\n保留此段正文\n<!-- 普通注释 -->'
    asyncio.run(EpisodeWriter(MemoryRoot(root)).append_entry(owner,inline={'timestamp':stamp},
        sections={'Subject':'沟通','Summary':'结论先行','Content':content},
        app_id='avatar-soul',project_id=project))
    exported = client.get('/api/me/knowledge/export').raise_for_status()
    with ZipFile(io.BytesIO(exported.content)) as bundle:
        soul=json.loads(bundle.read('soul.json'))
        assert soul['interview']==turns
        episodes=json.loads(bundle.read('memory/episodes.json'))
        assert episodes[0]['content']==content.replace('### 沟通','#### 沟通')
        assets=json.loads(bundle.read('assets/index.json'))
        assert len({asset['relative_path'] for asset in assets})==2
        assert all(asset['relative_path'].endswith('.txt') and 'AVATAR_MEDIA_' not in asset['relative_path'] for asset in assets)
    with app.state.database.connect(write=True,account_scope=uid) as db:
        db.execute("UPDATE soul_builds SET observations=? WHERE id='long-interview'",(dump(['历史观察']*513),))
    rejected=client.get('/api/me/knowledge/export')
    assert rejected.status_code==413
    assert '观察' in rejected.json()['detail']


def test_soul_project_gc_keeps_disk_on_failed_commit(tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from avatar.contracts.db import AccountScope
    from avatar.knowledge.everos_gc import reclaim

    owner='a'*64
    project='build-'+'b'*32
    target=tmp_path/'avatar-soul'/project/'users'/owner
    state=tmp_path/'.avatar-worker'/owner/project
    target.mkdir(parents=True)
    state.mkdir(parents=True)
    (state/'.lock').touch()
    committed=False

    @contextmanager
    def write(scope):
        assert scope == AccountScope('account')
        yield SimpleNamespace(query_all=lambda *_:[],execute=lambda *_:0)
        assert target.is_dir() and state.is_dir()
        if not committed:
            raise OSError('simulated commit failure')

    memory=SimpleNamespace(scope=lambda _: (owner,tmp_path),
        knowledge=SimpleNamespace(database=SimpleNamespace(write=write)))
    with pytest.raises(OSError,match='simulated commit failure'):
        reclaim(memory,'account',{project})
    assert target.is_dir() and state.is_dir()
    committed=True
    reclaim(memory,'account',{project})
    assert not target.exists() and not state.exists()
