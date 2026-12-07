import asyncio
import socket
import threading
from types import SimpleNamespace

from avatar.core.dispatch import Changes
from avatar.runtime.ops_repository import OpsRepository, take_dispatch_batch
from avatar.core.http_metrics import Minute
from avatar.core.monitoring import PlatformMonitor
from avatar.protocols.tasks.personal import PersonalTaskService
from avatar.runtime.worker import ProvisionWorker


def test_dispatch_listens_for_commit_and_drains_preexisting_work(pg_database, monkeypatch, tmp_path):
    from psycopg import OperationalError
    from avatar.core import dispatch
    scans = []
    monkeypatch.setattr(dispatch, 'record_duration', lambda *args: scans.append(args))
    # A reserved, non-listening loopback port cannot reach a real broker.
    unavailable = socket.socket()
    unavailable.bind(('127.0.0.1', 0))
    bootstrap = f'127.0.0.1:{unavailable.getsockname()[1]}'
    invalidated = threading.Event()
    changes = Changes(pg_database, str(tmp_path / 'absent.sock'), bootstrap, invalidated.set, take_batch=take_dispatch_batch)

    def pending():
        with pg_database.connect() as db:
            return db.execute('SELECT count(*) FROM avatar_dispatch_events').fetchone()[0]

    def emit(queue):
        with pg_database.connect(write=True) as db:
            db.execute("SELECT avatar_emit('work',?)", (queue,))

    def seed_backlog(queue):
        with pg_database.connect(write=True) as db:
            db.execute('INSERT INTO avatar_dispatch_events(payload) VALUES(?)', (f'["work","{queue}"]',))

    async def check():
        seed_backlog('chat')
        listener = asyncio.create_task(changes.run())
        try:
            await asyncio.wait_for(changes.work['chat'].wait(), 2)
            # Ready transitions set all latches. Verify the committed backlog itself.
            async with asyncio.timeout(2):
                while await asyncio.to_thread(pending):
                    await asyncio.sleep(.01)
            await asyncio.sleep(.1)
            baseline = len(scans)
            await asyncio.sleep(.65)
            assert len(scans) == baseline
            assert changes.can_push and not changes.can_dispatch
            changes.work['soul'].clear()
            with pg_database.connect(write=True) as db:
                db.execute("SELECT avatar_emit('work','soul')")
                await asyncio.sleep(.1)
                assert not changes.work['soul'].is_set()

            await asyncio.wait_for(changes.work['soul'].wait(), 1)
            with changes.watch(('reviews',)) as event:
                with pg_database.connect(write=True) as db:
                    db.execute("SELECT avatar_emit('reviews')")
                await asyncio.wait_for(event.wait(), 1)
                assert event.take() == {'reviews'} and invalidated.is_set()
            # A local update arrives before the relay acknowledges its durable outbox record.
            async with asyncio.timeout(2):
                while await asyncio.to_thread(pending):
                    await asyncio.sleep(.01)
        finally:
            listener.cancel()
            await asyncio.wait_for(asyncio.gather(listener, return_exceptions=True), 2)
        assert changes.loop is None and not any(changes.health.values())
        await asyncio.to_thread(emit, 'index')
        assert not await asyncio.to_thread(pending)
        # Simulate an event committed by the previous process before it could acknowledge it.
        seed_backlog('index')
        restarted = Changes(pg_database, '', '', lambda: None, take_batch=take_dispatch_batch)
        forward = restarted._forward
        batches = []
        async def lose_first_connection(payloads):
            batches.append(tuple(payloads))
            if len(batches) == 1:
                raise OperationalError('test connection lost before acknowledgement')
            await forward(payloads)

        monkeypatch.setattr(restarted, '_forward', lose_first_connection)
        listener = asyncio.create_task(restarted.run())
        try:
            async with asyncio.timeout(5):
                while await asyncio.to_thread(pending):
                    await asyncio.sleep(.01)
            assert batches == [('["work","index"]',)] * 2
        finally:
            listener.cancel()
            await asyncio.wait_for(asyncio.gather(listener, return_exceptions=True), 2)
        assert restarted.loop is None

    with unavailable:
        asyncio.run(check())


def test_updates_reauthenticates_and_stops_before_emitting_if_access_changes(monkeypatch):
    from contextlib import aclosing, contextmanager

    import pytest
    from fastapi import Request

    from avatar.accounts.auth import current_user
    from avatar.api import update_routes
    from avatar.contracts.db import ServiceScope
    from avatar.core.database_access import database_access

    initial_actor = dict(id='owner', role='admin', subject=None, verified_at=None,
                         identity_name=None, draft=None, is_root=0, auth_method='local',
                         access_scope='full')
    actor = initial_actor
    scopes = []
    now = 0.

    @contextmanager
    def read(scope):
        scopes.append((database_access()[0], scope))
        yield SimpleNamespace(query_one=lambda *_: actor)

    authentication = ServiceScope("Authenticate session cookie")

    async def wait_for_event_or_timeout(event, timeout):
        nonlocal now
        if not event.is_set():
            assert timeout == 25.
            now += timeout

    loop = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(update_routes, 'asyncio',
                        SimpleNamespace(get_running_loop=lambda: loop, to_thread=asyncio.to_thread))
    monkeypatch.setattr(update_routes, 'wait_change', wait_for_event_or_timeout)
    changes = Changes(None, '', '', lambda: None, take_batch=take_dispatch_batch)
    changes.set_ready('postgres', True)
    app = SimpleNamespace(state=SimpleNamespace(
        changes=changes, database=SimpleNamespace(read=read),
        settings=SimpleNamespace(oidc_enabled=False, oidc_issuer=''),
    ))
    request = Request({'type': 'http', 'method': 'GET', 'path': '/api/updates', 'app': app,
                       'headers': [(b'cookie', b'avatar_session=fixture')]})

    async def check():
        nonlocal actor
        for change in (None, {'role': 'user'}, {'access_scope': 'profile'}, {'id': 'other'}):
            actor = initial_actor
            scopes.clear()
            async with aclosing(current_user(request)) as dependency:
                user = await anext(dependency)
                response = await update_routes.updates(request, user)
                assert response.media_type == 'text/event-stream'
                async with aclosing(response.body_iterator) as stream:
                    assert await anext(stream) == 'event: ready\ndata: {}\n\n'
                    assert await anext(stream) == ': keep-alive\n\n'
                    changes.mark(('inbox', 'owner'))
                    assert await anext(stream) == 'event: change\ndata: ["inbox"]\n\n'
                    assert database_access() == ('owner', False)
                    assert scopes == [(None, authentication), ('owner', authentication)]
                    changes.mark(('reviews',))
                    assert await anext(stream) == 'event: change\ndata: ["reviews"]\n\n'

                    actor = None if change is None else {**initial_actor, **change}
                    if change is not None:
                        changes.mark(('reviews',))
                    with pytest.raises(StopAsyncIteration):
                        await anext(stream)
                    assert scopes == [(None, authentication)] + [('owner', authentication)] * 3
                assert not changes.watchers
            assert database_access() == (None, False)

    asyncio.run(check())


def test_pure_postgres_http_lifespan_delivers_commits_and_stops(tmp_path, postgres_url, pg_database):
    from avatar.api.app import create_app
    from avatar.core.config import Settings

    app = create_app(Settings(data_dir=tmp_path, database_url=postgres_url, redis_socket='', kafka_bootstrap=''),
                     run_worker=False)
    changes, database = app.state.changes, app.state.database
    reviews = threading.Event()
    changes.invalidate_reviews = reviews.set

    async def check():
        assert not database.dispatch_enabled
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            assert changes.loop is asyncio.get_running_loop()
            async with asyncio.timeout(3):
                while not changes.can_push:
                    await asyncio.sleep(.01)
            assert changes.can_dispatch
            changes.work['provision'].clear()
            with changes.watch(('reviews',), ('overview', 'owner')) as owner, changes.watch(('overview', 'other')) as other:
                with database.connect(write=True) as db:
                    db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','hash','user',now())")
                    db.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                                  VALUES('submission','owner',now(),'{}','pending',now())""")
                    db.execute("UPDATE profile_submissions SET status='approved' WHERE id='submission'")
                    db.execute("""INSERT INTO account_provision_jobs(id,user_id,submission_id,status,updated_at)
                                  VALUES('job','owner','submission','queued',now())""")
                    await asyncio.sleep(.05)
                    assert not reviews.is_set() and not owner.is_set() and not changes.work['provision'].is_set()
                await asyncio.wait_for(changes.work['provision'].wait(), 1)
                received = set()
                async with asyncio.timeout(1):
                    while received != {'reviews', 'overview'}:
                        await owner.wait()
                        received.update(owner.take())
                assert reviews.is_set() and not other.is_set()
                # A separately opened WIT/CLI pool discovers this schema's listener.
                changes.work['provision'].clear()
                with pg_database.connect(write=True) as db:
                    db.execute("UPDATE account_provision_jobs SET status='waiting' WHERE id='job'")
                    await asyncio.sleep(.05)
                    assert not changes.work['provision'].is_set() and not owner.is_set()
                async with asyncio.timeout(1):
                    await changes.work['provision'].wait()
                    await owner.wait()
                assert owner.take() == {'overview'} and not other.is_set()

        assert changes.loop is None and not database.dispatch_enabled

    asyncio.run(check())


def test_standalone_wit_writes_no_outbox_and_relay_start_observes_commit(tmp_path, postgres_url, pg_database):
    from avatar.core.config import Settings
    from avatar.runtime.wit_components import ApplicationServices

    services = ApplicationServices.create(
        Settings(data_dir=tmp_path, database_url=postgres_url, kafka_bootstrap='127.0.0.1:1'))
    relay = Changes(pg_database, '', '', lambda: None, take_batch=take_dispatch_batch)

    async def check():
        listener = None
        try:
            with services.database.connect(write=True) as db:
                db.execute("SELECT avatar_emit('work','soul')")
                assert db.execute('SELECT count(*) FROM avatar_dispatch_events').fetchone()[0] == 0
                # The first ledger scan must see writes that started without a listener.
                listener = asyncio.create_task(relay.run())
                async with asyncio.timeout(2):
                    while not db.execute("""SELECT EXISTS(
                        SELECT 1 FROM pg_locks mine JOIN pg_locks waiting
                        USING (locktype,database,classid,objid,objsubid)
                        WHERE mine.locktype='advisory' AND mine.pid=pg_backend_pid()
                        AND mine.mode='ShareLock' AND NOT waiting.granted)""").fetchone()[0]:
                        await asyncio.sleep(.01)
                assert not relay.can_push
            await asyncio.wait_for(relay.work['soul'].wait(), 1)
            assert relay.can_push
        finally:
            if listener is not None:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    try:
        asyncio.run(check())
    finally:
        services.chat.rag.store.close()
        services.database.close()


def test_monitor_restored_minute_is_counted_once(pg_database, monkeypatch):
    from avatar.core import monitoring
    monkeypatch.setattr(monitoring, 'time', lambda: 6000)
    monitor = PlatformMonitor(OpsRepository(pg_database), None, None)
    old = Minute()
    monitor._rollup([(99, old.totals())], 100, False)
    monitor.pending_until = 98
    sample = monitor.http.at(99)
    sample.counts['requests'] = 3
    route = sample.route('GET /api/me')
    route.requests = 3
    route.status_codes['200'] = 3
    for elapsed in (.01, .02, .13):
        route.record('latency', elapsed)
    asyncio.run(monitor.persist_completed())
    assert [(key, value['requests']) for key, value in monitor.history] == [(99, 3)]

    restarted = PlatformMonitor(OpsRepository(pg_database), None, None)
    asyncio.run(restarted.persist_completed())
    assert [(key, value['requests']) for key, value in restarted.history] == [(99, 3)]
    rows = asyncio.run(restarted.read_routes(99, 1, 'GET /api/me'))
    row, = rows
    assert row['route'] == 'GET /api/me'
    assert row['sample_count'] == 3 and row['p99_ms'] == row['max_ms'] == 130
    assert row['status_codes'] == {'200': 3}


def test_empty_provision_claim_runs_off_loop(pg_database, monkeypatch):
    transactions = []

    def track(entry, method):
        def call(*args, **kwargs):
            writes = entry == 'write' or (entry == 'connect' and kwargs.get('write', False))
            transactions.append((threading.get_ident(), writes))
            return method(*args, **kwargs)
        return call

    for entry in ('connect', 'read', 'write'):
        monkeypatch.setattr(pg_database, entry, track(entry, getattr(pg_database, entry)))
    from avatar.conversation.identity_repository import ConversationIdentityRepository
    from avatar.profiles.provision_repository import ProfileProvisionLifecycle

    profiles = ProfileProvisionLifecycle(pg_database, ConversationIdentityRepository())
    assert asyncio.run(ProvisionWorker(pg_database, None, profiles).once()) is False
    assert transactions
    assert all(thread != threading.get_ident() for thread, _ in transactions)
    assert not any(writes for _, writes in transactions)


def test_provision_claim_skips_an_account_locked_by_another_transaction(pg_database):
    from concurrent.futures import ThreadPoolExecutor

    from avatar.conversation.identity_repository import ConversationIdentityRepository
    from avatar.profiles.provision_repository import ProfileProvisionLifecycle

    lifecycle = ProfileProvisionLifecycle(pg_database, ConversationIdentityRepository())
    with pg_database.pool.connection() as connection:
        for owner, seconds in (('first', 2), ('second', 1)):
            connection.execute("""INSERT INTO users(id,username,password,role,created_at)
                VALUES(%s,%s,'fixture','user',now())""", (owner, owner))
            connection.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                VALUES(%s,%s,now(),'{}','approved',now())""", (owner, owner))
            connection.execute("""INSERT INTO account_provision_jobs(id,user_id,submission_id,status,updated_at)
                VALUES(%s,%s,%s,'queued',now()-(%s * interval '1 second'))""", (owner, owner, owner, seconds))
    with ThreadPoolExecutor() as worker, pg_database.pool.connection() as connection:
        connection.execute("SELECT id FROM users WHERE id='first' FOR UPDATE")
        job, _ = worker.submit(lifecycle.claim_provisioning).result(timeout=3)
        assert job['user_id'] == 'second'
        first, second = connection.execute("SELECT status FROM account_provision_jobs ORDER BY id").fetchall()
        assert (first, second) == (('queued',), ('running',))


def test_expired_guest_hidden_before_bounded_cleanup(pg_database, monkeypatch):
    from avatar.conversation.memory import ConversationMemory
    from avatar.core.db import now
    service = PersonalTaskService.__new__(PersonalTaskService)
    service.database = pg_database
    memory = ConversationMemory(pg_database)
    service.chat = SimpleNamespace(memory=memory)
    remove = memory.remove

    def remove_after_new_turn(conversation_id, **kwargs):
        if conversation_id == 'refreshed':
            with pg_database.connect(write=True) as db:
                db.execute('UPDATE chat_conversations SET updated_at=? WHERE id=?', (now(), conversation_id))
        remove(conversation_id, **kwargs)

    monkeypatch.setattr(memory, 'remove', remove_after_new_turn)
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','hash','user','2000-01-01T00:00:00Z')")
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES ('owner','owner','{}','{}',now(),now(),now())""")
        for session in ('stale', 'refreshed'):
            db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
                VALUES(?,'owner','acps','owner',NULL,'town-guest','guest','2000-01-01T00:00:00Z','2000-01-01T00:00:00Z')""", (session,))
        for task in ('one', 'two', 'three'):
            db.execute("""INSERT INTO avatar_aip_tasks(user_id,local_aic,peer_aic,group_id,session_id,task_id,command_id,document,is_guest,sent_at)
                VALUES('owner','owner','town-http#guest:key','','session',?,?,'{"sentAt":"2000-01-01T00:00:00Z"}',true,'2000-01-01T00:00:00Z')""", (task, task))
        row = service.task_row(db, ('owner','town-http#guest:key','','session','two'), 'owner')
        assert row is None
    service.expire_guests(batch_size=2)
    with pg_database.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM avatar_aip_tasks').fetchone()[0] == 1
        assert [row[0] for row in db.execute('SELECT id FROM chat_conversations')] == ['refreshed']


def test_cancelled_town_request_finishes_admission_then_drains_generation(tmp_path, monkeypatch):
    from avatar.core.config import Settings
    service = SimpleNamespace(database=None, attachments=SimpleNamespace(directory=tmp_path))
    town = PersonalTaskService(SimpleNamespace(service=service), Settings(data_dir=tmp_path, public_visitor_enabled=True))
    entered, commit = threading.Event(), threading.Event()
    started, stopped = asyncio.Event(), asyncio.Event()

    def admit(command, context, owner, aic, target, principal, public, scope, operation, session):
        entered.set()
        assert commit.wait(3)
        result = {'id':'writer', 'taskId':scope[-1], 'sessionId':session, 'status':{'state':'working'}}
        return 'start', scope, (1, result, {'run_id':'test'}, False)

    async def generate(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(town, 'target', lambda *_: {})
    monkeypatch.setattr(town, '_admit', admit)
    monkeypatch.setattr(town, 'generate', generate)

    async def check():
        command = {'id':'one', 'taskId':'one', 'sessionId':'s', 'command':'start'}
        wire = SimpleNamespace(peer_aic='town', group_id='', headers={'x-avatar-access':'public'})
        request = asyncio.create_task(town.handle(command, wire, 'owner', 'avatar'))
        assert await asyncio.to_thread(entered.wait, 2)
        request.cancel()
        stopping = asyncio.create_task(town.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
        commit.set()
        await asyncio.wait_for(stopping, 2)
        await asyncio.gather(request, return_exceptions=True)
        assert request.cancelled() and started.is_set() and stopped.is_set()
        assert not town.accepting and not town.pending and not town.running

    asyncio.run(check())


def test_committed_certificate_request_wakes_worker_after_client_disconnect(monkeypatch):
    from avatar.runtime.platform_certificate import PlatformCertificate
    cert = PlatformCertificate(None, None)
    entered, committed = threading.Event(), threading.Event()

    def queue(current, actor):
        entered.set()
        assert committed.wait(2)

    monkeypatch.setattr(cert, 'status', lambda: {'certificate':{'id':'test'}})
    monkeypatch.setattr(cert, 'queue', queue)
    async def check():
        request = asyncio.create_task(cert.request('test', 'owner'))
        assert await asyncio.to_thread(entered.wait, 1)
        request.cancel()
        committed.set()
        await asyncio.gather(request, return_exceptions=True)
        assert request.cancelled() and cert.wake.is_set()

    asyncio.run(check())


def test_provision_worker_retries_startup_recovery(monkeypatch):
    from psycopg import OperationalError
    worker = ProvisionWorker(object(), None, None)
    attempts = []
    resumed = asyncio.Event()

    def recover():
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError('test connection unavailable')

    async def once():
        resumed.set()
        return False

    monkeypatch.setattr(worker, 'recover', recover)
    monkeypatch.setattr(worker, 'once', once)
    async def check():
        task = asyncio.create_task(worker.run())
        try:
            await asyncio.wait_for(resumed.wait(), 4)
            assert len(attempts) == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(check())
