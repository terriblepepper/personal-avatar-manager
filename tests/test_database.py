"""PostgreSQL 初始化、运行、隔离、协议存储及迁移。"""
import json
from contextlib import closing
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql

from avatar.runtime.ops_repository import SystemManagementRepository
from avatar.core.db import Database
from avatar.runtime.schema import install_schema
from avatar.protocols.tasks.management import SystemManagementService
# All test writes require a schema owned by the current test process

def test_unsafe_test_database_is_rejected_before_connecting(monkeypatch, postgres_schema):
    for target in ('', 'dbname=avatar_production host=invalid.invalid'):
        monkeypatch.setenv('TEST_POSTGRES_URL', target)
        with pytest.raises(RuntimeError, match='TEST_POSTGRES_URL'):
            with postgres_schema():
                pytest.fail('unsafe database accepted')


def test_unscoped_database_cannot_be_opened(tmp_path, postgres_url):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    config = conninfo_to_dict(postgres_url)
    del config['options']
    with pytest.raises(RuntimeError, match='schema'):
        Database(tmp_path, make_conninfo(**config))
    with closing(Database(tmp_path, postgres_url)) as scoped:
        with scoped.connect() as db:
            assert db.execute('SELECT current_schema()').fetchone()[0].startswith('avatar_test_')


def test_orphan_cleanup_waits_for_workers_and_tagged_connections(postgres_schema):
    import signal
    import subprocess
    import sys

    import psycopg
    from psycopg.conninfo import make_conninfo
    from tests.support import test_dsn

    dsn, _ = test_dsn()
    child_code = """
import signal
from psycopg.conninfo import conninfo_to_dict
from tests.support import isolated_schema
with isolated_schema() as url:
    print(conninfo_to_dict(url)['application_name'], flush=True)
    signal.pause()
"""
    with subprocess.Popen([sys.executable, '-c', child_code], stdout=subprocess.PIPE, text=True) as child:
        try:
            schema = child.stdout.readline().strip()
            assert schema.startswith('avatar_test_')
            with psycopg.connect(dsn, autocommit=True) as check:
                def exists():
                    return check.execute('SELECT to_regnamespace(%s) IS NOT NULL', (schema,)).fetchone()[0]
                with postgres_schema():
                    assert exists(), 'another active worker owns the lock'
                with psycopg.connect(make_conninfo(dsn, application_name=schema)):
                    child.kill()
                    assert child.wait(timeout=10) == -signal.SIGKILL
                    with postgres_schema():
                        assert exists(), 'a surviving service still uses this schema'
                with postgres_schema():
                    assert not exists(), 'the next run must reap the abandoned schema'
        finally:
            if child.poll() is None:
                child.kill()


# PostgreSQL schema must preserve cross-account owner checks

def test_domain_storage_has_fixed_hash_partitions_and_native_cascades(postgres_url):
    from avatar.runtime.domain_schema import install_domain_schema

    with psycopg.connect(postgres_url) as db:
        install_domain_schema(db)
        partitions = dict(db.execute("""SELECT parent.relname, count(*)
            FROM pg_partitioned_table partition
            JOIN pg_class parent ON parent.oid=partition.partrelid
            JOIN pg_inherits child ON child.inhparent=parent.oid
            WHERE parent.relnamespace=current_schema()::regnamespace AND partition.partstrat='h'
            GROUP BY parent.relname""").fetchall())
        assert partitions == {
            'chat_messages': 32, 'audit_events': 16, 'agent_loop_chunks': 16,
            'file_rag_vectors': 16, 'everos_vectors': 16, 'model_calls': 16,
        }
        assert not db.execute("""SELECT relname FROM pg_class
            WHERE relnamespace=current_schema()::regnamespace
              AND (relname LIKE 'chat_messages_u_%'
                   OR relname LIKE 'account_record_%' OR relname LIKE 'avatar_system_write_%'
                   OR relname IN ('avatar_user_data', 'avatar_system_records', 'avatar_user_record_keys',
                                  'avatar_aip_task_keys', 'avatar_directory', 'chat_message_tables'))""").fetchall()
        cascade = db.execute("""SELECT fk.conrelid::regclass::text, fk.confrelid::regclass::text
            FROM pg_constraint fk WHERE fk.contype='f' AND fk.conparentid=0 AND fk.confdeltype='c'
              AND fk.connamespace=current_schema()::regnamespace""").fetchall()
        assert set(cascade) >= {
            ('chat_messages', 'chat_conversations'), ('agent_loop_chunks', 'agent_loop_runs'),
            ('system_management_continuations', 'system_management_tasks'),
            ('system_management_receipts', 'system_management_tasks'),
        }


def test_schema_initializes_and_rejects_cross_account_owner(postgres_url):
    with psycopg.connect(postgres_url) as conn:
        install_schema(conn)
        indexes = {row[0] for row in conn.execute("""SELECT indexname FROM pg_indexes
            WHERE schemaname=current_schema() AND tablename='avatar_aip_tasks'""")}
        assert {'avatar_aip_tasks_guest_state', 'avatar_aip_tasks_finished'} <= indexes
        assert indexes.isdisjoint({'avatar_aip_working_deadline', 'avatar_aip_guest_sent_at'})
        conn.execute("""INSERT INTO users(id,username,password,role,created_at)
            VALUES ('schema-u','schema-u','x','user',now()), ('schema-v','schema-v','x','user',now())""")
        conn.execute("""INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,caption,created_at,relative_path)
            VALUES ('schema-a','schema-u','x','x',1,'x','x','x',now(),'x')""")
        with pytest.raises(psycopg.IntegrityError), conn.transaction():
            conn.execute("UPDATE knowledge_assets SET user_id='schema-v' WHERE id='schema-a'")


def upgrade_legacy_fixture(conn):
    from avatar.runtime.domain_schema import domain_schema_registry
    from avatar.runtime.schema_access import install_target_security, verify_target_security
    from scripts.migrate_domain_storage import migrate

    schema, = conn.execute('SELECT current_schema()').fetchone()
    suffix = schema.removeprefix('avatar_test_')
    roles = ('native_runtime_' + suffix, 'native_service_' + suffix)
    for role in roles:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
            conn.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(role)))
    return migrate(conn, schema, domain_schema_registry(), install_target_security, verify_target_security, *roles)


def seed_flat_legacy_accounts(conn):
    conn.execute("""
        CREATE TABLE avatar_schema_version(version integer PRIMARY KEY);
        INSERT INTO avatar_schema_version VALUES (1);
        CREATE TABLE users(id text PRIMARY KEY, username text NOT NULL, password text NOT NULL,
            role text NOT NULL, created_at text NOT NULL DEFAULT '2026-12-07Z',
            account_status text NOT NULL DEFAULT 'active');
        INSERT INTO users(id,username,password,role) VALUES
            ('a','account-a','x','user'), ('b','account-b','x','user'), ('empty','empty','x','user')
    """)


def test_existing_account_stays_out_of_first_run_on_upgrade(postgres_url):
    with psycopg.connect(postgres_url) as conn, conn.transaction(force_rollback=True):
        seed_flat_legacy_accounts(conn)
        conn.execute("""
            CREATE TABLE profile_submissions(id text PRIMARY KEY, user_id text REFERENCES users(id),
                last_modified_at text NOT NULL, snapshot text NOT NULL, status text NOT NULL, submitted_at text NOT NULL);
            INSERT INTO profile_submissions VALUES
                ('legacy-review','a','2026-12-07Z','{"kept":true}','approved','2026-12-07Z'),
                ('system-review',NULL,'2026-12-07Z','{}','pending','2026-12-07Z');
            CREATE TABLE provision_jobs(id text PRIMARY KEY, submission_id text NOT NULL REFERENCES profile_submissions(id),
                status text NOT NULL, updated_at text NOT NULL);
            INSERT INTO provision_jobs VALUES ('legacy-job','legacy-review','queued','2026-12-07Z')
        """)
        assert upgrade_legacy_fixture(conn)
        assert upgrade_legacy_fixture(conn) == []
        assert conn.execute("SELECT DISTINCT onboarding_stage FROM users").fetchall() == [('done',)]
        assert conn.execute("SELECT relkind FROM pg_class WHERE oid='profile_submissions'::regclass").fetchone() == ('r',)
        assert conn.execute("""SELECT id,user_id,snapshot::jsonb FROM profile_submissions ORDER BY id""").fetchall() == [
            ('legacy-review','a',{'kept': True}), ('system-review',None,{})]
        assert conn.execute("SELECT id,user_id,submission_id FROM account_provision_jobs").fetchall() == [
            ('legacy-job', 'a', 'legacy-review')]
        conn.execute("DELETE FROM profile_submissions WHERE id='legacy-review'")
        assert conn.execute("SELECT count(*) FROM account_provision_jobs").fetchone() == (0,)


def seed_legacy_chat_messages(conn):
    seed_flat_legacy_accounts(conn)
    conn.execute("""
        CREATE TABLE chat_conversations(id text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id), channel text NOT NULL,
            target_aic text NOT NULL, caller_id text, platform text NOT NULL, title text NOT NULL, created_at text NOT NULL,
            updated_at text NOT NULL, parent_id text REFERENCES chat_conversations(id));
        INSERT INTO chat_conversations VALUES
            ('a-root','a','assistant','','a','web','x','2026-12-07Z','2026-12-07Z',NULL),
            ('a-child','a','assistant','','a','web','x','2026-12-07Z','2026-12-07Z','a-root'),
            ('b-root','b','assistant','','b','web','x','2026-12-07Z','2026-12-07Z',NULL);
        CREATE TABLE chat_messages(id bigserial PRIMARY KEY, user_id text REFERENCES users(id),
            channel text NOT NULL, role text NOT NULL, content text NOT NULL, created_at text NOT NULL,
            conversation_id text REFERENCES chat_conversations(id), tool_events text NOT NULL DEFAULT '[]');
        INSERT INTO chat_messages(id,user_id,channel,role,content,created_at,conversation_id,tool_events) VALUES
            (100,NULL,'assistant','user','question','2026-12-07Z','a-child','[]'),
            (200,'a','assistant','assistant','answer','2026-12-07Z','a-child','[1]'),
            (300,'b','assistant','assistant','other','2026-12-07Z','b-root','[]');
        CREATE TABLE attachments(id text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id), filename text NOT NULL,
            content_type text NOT NULL, size bigint NOT NULL, sha256 text NOT NULL, extraction_status text NOT NULL, created_at text NOT NULL);
        INSERT INTO attachments VALUES ('material','a','x','x',0,'x','x','2026-12-07Z');
        CREATE TABLE chat_files(id text PRIMARY KEY, user_id text NOT NULL REFERENCES users(id), conversation_id text NOT NULL,
            filename text NOT NULL, content_type text NOT NULL, size bigint NOT NULL, extraction_status text NOT NULL,
            created_at text NOT NULL, generated_message_id bigint REFERENCES chat_messages(id) ON DELETE SET NULL);
        INSERT INTO chat_files VALUES ('file','a','a-root','x','x',0,'x','2026-12-07Z',200);
        CREATE TABLE chat_file_usages(message_id bigint REFERENCES chat_messages(id) ON DELETE CASCADE,
            file_id text REFERENCES chat_files(id), PRIMARY KEY(message_id,file_id));
        INSERT INTO chat_file_usages VALUES (100,'file');
        CREATE TABLE chat_message_materials(message_id bigint REFERENCES chat_messages(id) ON DELETE CASCADE,
            attachment_id text REFERENCES attachments(id), position integer NOT NULL, PRIMARY KEY(message_id,attachment_id));
        INSERT INTO chat_message_materials VALUES (200,'material',2);
        CREATE TABLE agent_intents(id text PRIMARY KEY,user_id text NOT NULL,conversation_id text NOT NULL,
            document text NOT NULL, created_at text NOT NULL, message_id bigint REFERENCES chat_messages(id) ON DELETE SET NULL);
        INSERT INTO agent_intents VALUES ('intent','a','a-child','{}','2026-12-07Z',200);
        CREATE TABLE agent_peer_sessions(id text PRIMARY KEY,left_user_id text NOT NULL,right_user_id text NOT NULL,
            creator_id text,created_at text NOT NULL,updated_at text NOT NULL);
        INSERT INTO agent_peer_sessions VALUES ('session','a','b','a','2026-12-07Z','2026-12-07Z');
        CREATE TABLE agent_task_memories(user_id text NOT NULL,session_id text NOT NULL,task_id text NOT NULL,content text NOT NULL,
            created_at text NOT NULL,source_message_id bigint REFERENCES chat_messages(id) ON DELETE SET NULL,PRIMARY KEY(user_id,task_id));
        INSERT INTO agent_task_memories VALUES ('a','session','task','memory','2026-12-07Z',200)
    """)


def seed_legacy_avatar(conn):
    conn.execute("""
        CREATE TABLE avatar_records(user_id text PRIMARY KEY REFERENCES users(id),aic text NOT NULL,certificate text NOT NULL,
            profile text NOT NULL,last_modified_at text NOT NULL,created_at text NOT NULL,updated_at text NOT NULL,
            acs_document text NOT NULL DEFAULT '{}',identity_status text NOT NULL DEFAULT 'active');
        INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES ('a','current-a','{}','{}','2026-12-07Z','2026-12-07Z','2026-12-07Z');
        CREATE TABLE avatar_identity_changes(old_aic text PRIMARY KEY,new_aic text UNIQUE,user_id text NOT NULL,created_at text NOT NULL);
        INSERT INTO avatar_identity_changes VALUES ('legacy-a','current-a','a','2026-12-07Z')
    """)


@pytest.mark.parametrize('legacy_sequence', [10, 1000])
def test_legacy_chat_messages_migrate_with_references(postgres_url, legacy_sequence):
    with psycopg.connect(postgres_url) as conn, conn.transaction(force_rollback=True):
        seed_legacy_chat_messages(conn)
        seed_legacy_avatar(conn)
        conn.execute("""
            CREATE TABLE agent_wire_results(command_id text NOT NULL,local_aic text NOT NULL,peer_aic text NOT NULL,
                session_id text NOT NULL,task_id text NOT NULL,state text NOT NULL,document text NOT NULL,
                result_number bigserial UNIQUE,PRIMARY KEY(local_aic,peer_aic,command_id));
            INSERT INTO agent_wire_results VALUES
                ('legacy-command','legacy-a','external-peer','session','task','completed','{}',42)
        """)
        conn.execute("SELECT setval('chat_messages_id_seq',%s)", (legacy_sequence,))
        assert upgrade_legacy_fixture(conn)
        assert upgrade_legacy_fixture(conn) == []
        rows = 'SELECT id,user_id,content,tool_events FROM chat_messages WHERE user_id=%s ORDER BY id'
        assert conn.execute(rows, ('a',)).fetchall() == [(100, 'a', 'question', '[]'), (200, 'a', 'answer', '[1]')]
        assert conn.execute(rows, ('b',)).fetchall() == [(300, 'b', 'other', '[]')]
        assert conn.execute(rows, ('empty',)).fetchall() == []
        assert conn.execute("""SELECT user_id,local_aic,result_number,document FROM agent_wire_results""").fetchone() == (
            'a', 'legacy-a', 42, '{}')
        assert conn.execute("""INSERT INTO agent_wire_results(
            command_id,local_aic,peer_aic,session_id,task_id,state,document,user_id)
            VALUES ('new-command','current-a','external-peer','session','task','working','{}','a')
            RETURNING result_number""").fetchone() == (43,)
        for table in ('chat_file_usages', 'chat_message_materials'):
            assert conn.execute("SELECT relkind FROM pg_class WHERE oid=%s::regclass", (table,)).fetchone() == ('r',)
        assert conn.execute("SELECT user_id,message_id,position FROM chat_message_materials").fetchone() == ('a', 200, 2)
        assert conn.execute("""SELECT (SELECT message_id FROM chat_file_usages),
            (SELECT generated_message_id FROM chat_files),
            (SELECT message_id FROM agent_intents),
            (SELECT source_message_id FROM agent_task_memories)""").fetchone() == (100, 200, 200, 200)
        for invalid in (
            "UPDATE chat_conversations SET user_id='b' WHERE id='a-child'",
            "UPDATE chat_file_usages SET message_id=200",
            "UPDATE chat_file_usages SET message_id=300",
            "UPDATE chat_files SET generated_message_id=100",
            "UPDATE chat_files SET generated_message_id=300",
            """INSERT INTO chat_files(
                id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at,generated_message_id)
                VALUES ('bad','a','a-root','x','x',0,'x',now(),300)""",
            "UPDATE chat_message_materials SET message_id=300",
            "UPDATE agent_intents SET message_id=300",
            "UPDATE agent_task_memories SET source_message_id=300",
            "UPDATE chat_messages SET id=400 WHERE user_id='a' AND id=200",
        ):
            with pytest.raises(psycopg.IntegrityError), conn.transaction():
                conn.execute(invalid)
        new_id, = conn.execute("""INSERT INTO chat_messages(user_id,channel,role,content,created_at,conversation_id)
            VALUES ('b','assistant','user','new',now(),'b-root') RETURNING id""").fetchone()
        assert new_id == max(300, legacy_sequence) + 1
        conn.execute("DELETE FROM chat_messages WHERE user_id='a'")
        assert not conn.execute("SELECT 1 FROM chat_file_usages").fetchone()
        assert not conn.execute("SELECT 1 FROM chat_message_materials").fetchone()
        assert conn.execute("""SELECT (SELECT generated_message_id FROM chat_files),
            (SELECT message_id FROM agent_intents),
            (SELECT source_message_id FROM agent_task_memories)""").fetchone() == (None, None, None)
        conn.execute("DELETE FROM chat_conversations WHERE user_id='a' AND id='a-child'")


def test_legacy_chat_message_migration_rejects_inconsistent_data(postgres_url):
    from scripts.migrate_domain_storage import CopyError

    with psycopg.connect(postgres_url) as conn, conn.transaction(force_rollback=True):
        seed_legacy_chat_messages(conn)
        conn.execute("""INSERT INTO chat_messages(id,channel,role,content,created_at)
            VALUES (400,'assistant','user','orphan','2026-12-07Z')""")
        with pytest.raises((CopyError, psycopg.IntegrityError), match='chat_messages|message'), conn.transaction():
            upgrade_legacy_fixture(conn)
        assert conn.execute("SELECT content FROM chat_messages WHERE id=400").fetchone() == ('orphan',)
        conn.execute("DELETE FROM chat_messages WHERE id=400")
        conn.execute("UPDATE agent_intents SET message_id=300")
        with pytest.raises((CopyError, psycopg.IntegrityError), match='agent_intents'), conn.transaction():
            upgrade_legacy_fixture(conn)
        assert conn.execute("SELECT message_id FROM agent_intents").fetchone() == (300,)
        assert conn.execute("SELECT user_id FROM chat_messages WHERE id=100").fetchone() == (None,)
        assert conn.execute("SELECT last_value,is_called FROM chat_messages_id_seq").fetchone() == (1, False)
        assert conn.execute("SELECT version FROM avatar_schema_version").fetchone() == (1,)


def test_personal_records_have_independent_storage_after_migration(postgres_url):
    from avatar.core.db_session import PostgresSession
    from avatar.models.repository import save_account_configuration

    with psycopg.connect(postgres_url) as conn, conn.transaction(force_rollback=True):
        seed_legacy_chat_messages(conn)
        seed_legacy_avatar(conn)
        conn.execute("""
            CREATE TABLE knowledge_assets(id text PRIMARY KEY,user_id text NOT NULL,filename text NOT NULL,mime text NOT NULL,
                size bigint NOT NULL,sha256 text NOT NULL,kind text NOT NULL,created_at text NOT NULL);
            INSERT INTO knowledge_assets VALUES ('legacy-material','a','x','text/plain',1,'hash','document','2026-12-07Z');
            CREATE TABLE avatar_entity_ports(user_id text PRIMARY KEY,port bigint NOT NULL UNIQUE);
            INSERT INTO avatar_entity_ports VALUES ('a',22100);
            CREATE TABLE material_folders(user_id text NOT NULL,path text NOT NULL,visibility text NOT NULL,
                PRIMARY KEY(user_id,path));
            INSERT INTO material_folders VALUES ('a','docs','public');
            CREATE TABLE audit_events(id bigserial PRIMARY KEY,user_id text,actor text NOT NULL,action text NOT NULL,
                detail text NOT NULL,created_at text NOT NULL);
            INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES(NULL,'system','test','','2026-12-07Z');
            CREATE TABLE model_settings(user_id text PRIMARY KEY,model_config text NOT NULL,updated_at text NOT NULL);
            INSERT INTO model_settings VALUES ('a','{}','2026-12-07Z');
            CREATE TABLE knowledge_asset_updates(user_id text PRIMARY KEY,revision text NOT NULL,updated_at text NOT NULL);
            INSERT INTO knowledge_asset_updates VALUES ('a','r','2026-12-07Z');
            CREATE TABLE attachment_collections(user_id text PRIMARY KEY,updated_at text NOT NULL);
            INSERT INTO attachment_collections VALUES ('b','2026-12-07Z')
        """)
        assert upgrade_legacy_fixture(conn)
        assert upgrade_legacy_fixture(conn) == []
        assert conn.execute("SELECT user_id,port FROM avatar_entity_ports").fetchone() == ('a', 22100)
        assert conn.execute("SELECT user_id,owner_user_id FROM audit_events WHERE action='test'").fetchone() == ('__system__', None)
        assert conn.execute("SELECT old_aic,new_aic,user_id FROM avatar_identity_changes").fetchone() == ('legacy-a', 'current-a', 'a')
        assert conn.execute("SELECT user_id,path,caption,visibility FROM material_folders").fetchone() == ('a', 'docs', '', 'public')
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES ('b',22100)")
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute("INSERT INTO avatar_identity_changes VALUES ('other','current-a','b',now())")
        conn.execute("INSERT INTO knowledge_folders(user_id,path) VALUES ('a','docs')")
        assert conn.execute("SELECT source_attachment_id FROM knowledge_assets WHERE id='legacy-material'").fetchone() == ('',)
        assert conn.execute("SELECT id FROM chat_messages WHERE user_id='a' ORDER BY id").fetchall() == [(100,), (200,)]
        assert conn.execute("SELECT revision,attempts,error FROM knowledge_asset_updates WHERE user_id='a'").fetchone() == ('r', 0, '')
        assert conn.execute("SELECT DISTINCT relkind FROM pg_class WHERE relnamespace=current_schema()::regnamespace "
                            "AND relname IN ('account_model_settings','knowledge_asset_updates','attachment_collections')").fetchall() == [('r',)]
        old_version, = conn.execute("SELECT version FROM account_model_settings WHERE user_id='a'").fetchone()
        save_account_configuration(PostgresSession(conn), 'llm', 'a', '{"model":"changed"}', '2026-12-08T00:00:00Z')
        assert conn.execute("SELECT version,updated_at::date::text FROM account_model_settings WHERE user_id='a'").fetchone() == (
            old_version + 1, '2026-12-08')
        conn.execute("INSERT INTO chat_agent_pauses VALUES ('a-child','a','pause','{}')")
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute("INSERT INTO chat_agent_pauses VALUES ('b-root','a','wrong','{}')")
        conn.execute("DELETE FROM chat_conversations WHERE user_id='a' AND id='a-child'")
        assert conn.execute("SELECT 1 FROM chat_agent_pauses").fetchone() is None
        assert conn.execute("SELECT 1 FROM agent_intents WHERE id='intent'").fetchone() is None


def test_legacy_knowledge_source_preserves_same_owner_and_content(postgres_url):
    with psycopg.connect(postgres_url) as conn, conn.transaction(force_rollback=True):
        seed_legacy_chat_messages(conn)
        seed_legacy_avatar(conn)
        conn.execute("""
            CREATE TABLE knowledge_assets(id text PRIMARY KEY,user_id text NOT NULL,filename text NOT NULL,mime text NOT NULL,
                size bigint NOT NULL,sha256 text NOT NULL,kind text NOT NULL,created_at text NOT NULL,
                source_attachment_id text NOT NULL DEFAULT '');
            INSERT INTO knowledge_assets VALUES
                ('valid','a','valid.txt','text/plain',1,'x','document','2026-12-07Z','material'),
                ('missing','a','missing.txt','text/plain',2,'q','document','2026-12-07Z','absent'),
                ('hash','a','hash.txt','text/plain',3,'r','document','2026-12-07Z','material'),
                ('owner','b','owner.txt','text/plain',4,'x','document','2026-12-07Z','material')
        """)
        assert upgrade_legacy_fixture(conn)
        assert conn.execute("""
            SELECT id,user_id,size,sha256,source_attachment_id FROM knowledge_assets ORDER BY id
        """).fetchall() == [
            ('hash','a',3,'r',''), ('missing','a',2,'q',''), ('owner','b',4,'x',''), ('valid','a',1,'x','material'),
        ]


# postgres runtime

@pytest.mark.quick
def test_postgres_transactions_and_rows(pg_database):
    from avatar.contracts.db import ServiceScope, StatementSpec

    scope = ServiceScope('Verify persisted test settings')
    upsert = StatementSpec('put_setting', """INSERT INTO system_settings(key,value) VALUES(%s,%s)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
    lookup = StatementSpec('read_setting', 'SELECT key,value FROM system_settings WHERE key=%s')
    key = 'runtime_test'
    with pg_database.write(scope) as db:
        db.execute(upsert, (key, 'first'))
        db.execute(upsert, (key, 'second'))
        assert db.query_one(lookup, (key,)) == {'key': key, 'value': 'second'}
    with pytest.raises(RuntimeError), pg_database.write(scope) as db:
        db.execute(upsert, (key, 'rolled back'))
        raise RuntimeError()
    with pg_database.read(scope) as db:
        assert db.query_one(lookup, (key,)) == {'key': key, 'value': 'second'}


def test_literal_placeholders_and_json_projection(pg_database):
    from avatar.contracts.db import PublicReadScope, StatementSpec

    projection = StatementSpec('literal_and_json_projection',
        "SELECT '?' AS literal, (%s::jsonb->>'name') AS name, strpos(%s,%s) AS pos")
    array = StatementSpec('json_array', 'SELECT value FROM jsonb_array_elements_text(%s::jsonb)')
    with pg_database.read(PublicReadScope()) as db:
        row = db.query_one(projection, ('{"name":"A"}', 'abc', 'b'))
        assert row == {'literal': '?', 'name': 'A', 'pos': 2}
        assert db.query_all(array, ('["a","b"]',)) == [{'value': 'a'}, {'value': 'b'}]


def test_postgres_business_keys_and_cache_lru(pg_database, monkeypatch):
    from datetime import UTC, datetime
    from avatar.core.database_access import account_database_access
    from avatar.models import artifact_cache
    db = pg_database
    db.initialize()
    with db.connect(write=True) as tx:
        assert tx.execute("SELECT count(*) FROM avatar_schema_version").fetchone()[0] == 1
        assert tx.execute("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema=current_schema() AND column_name='_rowid'""").fetchone()[0] == 0
        tx.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('cache-user','cache-user','hash','user','2026-01-01T00:00:00+00:00')")
        cursor = tx.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES('__system__','test','test','','2026-01-01T00:00:00+00:00') RETURNING id")
        event_id = cursor.fetchone()[0]
        assert tx.execute("SELECT action FROM audit_events WHERE user_id='__system__' AND id=?", (event_id,)).fetchone()[0] == 'test'
    with account_database_access('cache-user'):
        cache = artifact_cache.ArtifactCache(db)
        monkeypatch.setattr(artifact_cache, 'MAX_ITEMS', 2)
        for key in ('a', 'b'):
            cache.put('cache-user', 'test', 's', key, '你好')
        with db.connect(write=True) as tx:
            tx.execute("UPDATE model_artifact_cache SET last_used_at='2020-01-01T00:00:00+00:00' WHERE user_id='cache-user' AND digest=?",
                       (artifact_cache.fingerprint('a'),))
        assert cache.get('cache-user', 'test', 's', 'a') == '你好'
        def last_touch():
            with db.connect() as tx:
                return tx.execute("SELECT last_used_at FROM model_artifact_cache WHERE user_id='cache-user' AND digest=?",
                                  (artifact_cache.fingerprint('a'),)).fetchone()[0]
        aged = datetime(2020, 1, 1, tzinfo=UTC)
        assert last_touch() == aged
        assert cache.get('cache-user', 'test', 's', 'a') == '你好'
        assert last_touch() == aged
        cache.put('cache-user', 'test', 's', 'c', 3)
        assert cache.get('cache-user', 'test', 's', 'b') is None
        assert last_touch() > aged
        with db.connect() as tx:
            assert tx.execute("""SELECT bool_and(byte_size=octet_length(value)), count(*)
                FROM model_artifact_cache WHERE user_id='cache-user'""").fetchone()[:] == (True, 2)
        monkeypatch.setattr(artifact_cache, 'MAX_BYTES', 2)
        cache.put('cache-user', 'test', 's', 'd', 42)
        assert cache.get('cache-user', 'test', 's', 'a') is None
        assert cache.get('cache-user', 'test', 's', 'd') == 42

        from unittest.mock import Mock
        import asyncio
        monkeypatch.setattr(artifact_cache, 'MAX_BYTES', 8192)
        monkeypatch.setattr(artifact_cache, 'MAX_ITEMS', 64)
        prune_batch = Mock(wraps=artifact_cache.prune)
        monkeypatch.setattr(artifact_cache, 'prune', prune_batch)
        async def embed(items):
            return [[item] for item in items]
        keys = [*range(9), 0]
        for _ in range(2):
            assert asyncio.run(cache.vectors('cache-user', {}, keys, embed)) == [[k] for k in keys]
            assert prune_batch.call_count == 1


def test_upgrade_preserves_protocol_file_and_checkpoint_keys(postgres_url):
    with psycopg.connect(postgres_url) as raw, raw.transaction(force_rollback=True):
        seed_legacy_chat_messages(raw)
        seed_legacy_avatar(raw)
        raw.execute("""
            CREATE TABLE avatar_aip_tasks(_rowid bigserial PRIMARY KEY,local_aic text NOT NULL,peer_aic text NOT NULL,
                group_id text NOT NULL,session_id text NOT NULL,task_id text NOT NULL,command_id text NOT NULL,
                document text NOT NULL, direct_skill text);
            INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
                VALUES ('current-a','b','g','s','t','cmd',
                        '{"id":"existing","file_token":"keep","sentAt":"2026-12-07T04:00:00Z"}');
            CREATE TABLE agent_loop_runs(id uuid PRIMARY KEY,owner text NOT NULL,scope text NOT NULL,scope_id text NOT NULL,
                run_id text NOT NULL,writer text NOT NULL);
            INSERT INTO agent_loop_runs
                SELECT '0d7280ef-2d2a-4f52-87a6-40afa2916ed8','a','protocol',_rowid::text,'run','writer'
                FROM avatar_aip_tasks;
            CREATE TABLE agent_loop_chunks(run uuid REFERENCES agent_loop_runs(id),draft text NOT NULL,start_byte bigint NOT NULL,
                is_binary boolean NOT NULL, content bytea NOT NULL, PRIMARY KEY(run,draft,start_byte));
            INSERT INTO agent_loop_chunks SELECT id,'draft',0,true,decode('0066697874757265','hex') FROM agent_loop_runs;
            CREATE TABLE conversation_diagrams(id text PRIMARY KEY,user_id text NOT NULL,conversation_id text NOT NULL,cache_key text NOT NULL,
                source text NOT NULL,svg text NOT NULL,png bytea NOT NULL,height bigint NOT NULL,
                created_at text NOT NULL,updated_at text NOT NULL,expires_at text);
            INSERT INTO conversation_diagrams VALUES
                ('diagram','a','a-root','cache','source','svg',decode('00706e67','hex'),20,'2026-12-07Z','2026-12-07Z','2026-12-14Z');
            CREATE TABLE avatar_aip_task_commands(local_aic text NOT NULL,peer_aic text NOT NULL,group_id text NOT NULL,
                session_id text NOT NULL,task_id text NOT NULL,command_id text NOT NULL,PRIMARY KEY(local_aic,peer_aic,group_id,session_id,command_id));
            INSERT INTO avatar_aip_task_commands VALUES ('current-a','b','g','s','t','cmd');
            CREATE TABLE avatar_direct_receipts(task_number bigint REFERENCES avatar_aip_tasks(_rowid),local_aic text NOT NULL,
                peer_aic text NOT NULL,group_id text NOT NULL,command_id text NOT NULL,fingerprint text NOT NULL,
                document text NOT NULL,operation text NOT NULL,audit_until double precision NOT NULL DEFAULT 0,
                PRIMARY KEY(local_aic,peer_aic,group_id,command_id));
            INSERT INTO avatar_direct_receipts(task_number,local_aic,peer_aic,group_id,command_id,fingerprint,document,operation)
                SELECT _rowid,local_aic,peer_aic,group_id,command_id,'hash','{}','start' FROM avatar_aip_tasks
        """)
        key, = raw.execute("SELECT _rowid FROM avatar_aip_tasks").fetchone()
        run_id, = raw.execute("SELECT id FROM agent_loop_runs").fetchone()
        assert upgrade_legacy_fixture(raw)
        assert upgrade_legacy_fixture(raw) == []
        physical = ('agent_loop_runs', 'agent_loop_chunks', 'conversation_diagrams', 'chat_conversations',
                    'chat_files', 'chat_generation_jobs', 'agent_peer_sessions', 'agent_dialogues',
                    'agent_dialogue_messages', 'agent_session_members', 'agent_task_members', 'agent_task_files',
                    'agent_shared_workspaces', 'attachments', 'file_rag_documents', 'file_rag_nodes', 'file_rag_publications')
        for name in physical:
            relkind = 'p' if name == 'agent_loop_chunks' else 'r'
            assert raw.execute('SELECT relkind FROM pg_class WHERE oid=%s::regclass', (name,)).fetchone() == (relkind,)
        assert raw.execute("""SELECT t.task_number,t.document::jsonb->>'id',t.document::jsonb->>'file_token',t.sent_at IS NOT NULL
            FROM avatar_aip_tasks t JOIN agent_loop_runs r ON (r.user_id,r.protocol_id)=(t.user_id,t.task_number)
            WHERE t.user_id='a'""").fetchone() == (key, 'existing', 'keep', True)
        next_key, = raw.execute("""INSERT INTO avatar_aip_tasks(
            user_id,local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
            VALUES ('a','current-a','b','g','s','next','other','{}') RETURNING task_number""").fetchone()
        assert next_key > key
        assert raw.execute("SELECT task_id,task_number,user_id FROM avatar_aip_task_commands").fetchone() == ('t', key, 'a')
        assert raw.execute("SELECT task_number,user_id FROM avatar_direct_receipts").fetchone() == (key, 'a')
        assert raw.execute("SELECT run,content,user_id FROM agent_loop_chunks").fetchone() == (run_id, b'\x00fixture', 'a')
        assert raw.execute("SELECT png,expires_at IS NOT NULL FROM conversation_diagrams").fetchone() == (b'\x00png', True)
        raw.execute("DELETE FROM chat_conversations WHERE user_id='a' AND id='a-root'")
        assert raw.execute("SELECT count(*) FROM conversation_diagrams").fetchone() == (0,)
        raw.execute("DELETE FROM avatar_aip_tasks WHERE user_id='a' AND task_number=%s", (key,))
        for table in ('avatar_aip_task_commands','avatar_direct_receipts','agent_loop_runs','agent_loop_chunks'):
            assert raw.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table))).fetchone() == (0,)


def test_scoped_writers_share_only_the_schema_barrier(postgres_url):
    from avatar.core.postgres import WRITE_LOCK, lock_schema_transaction
    with psycopg.connect(postgres_url) as owner, psycopg.connect(postgres_url) as other:
        lock_schema_transaction(owner,WRITE_LOCK,account_scope='one',dispatch=True)
        assert owner.execute("SELECT current_setting('avatar.dispatch_enabled')").fetchone() == ('on',)
        lock_schema_transaction(other,WRITE_LOCK,account_scope='two')
        other.rollback()
        lock_schema_transaction(other, WRITE_LOCK, shared=True)
        other.rollback()
        for scope in ('one',None):
            with pytest.raises(psycopg.errors.LockNotAvailable), other.transaction():
                other.execute("SET LOCAL lock_timeout='100ms'")
                lock_schema_transaction(other,WRITE_LOCK,account_scope=scope)
        owner.commit()
        lock_schema_transaction(other,WRITE_LOCK)


def test_postgres_lexical_search_and_contains(pg_database):
    from avatar.core.database_access import account_database_access
    from avatar.rag.stores.lexical import LexicalStore
    store = LexicalStore(pg_database)
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,?,?,?)", ('lex-user', 'lex-user', 'hash', 'user', '2026-12-07T00:00:00Z'))
        db.execute("INSERT INTO file_rag_documents(source,file_id,user_id) VALUES(?,?,?)", ('chat', 'lex-file', 'lex-user'))
        db.execute("""INSERT INTO file_rag_publications(id,user_id,source,file_id,revision,signature,collection,coverage,record_ids,manifest,lexical_ready,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,true,?)""", ('lex-pub', 'lex-user', 'chat', 'lex-file', 'r1', 'sig', 'profile', 'full', '[]', '[]', '2026-12-07T00:00:00Z'))
        db.execute("UPDATE file_rag_documents SET active_publication=? WHERE file_id=?", ('lex-pub', 'lex-file'))
        db.execute("INSERT INTO file_rag_nodes(source,file_id,user_id,ordinal,collection,record_id) VALUES(?,?,?,?,?,?)", ('chat', 'lex-file', 'lex-user', 0, 'profile', 'rec-1'))
    with account_database_access('lex-user'):
        store.stage('lex-user', 'profile', (['rec-1'], [{'file_id': 'lex-file', 'source': 'chat', 'filename': 'guide.md'}], ['PostgreSQL 迁移指南全文']))
        assert store.contains('lex-user', 'profile', ['rec-1'])
    with pg_database.connect(write=True) as db:
        db.execute("""INSERT INTO file_rag_vectors(user_id,publication_id,node_id,source,file_id,
            lexical_text,lexical_metadata,tokens) SELECT user_id,'lex-pub',record_id,source,file_id,
            lexical_text,lexical_metadata,tokens FROM file_rag_vector_stage WHERE user_id='lex-user'""")
    with account_database_access('lex-user'):
        results = store.search('lex-user', 'profile', ['rec-1'], ['迁移'])
        assert [row['id'] for row in results] == ['rec-1']
        assert results[0]['metadata']['source'] == 'chat'
        assert store.search('lex-user', 'profile', ['rec-1'], ['absenttermxyz']) == []
        assert store.search('lex-user', 'profile', [], ['迁移']) == []
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('other-lex','other-lex','hash','user','2026-12-07T00:00:00Z')")
        db.execute("INSERT INTO file_rag_documents(source,file_id,user_id) VALUES('chat','other-file','other-lex')")
        db.execute("""INSERT INTO file_rag_publications(id,user_id,source,file_id,revision,signature,collection,
            coverage,record_ids,manifest,lexical_ready,created_at)
            VALUES ('other-pub','other-lex','chat','other-file','r1','sig','profile','full','[]','[]',true,'2026-12-07T00:00:00Z')""")
        db.execute("UPDATE file_rag_documents SET active_publication='other-pub' WHERE file_id='lex-file'")
    with account_database_access('lex-user'):
        assert store.search('lex-user', 'profile', ['rec-1'], ['迁移']) == []


def test_postgres_http_registration_and_login(tmp_path, postgres_url):
    import httpx
    from fastapi.testclient import TestClient
    from avatar.api.app import create_app
    from avatar.core.config import Settings
    from avatar.models.client import ModelClient
    from tests.support import fake_completion, fake_dns, login, submit, approve, MODEL

    model = ModelClient(httpx.MockTransport(fake_completion), resolver=fake_dns)
    app = create_app(Settings(data_dir=tmp_path, database_url=postgres_url), run_worker=False, model_client=model)
    admin_password = (tmp_path / 'initial-admin.txt').read_text().split('password: ')[1].strip()
    with TestClient(app) as client:
        response = client.post('/api/auth/register', json={
            'username': 'pguser', 'password': 'testpassword123',
            'student_id': '20260001', 'email': 'pguser@example.com', 'phone': '13800000001',
        })
        assert response.status_code == 201, response.text
        login(client, 'pguser', 'testpassword123')
        assert client.get('/api/me').status_code == 200
        assert client.put('/api/me/model-settings', json={'model_config_input': MODEL}).status_code == 200
        submission = submit(client)
        admin = TestClient(app)
        login(admin, 'admin', admin_password)
        assert admin.get('/api/admin/accounts?search=pguser').status_code == 200
        approve(admin, submission)
        response = client.post('/api/conversations', json={'channel': 'assistant', 'title': 'pg test'})
        assert response.status_code == 201, response.text
        cid = response.json()['id']
        assert client.patch('/api/conversations/' + cid, json={'title': 'renamed'}).status_code == 200
        assert client.get('/api/conversations/' + cid + '/skills').status_code == 200
        assert client.get('/api/conversations/' + cid + '/tools').status_code == 200
        assert client.get('/api/conversations/' + cid + '/style-learning').status_code == 200
        response = client.get('/api/conversations?channel=assistant&personal=true')
        assert response.status_code == 200, response.text
        response = client.post('/api/chat/generations', json={
            'conversation_id': cid, 'channel': 'assistant', 'personal': True,
            'message': 'hello', 'request_id': 'pg-request',
        })
        assert response.status_code == 202, response.text
        assert client.get('/api/chat/pending', params={'conversation_id': cid}).status_code == 200
        from avatar.conversation.jobs.store import GenerationStore
        from avatar.conversation.jobs.pipeline import generation_scope
        from avatar.conversation.schemas import ChatRequest
        user = client.get('/api/auth/me').json()['user']
        store = GenerationStore(app.state.database)
        job = store.claim()[0]
        body = ChatRequest(conversation_id=cid, channel='assistant', personal=True, message='hello', request_id='pg-request')
        from avatar.core.database_access import account_database_access
        with account_database_access(user['id']), generation_scope(job):
            app.state.chat.save(user, body, {'agent': None}, 'saved response')
        response = client.get('/api/chat', params={'channel': 'assistant', 'personal': True, 'conversation_id': cid})
        assert response.status_code == 200, response.text
        assert any(message['content'] == 'saved response' for message in response.json())
        assert client.post('/api/conversations/' + cid + '/clear?channel=assistant&personal=true').status_code == 200
        response = client.post('/api/me/attachments', content=b'postgres smoke', headers={'X-Attachment-Filename': 'smoke.txt'})
        assert response.status_code == 201, response.text
        attachment = response.json()['id']
        assert client.get('/api/me/attachments').status_code == 200
        assert client.get('/api/me/attachments/' + attachment).content == b'postgres smoke'
        assert client.delete('/api/me/attachments/' + attachment).status_code == 200
        assert client.get('/api/notifications?search=smoke').status_code == 200
    assert not (tmp_path / 'avatar.sqlite3').exists()

def test_entity_admin_reads_use_configured_store(tmp_path, postgres_url):
    from fastapi.testclient import TestClient
    from avatar.api.app import create_app
    from avatar.core.config import Settings
    from avatar.core.db import now
    from tests.support import current_user_id, login

    settings = Settings(data_dir=tmp_path, database_url=postgres_url, entity_aip_enabled=True)
    app = create_app(settings, run_worker=False)
    password = (tmp_path / 'initial-admin.txt').read_text().split('password: ')[1].strip()
    with TestClient(app) as client:
        login(client, 'admin', password)
        uid = current_user_id(client)
        with app.state.database.connect(write=True) as db:
            db.execute("INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (uid, 'fixture-aic', '{}', '{}', now(), now(), now()))
            db.execute('INSERT INTO avatar_entity_ports(user_id,port) VALUES(?,?)', (uid, settings.entity_aip_port))
        overview = client.get('/api/admin/agents/operations')
        agents = client.get('/api/admin/records/agents')
        assert overview.status_code == agents.status_code == 200
        assert overview.json()['entity_port_pool']['allocated'] == 1
        assert agents.json()['items'][0]['protocol']['endpoint'].endswith(f':{settings.entity_aip_port}/aip/rpc')
    assert not (tmp_path / 'avatar.sqlite3').exists()


def test_postgres_soul_progress_is_monotonic_and_preserves_cancellation(pg_database):
    import asyncio
    from types import SimpleNamespace
    from avatar.knowledge.build_worker import SoulBuildWorker

    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','hash','user',now()),('other','other','hash','user',now())")
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at)
                      VALUES('job','owner','','[]','{}','','running','',now(),now())""")
        assert db.execute("SELECT relkind FROM pg_class WHERE oid='soul_builds'::regclass").fetchone()[0] == 'r'
        db.execute("INSERT INTO active_souls(user_id,build_id) VALUES ('owner','job')")
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.raw.transaction():
            db.execute("INSERT INTO active_souls(user_id,build_id) VALUES ('other','job')")
        with db.raw.transaction(force_rollback=True):
            db.execute("DELETE FROM soul_builds WHERE user_id='owner' AND id='job'")
            assert not db.execute("SELECT 1 FROM active_souls WHERE user_id='owner'").fetchone()
    service = SimpleNamespace(database=pg_database)
    for percent in (75, 10):
        SoulBuildWorker.progress(service, 'job', percent, 'work')
    with pg_database.connect(write=True) as db:
        assert db.execute("SELECT progress FROM soul_builds WHERE id='job'").fetchone()[0] == 75
        db.execute("UPDATE soul_builds SET status='canceled' WHERE id='job'")
    with pytest.raises(asyncio.CancelledError):
        SoulBuildWorker.progress(service, 'job', 100, 'late')


def test_rag_catalog_reads_are_bounded_and_recheck_permissions(pg_database, monkeypatch):
    import asyncio
    from avatar.core.db_session import PostgresSession
    from types import SimpleNamespace
    from fastapi import HTTPException
    from avatar.rag.service import MaterialRag
    from avatar.rag.indexing.service import revision

    with pg_database.connect(write=True) as db:
        db.executemany("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'hash','user',now())",
                       [('owner','owner'), ('peer','peer')])
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,is_published)
                      VALUES('owner','aic','','{}',now(),now(),now(),true)""")
        db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
                      VALUES('parent','peer','avatar','aic','peer','web','',now(),now())""")
        db.execute("INSERT INTO material_folders(user_id,path,caption) VALUES('owner','folder','context')")

    queries = []
    def counted(method):
        def query(session, spec, params=()):
            queries.append(spec.name)
            return method(session, spec, params)
        return query

    monkeypatch.setattr(PostgresSession, 'query_one', counted(PostgresSession.query_one))
    monkeypatch.setattr(PostgresSession, 'query_all', counted(PostgresSession.query_all))
    rag = object.__new__(MaterialRag)
    rag.database = pg_database
    selected = []
    scope = ('owner','aic',{'id':'child','parent_id':'parent'},selected,False)
    count = 0
    for size in (1, 100, 500):
        with pg_database.connect(write=True) as db:
            db.executemany("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,extraction_status,created_at,visibility,saved_at,relative_path)
                              VALUES(?,'owner','note.txt','text/plain',1,'hash','ready',now(),'public','2026-01-01','folder/note.txt')""",
                           [(f'profile-{i}',) for i in range(count, size)])
            db.executemany("""INSERT INTO chat_files(id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at)
                              VALUES(?,'peer','parent','chat.txt','text/plain',1,'ready',now())""",
                           [(f'chat-{i}',) for i in range(count, size)])
        selected.extend({'id':f'chat-{i}', 'user_id':'peer'} for i in range(count, size))
        count = size
        queries.clear()
        rows = rag.documents(*scope)
        assert len(rows) == size * 2
        assert rows[0]['folder_descriptions'] == [{'path':'folder','description':'context'}]
        assert [r['id'] for r in rows if r['source']=='chat'] == [item['id'] for item in selected]
        assert len(queries) <= 4, (size, len(queries))

        proof = {'scope':scope, 'revisions':[((r['source'], r['id']), revision(r)) for r in rows]}
        queries.clear()
        rag.validate(({'_rag_access':proof},))
        assert len(queries) <= 4, (size, len(queries))

    def check_invalid():
        with pytest.raises(HTTPException) as error:
            rag.validate(({'_rag_access':proof},))
        assert error.value.status_code == 409

    with pg_database.connect(write=True) as db:
        db.execute("UPDATE material_folders SET caption='changed' WHERE user_id='owner'")
    check_invalid()
    with pg_database.connect(write=True) as db:
        db.execute("UPDATE material_folders SET caption='context' WHERE user_id='owner'")
        db.execute("UPDATE attachments SET visibility='private' WHERE id='profile-0'")
    check_invalid()
    with pg_database.connect(write=True) as db:
        db.execute("UPDATE attachments SET visibility='public' WHERE id='profile-0'")
        db.execute("UPDATE chat_files SET expires_at='2000-01-01' WHERE id='chat-0'")
    check_invalid()
    with pg_database.connect(write=True) as db:
        db.execute("UPDATE chat_files SET expires_at=NULL,referenced=false WHERE id='chat-0'")
    check_invalid()
    selected[1]['user_id'] = 'owner'
    monkeypatch.setattr('avatar.core.execution.authorization', lambda: {'materials':['profile-0'], 'files':['chat-0','chat-1','chat-2']})
    rows = rag.documents(*scope)
    assert [r['id'] for r in rows] == ['profile-0', 'chat-2']

    async def stream_with_revocation(*, final_event):
        delivered = asyncio.Event()
        async def model_stream(*args):
            yield {'type':'delta', 'text':'first'}
            await asyncio.wait_for(delivered.wait(), 3)
            if not final_event:
                yield {'type':'delta', 'text':'revoked'}

        rag.chat = SimpleNamespace(model_client=SimpleNamespace(stream=model_stream))
        proof['revisions'] = [((r['source'], r['id']), revision(r)) for r in rows]
        config = {'_rag_access':proof, '_material_sources':[{'filename':'chat.txt','type':'RAG'}]}
        texts = []
        with pytest.raises(HTTPException) as error:
            async for event in rag.stream((config, '', '', []), 'question'):
                texts.append(event['text'])
                with pg_database.connect(write=True) as db:
                    db.execute("UPDATE chat_files SET referenced=false WHERE id='chat-2'")
                delivered.set()
        assert error.value.status_code == 409
        assert texts == ['first']

    asyncio.run(stream_with_revocation(final_event=False))
    with pg_database.connect(write=True) as db:
        db.execute("UPDATE chat_files SET referenced=true WHERE id='chat-2'")
    asyncio.run(stream_with_revocation(final_event=True))


def test_system_runtime_rules_receipts_and_scope(pg_database):
    import asyncio
    from wit.acps.aip import AipContext
    from wit.acps.aip.direct import DirectRpcError
    from wit_acps_task_runtime.authorization import AipAuthorization
    from unittest.mock import AsyncMock
    from avatar.core.db import now
    from avatar.protocols.identity.system import build_system_acs
    from avatar.protocols.tasks.store import SystemTaskStore

    service = SystemManagementService(pg_database, 'https://example.invalid')
    acs = build_system_acs('https://example.invalid', 'https://example.invalid:10000/aip/rpc')
    directory = SimpleNamespace(select=AsyncMock(return_value=SimpleNamespace(
        aic='system', material=SimpleNamespace(acs=acs))))
    context = AipContext('system', 'peer')
    command = {'type': 'task-command', 'senderRole': 'leader', 'sentAt': now(),
               'senderId': 'peer', 'command': 'start', 'taskId': 'rules', 'id': 'first',
               'commandParams': {'skillId': 'avatar.manager.settings'},
               'dataItems': [{'type': 'text', 'text': '在哪配置模型？'}]}

    async def check():
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AipAuthorization(directory=directory), repository=SystemManagementRepository(service.database, 'system'))
        await runtime.open()
        try:
            replies = await asyncio.gather(*(runtime.execute(command, context) for _ in range(8)))
            assert all(reply == replies[0] for reply in replies)
            assert replies[0]['status']['state'] == 'accepted'
            await asyncio.gather(*runtime.workers.values())
            get = {**command, 'id': 'get', 'command': 'get'}
            result = await runtime.execute(get, context)
            assert result['status']['state'] == 'awaiting-completion'
            assert result['products'][0]['dataItems'][1]['data']['links']['模型配置'].endswith('/models')
            for update, caller, code in (
                ({'taskId': 'different'}, context, -32602),
                ({'dataItems': [{'type': 'text', 'text': '修改载荷'}]}, context, -32602),
                ({'id': 'unknown-skill', 'commandParams': {'skillId': 'missing'}}, context, -32012),
                ({'id': 'change', 'command': 'continue', 'commandParams': {'skillId': 'avatar.manager.profile'}}, context, -32009),
                ({'id': 'session', 'command': 'get', 'sessionId': 'other', 'commandParams': {}}, context, -32001),
                ({'id': 'peer', 'senderId': 'other', 'command': 'get', 'commandParams': {}}, AipContext('system', 'other'), -32001),
            ):
                with pytest.raises(DirectRpcError) as error:
                    await runtime.execute({**command, **update}, caller)
                assert error.value.error['code'] == code
            continuation = {**command, 'id':'next-rule', 'command':'continue'}
            await runtime.execute(continuation, context)
            await asyncio.gather(*runtime.workers.values())
            history = await runtime.execute({**get, 'commandParams':{
                'skillId':'avatar.manager.settings','includeStatusHistory':True}}, context)
            assert [state['state'] for state in history['statusHistory']] == [
                'accepted','working','awaiting-completion','working','awaiting-completion']
            complete = {**get, 'id': 'complete', 'command': 'complete'}
            closed = await runtime.execute(complete, context)
            assert closed['status']['state'] == 'completed'
            assert await runtime.execute(complete, context) == closed
            late = {**closed, 'status':{'state':'failed'}, '_active':'next-rule'}
            runtime._write_turn(('system','peer','','','rules'), late, 'failed')
            assert (await runtime.execute(get, context))['status']['state'] == 'completed'
            with pg_database.connect() as db:
                assert db.execute("SELECT pending_outcome FROM system_management_receipts WHERE command_id='next-rule'").fetchone()[0] is None

            bad = {**command, 'id': 'invalid', 'taskId': 'invalid', 'dataItems': []}
            await runtime.execute(bad, context)
            await asyncio.gather(*runtime.workers.values())
            assert (await runtime.execute({**get, 'taskId': 'invalid'}, context))['status']['state'] == 'rejected'
            with pg_database.connect(write=True) as db:
                assert db.execute('SELECT count(*) FROM system_management_tasks').fetchone()[0] == 2
                assert db.execute('SELECT count(*) FROM system_management_receipts').fetchone()[0] == 4
                db.execute("UPDATE system_management_tasks SET finished_at=CURRENT_TIMESTAMP-INTERVAL '31 days' WHERE task_id='rules'")
            await runtime.maintain()
            with pg_database.connect() as db:
                assert db.execute('SELECT count(*) FROM system_management_receipts').fetchone()[0] == 1
            stale = {**command, 'sentAt': '2000-01-01T00:00:00Z'}
            with pytest.raises(DirectRpcError) as error:
                await runtime.execute(stale, context)
            assert error.value.error['code'] == -32001
        finally:
            await runtime.close()

    asyncio.run(check())


def test_system_recovers_legacy_pg_tasks_and_session_alias(pg_database):
    import asyncio
    from unittest.mock import AsyncMock
    from wit.acps.aip import AipContext
    from wit.acps.aip.direct import DirectRpcError
    from avatar.core.db import now
    from avatar.protocols.tasks.store import SystemTaskStore

    service = SystemManagementService(pg_database, 'https://example.invalid')
    context = AipContext('system', 'peer')
    command = {'type': 'task-command', 'id': 'old', 'sentAt': now(), 'taskId': 'old-task',
               'senderRole': 'leader', 'senderId': 'peer', 'command': 'start',
               'dataItems': [{'type': 'text', 'text': '怎么配置模型？'}]}
    with pg_database.connect(write=True) as db:
        for task, state in [('old-task', 'awaiting-completion'), ('crash', 'working')]:
            document = {'id': task, 'type': 'task-result', 'senderId': 'system', 'senderRole': 'partner',
                        'sentAt': now(), 'sessionId': 'assigned', 'taskId': task, 'products': [],
                        'status': {'state': state, 'stateChangedAt': now()},
                        '_history': [{'role': 'user', 'content': '旧问题'}, {'role': 'assistant', 'content': '旧答复'}]}
            db.execute("""INSERT INTO system_management_tasks(local_aic,peer_aic,group_id,session_key,session_id,
                task_id,command_id,document,deadline,state)
                VALUES('system','peer','','','assigned',?,?,?,to_timestamp(4102444800),?)""",
                       (task, 'old' if task == 'old-task' else 'interrupted', json.dumps(document), state))

    async def check():
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
        await runtime.open()
        try:
            with pytest.raises(DirectRpcError) as conflict:
                await runtime.execute(command, context)
            assert conflict.value.error['code'] == -32602
            get = {**command, 'id': 'get', 'command': 'get', 'sessionId': 'assigned'}
            assert (await runtime.execute(get, context))['status']['state'] == 'awaiting-completion'
            pending = await runtime.execute({**get, 'id': 'new', 'command': 'continue'}, context)
            assert pending['status']['state'] == 'working'
            await asyncio.gather(*runtime.workers.values())
            reply = await runtime.execute(get, context)
            assert reply['products'] and '_history' not in reply
            crash = await runtime.execute({**get, 'taskId': 'crash'}, context)
            assert crash['status']['state'] == 'failed'
            assert any(call.args[-1] == 'interrupted' for call in audit.await_args_list)
            with pg_database.connect() as db:
                assert db.execute('SELECT count(*) FROM system_management_continuations').fetchone()[0] == 1
        finally:
            await runtime.close()

    asyncio.run(check())


def test_system_task_runtime_recovers_interrupted_process(pg_database, tmp_path):
    import asyncio
    import subprocess
    import sys
    from textwrap import dedent
    from unittest.mock import AsyncMock
    from wit.acps.aip import AipContext
    from avatar.core.db import now
    from avatar.protocols.tasks.store import SystemTaskStore

    command = {'type': 'task-command', 'id': 'aborted-turn', 'sentAt': now(), 'taskId': 'aborted',
               'senderRole': 'leader', 'senderId': 'peer', 'command': 'start',
               'dataItems': [{'type': 'text', 'text': '如何申请？'}]}
    child = dedent("""
        import asyncio, json, os, sys
        from unittest.mock import AsyncMock
        from wit.acps.aip import AipContext
        from avatar.core.db import Database
        from avatar.protocols.tasks.management import SystemManagementService
        from avatar.protocols.tasks.store import SystemTaskStore
        from avatar.runtime.ops_repository import SystemManagementRepository
        from pathlib import Path

        async def main():
            dsn, directory, command = json.load(sys.stdin)
            service = SystemManagementService(Database(Path(directory), dsn), 'https://example.invalid')
            service.model = lambda: {'model': 'interrupted'}
            async def abort(*_):
                os._exit(17)
            service.answer = abort
            runtime = SystemTaskStore(service, 'system', AsyncMock(), AsyncMock(),
                                      repository=SystemManagementRepository(service.database, 'system'))
            await runtime.open()
            await runtime.execute(command, AipContext('system', 'peer'))
            await asyncio.gather(*runtime.workers.values())

        asyncio.run(main())
    """)
    process = subprocess.run([sys.executable, '-c', child], text=True, capture_output=True, timeout=20,
                             input=json.dumps([pg_database.pool.conninfo, str(tmp_path), command]))
    assert process.returncode == 17, process.stderr
    with pg_database.connect() as db:
        assert json.loads(db.execute('SELECT document FROM system_management_tasks').fetchone()[0])['status']['state'] == 'working'

    async def check():
        service = SystemManagementService(pg_database, 'https://example.invalid')
        retry = SystemTaskStore(service, 'system', AsyncMock(side_effect=OSError('audit unavailable')), AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
        with pytest.raises(OSError):
            await retry.open()
        with pg_database.connect() as db:
            assert db.execute('SELECT pending_outcome FROM system_management_receipts').fetchone()[0] == 'interrupted'
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
        await runtime.open()
        try:
            query = {**command, 'id': 'after-restart', 'command': 'get'}
            recovered = await runtime.execute(query, AipContext('system', 'peer'))
            assert recovered['status']['state'] == 'failed' and not recovered['products']
            audit.assert_awaited_once_with(command, AipContext('system', 'peer'), 'outcome', 'interrupted')
            blocked = SystemTaskStore(service, 'system', AsyncMock(), AsyncMock(), repository=SystemManagementRepository(service.database, 'system'))
            with pytest.raises(RuntimeError, match='已运行'):
                await blocked.open()
        finally:
            await runtime.close()

    asyncio.run(check())


# The application must reject missing PostgreSQL before touching identity files

def test_explicit_settings_require_postgres_before_migrating_identities(tmp_path, monkeypatch):
    from avatar.api.app import create_app
    from avatar.core.config import Settings
    from avatar.protocols.identity import document

    monkeypatch.setattr(document, 'migrate_identity_document', lambda _: pytest.fail('identity write before validating DSN'))
    with pytest.raises(ValueError, match='PostgreSQL'):
        create_app(Settings(data_dir=tmp_path, database_url=''), run_worker=False)


# postgres migration

# sqlite snapshot


def test_postgres_upgrade_preserves_original_skill(pg_database):
    import asyncio
    from unittest.mock import AsyncMock

    import pytest
    from wit.acps.aip.direct import DirectRpcError

    from avatar.protocols.tasks.management import SystemManagementService
    from avatar.protocols.tasks.store import SystemTaskStore
    from avatar.core.db import now
    from wit.acps.aip import AipContext

    wire = AipContext('system', 'peer')
    skill = 'avatar.manager.settings'
    start = dict(id='first', command='start', taskId='skills', sessionId='s', senderId='peer',
                 sentAt=now(), commandParams={'skillId':skill})
    document = dict(id='product', taskId='skills', sessionId='s', senderId='system', sentAt=now(),
                    status={'state':'awaiting-completion'}, commandHistory=[start], products=[])
    with pg_database.connect(write=True) as db:
        db.execute("""INSERT INTO system_management_tasks(local_aic,peer_aic,group_id,session_key,
            session_id,task_id,command_id,document,state,kind,updated_at)
            VALUES('system','peer','','s','s','skills','first',?,'awaiting-completion','avatar.manager.settings',CURRENT_TIMESTAMP)""",
                   (json.dumps(document),))
    async def check():
        audit, authorization = AsyncMock(), AsyncMock()
        runtime = SystemTaskStore(SystemManagementService(pg_database, 'https://example.invalid'),
                                  'system', audit, authorization, repository=SystemManagementRepository(pg_database, 'system'))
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


def test_native_rls_restricts_runtime_transactions_and_shared_reads(postgres_url, monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from hashlib import sha256
    from time import time
    from uuid import uuid4

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt

    from avatar.accounts.repository import AccountRepository
    from avatar.api.admin_routes import router as records_router
    from avatar.api.town_routes import router as town_router
    from avatar.protocols.tasks.visitor_authorization import PublicVisitorAuthorization
    from avatar.contracts.db import AccountScope, PairAccountScope, PublicReadScope, ServiceScope, StatementSpec
    from avatar.conversation.message_repository import insert_message
    from avatar.core.config import Settings
    from avatar.core.database_access import account_database_access
    from avatar.core.db_session import PostgresSession
    from avatar.core.postgres import PostgresDatabase, set_database_user
    from avatar.knowledge.everos_repository import EverOSScope, archive_blob, load_blob, queue_upsert
    from avatar.models.usage import insert_usage
    from avatar.runtime.domain_schema import install_domain_schema
    from avatar.runtime.schema import verify_schema
    from avatar.runtime import schema_access
    from avatar.runtime.schema_access import install_target_security

    suffix = uuid4().hex
    runtime, service = 'runtime_' + suffix, 'service_' + suffix
    options = conninfo_to_dict(postgres_url)
    stamp = datetime.now(timezone.utc)
    marker = 'native-role-fixture'

    def query(statement, *, prepare=False):
        return StatementSpec('native_role_check', statement, prepare=prepare)

    with psycopg.connect(postgres_url, autocommit=True) as admin:
        if not admin.execute('SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
            pytest.skip('requires an isolated PostgreSQL test administrator')
        try:
            with admin.transaction():
                for role in (runtime, service):
                    admin.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}')
                                  .format(sql.Identifier(role), sql.Literal(suffix)))
                install_domain_schema(admin)
                admin.execute("""INSERT INTO users(id,username,password,role,created_at,person_type,teacher_id)
                    VALUES ('rls-a','a','fixture','user',%s,'student',NULL),
                           ('rls-b','b','fixture','user',%s,'student',NULL),
                           ('rls-c','c','fixture','admin',%s,'teacher','RECORD-TEACHER')""", (stamp, stamp, stamp))
                admin.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,
                    created_at,updated_at,identity_status,public_summary_json,is_published,avatar_name,account_status)
                    VALUES ('rls-a','public-identity','private certificate','{"email":"private@example.test"}',
                            %s,%s,%s,'active','{"name":"Public Name"}',true,'Public Name','disabled')""", (stamp, stamp, stamp))
                admin.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,
                    platform,title,created_at,updated_at) VALUES
                    ('a-thread','rls-a','assistant','','rls-a','web','fixture',%s,%s),
                    ('b-thread','rls-b','assistant','','rls-b','web','fixture',%s,%s)""",
                              (stamp, stamp, stamp, stamp))
                admin.execute("""INSERT INTO chat_messages(user_id,conversation_id,channel,role,content,created_at)
                    VALUES ('rls-a','a-thread','assistant','user','private-a',%s),
                           ('rls-b','b-thread','assistant','user','private-b',%s)""", (stamp, stamp))
                admin.execute("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,
                    extraction_status,created_at,visibility,saved_at)
                    VALUES ('public-file','rls-a','public.txt','text/plain',15,'fixture','ready',%s,'public',%s),
                           ('private-file','rls-a','private.txt','text/plain',15,'fixture','ready',%s,'private',NULL)""",
                              (stamp, stamp, stamp))
                admin.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                    VALUES ('review-a','rls-a',%s,'{}','approved',%s),
                           ('review-b','rls-b',%s,'{}','approved',%s)""", (stamp, stamp, stamp, stamp))
                admin.execute("""INSERT INTO avatar_identity_jobs(id,user_id,actor,action,expected_aic,
                    status,created_at,updated_at) VALUES ('record-job','rls-a','c','renew','public-identity',
                    'failed',%s,%s)""", (stamp, stamp))
                admin.execute("""INSERT INTO account_oidc_identities(issuer,subject,user_id)
                    VALUES ('https://town-oidc.example.test','fixture-primary','rls-a'),
                           ('https://town-oidc.example.test','fixture-no-avatar','rls-c')""")
                admin.execute("""INSERT INTO account_oidc_links(issuer,subject,user_id,evidence)
                    VALUES ('https://town-oidc.example.test','fixture-linked','rls-a','{}')""")
                call_id, = admin.execute("""INSERT INTO model_calls(user_id,provider,model,usage,created_at)
                    VALUES ('__system__','system','fixture','{}',%s) RETURNING id""", (stamp,)).fetchone()
                admin.execute("""INSERT INTO audit_events(user_id,actor,action,detail,created_at)
                    VALUES ('__system__','system','system audit','private',%s),
                           ('rls-a','a','personal audit','private',%s)""", (stamp, stamp))
                sessions = (
                    (sha256('record-admin-fixture'.encode()).hexdigest(), 'rls-c'),
                    (sha256('record-user-fixture'.encode()).hexdigest(), 'rls-a'),
                )
                for token, owner in sessions:
                    admin.execute("""INSERT INTO account_sessions(token,user_id,csrf,expires_at)
                        VALUES (%s,%s,'csrf',%s)""", (token, owner, stamp + timedelta(minutes=20)))
                install_target_security(admin, runtime, service)

            for table in ('system_settings','platform_model_defaults','soul_question_categories','soul_questions',
                          'avatar_dispatch_events','system_management_tasks','system_management_receipts',
                          'system_management_continuations','ops_metric_minutes','protocol_message_versions'):
                assert admin.execute("SELECT has_table_privilege(%s,%s,'INSERT,UPDATE,DELETE')",
                                     (runtime, table)).fetchone() == (False,)
                assert admin.execute("SELECT has_table_privilege(%s,%s,'INSERT,UPDATE,DELETE')",
                                     (service, table)).fetchone() == (True,)

            monkeypatch.setenv('AVATAR_PG_POOL_MIN', '1')
            monkeypatch.setenv('AVATAR_PG_POOL_MAX', '1')
            runtime_dsn = make_conninfo(**{**options, 'user': runtime, 'password': suffix})
            service_dsn = make_conninfo(**{**options, 'user': service, 'password': suffix})
            with closing(PostgresDatabase(runtime_dsn, service_url=service_dsn, verify_schema=verify_schema)) as database:
                database.initialize()
                owner_a, owner_b = EverOSScope('rls-a','e' * 24), EverOSScope('rls-b','e' * 24)
                with account_database_access('rls-a'), database.write(AccountScope('rls-a')) as db:
                    pid = db.query_one(query('SELECT pg_backend_pid() AS pid'))['pid']
                    assert db.query_one(query('SHOW constraint_exclusion')) == {'constraint_exclusion': 'partition'}
                    assert db.query_one(query('SHOW enable_partition_pruning')) == {'enable_partition_pruning': 'on'}
                    actor = AccountRepository.actor(db, 'rls-a')
                    assert actor['id'] == 'rls-a' and actor['account_status'] == 'active'
                    assert 'email' not in actor and 'phone' not in actor
                    assert AccountRepository.actor(db, 'rls-b') is None
                    assert db.query_all(query('SELECT id FROM profile_submissions')) == [{'id': 'review-a'}]
                    assert db.execute(query("UPDATE profile_submissions SET snapshot='{}' WHERE id='review-b'")) == 0
                    assert db.query_all(query('SELECT content FROM chat_messages')) == [{'content': 'private-a'}]
                    assert db.query_one(query('SELECT certificate FROM avatars')) == {'certificate': 'private certificate'}
                    assert db.query_all(query('SELECT action FROM audit_events')) == [{'action': 'personal audit'}]
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                        insert_message(db, 'rls-b', conversation_id='b-thread', channel='assistant', role='user',
                                       content='forged', created_at=stamp)
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                        db.execute(query("""INSERT INTO account_sessions(token,user_id,csrf,expires_at)
                            VALUES ('forged','rls-a','csrf',NOW())"""))
                    assert db.query_all(query('SELECT subject FROM account_oidc_identities')) == [{'subject': 'fixture-primary'}]
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                        db.query_one(query("SELECT password FROM users WHERE id='rls-a'"))
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                        db.execute(query("UPDATE users SET role='admin' WHERE id='rls-a'"))
                    entries = [{'md_path': 'learning/fixture.md', 'kind': 'episode', 'mtime': 1}]
                    assert queue_upsert(db, owner_a, 'learning', entries) == 1
                    assert queue_upsert(db, owner_a, 'learning', entries) == 0
                    archive_blob(db, owner_a, 'synthetic', marker, b'fixture', 'application/octet-stream')
                    assert load_blob(db, owner_a, 'synthetic', marker)['payload'] == b'fixture'

                with account_database_access('rls-a'), database.write(AccountScope('rls-a')) as db:
                    for caller in ('visitor:anon-fixture', 'visitor:oidc-fixture', 'public-identity', 'rls-a'):
                        insert_usage(db, 'rls-a', 'fixture', 'answer', '{}', stamp, caller_id=caller,
                                     caller_user_id='rls-a' if caller == 'rls-a' else None)
                    for caller, local_caller in (('public-identity', 'rls-b'), ('', None), (None, None)):
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                            insert_usage(db, 'rls-a', 'fixture', 'answer', '{}', stamp, caller_id=caller,
                                         caller_user_id=local_caller)
                    for statement in ("UPDATE model_calls SET model='forged'", 'DELETE FROM model_calls'):
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                            db.execute(query(statement))

                with account_database_access('rls-b'), database.write(PairAccountScope('rls-b', 'rls-a')) as db:
                    insert_usage(db, 'rls-a', 'fixture', 'answer', '{}', stamp, caller_id='rls-b', caller_user_id='rls-b')
                    assert db.query_all(query('SELECT caller_id FROM model_calls')) == []
                    for owner, caller, local_caller in (
                        ('rls-a', 'visitor:forged', None), ('rls-a', 'rls-a', None),
                        ('rls-a', 'rls-b', 'rls-a'), ('__system__', 'rls-b', 'rls-b'),
                    ):
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                            insert_usage(db, owner, 'fixture', 'answer', '{}', stamp, caller_id=caller,
                                         caller_user_id=local_caller)

                with account_database_access('rls-a'), database.read(AccountScope('rls-a')) as db:
                    assert [row['caller_id'] for row in db.query_all(query(
                        'SELECT caller_id FROM model_calls ORDER BY id'
                    ))] == ['visitor:anon-fixture', 'visitor:oidc-fixture', 'public-identity', 'rls-a', 'rls-b']
                with database.read(PublicReadScope()) as db:
                    assert db.query_all(query('SELECT caller_id FROM model_calls')) == []
                with pytest.raises(ValueError, match='Public scope cannot write'), database.write(PublicReadScope()):
                    pytest.fail('public write transaction opened')
                with pytest.raises(psycopg.errors.InsufficientPrivilege), database.pool.connection() as raw:
                    set_database_user(raw, None)
                    insert_usage(PostgresSession(raw), 'rls-a', 'fixture', 'answer', '{}', stamp,
                                 caller_id='rls-a', caller_user_id='rls-a')

                with account_database_access('rls-a'), database.read(ServiceScope('Read service identity')) as db:
                    assert db.query_one(query("SELECT current_setting('avatar.user_id') AS account")) == {'account': ''}

                for statement, reason in (
                    ('ALTER POLICY avatar_runtime_insert ON model_calls WITH CHECK (false)', 'catalog fingerprint'),
                    ('ALTER FUNCTION avatar_admin_approved_profile(text) COST 123', 'catalog fingerprint'),
                    ('GRANT SELECT (password) ON users TO {}', 'column privileges'),
                    ('REVOKE UPDATE (student_id) ON users FROM {}', 'column privileges'),
                    ('GRANT EXECUTE ON FUNCTION avatar_admin_approved_profile(text) TO {}', 'routine privileges'),
                ):
                    with pytest.raises(ValueError, match=reason), admin.transaction(force_rollback=True):
                        admin.execute(sql.SQL(statement).format(sql.Identifier(runtime)) if '{}' in statement else statement)
                        verify_schema(admin, runtime, service)

                with monkeypatch.context() as changed:
                    changed.setattr(schema_access, '_ACCESS', tuple(
                        replace(item, insert_check='false') if item.name == 'model_calls' else item
                        for item in schema_access._ACCESS
                    ))
                    with pytest.raises(ValueError, match='declaration fingerprint'):
                        database.initialize()

                admin.execute("UPDATE avatar_rls_configuration SET declaration_fingerprint=NULL")
                with pytest.raises(ValueError, match='declaration fingerprint'):
                    database.initialize()
                with admin.transaction():
                    install_target_security(admin, runtime, service)
                database.initialize()

                with pytest.raises(RuntimeError, match='rollback role state'):
                    with account_database_access('rls-b'), database.write(AccountScope('rls-b')) as db:
                        assert db.query_one(query('SELECT pg_backend_pid() AS pid'))['pid'] == pid
                        assert db.query_all(query('SELECT certificate FROM avatars')) == []
                        assert db.query_all(query('SELECT content FROM chat_messages')) == [{'content': 'private-b'}]
                        assert db.query_all(query('SELECT id FROM attachments')) == [{'id': 'public-file'}]
                        assert db.execute(query("DELETE FROM attachments WHERE user_id='rls-a'")) == 0
                        assert db.query_all(query('SELECT subject FROM account_oidc_identities')) == []
                        assert load_blob(db, owner_b, 'synthetic', marker) is None
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.connection.transaction():
                            archive_blob(db, owner_a, 'synthetic', 'forged', b'forged', 'application/octet-stream')
                        insert_message(db, 'rls-b', conversation_id='b-thread', channel='assistant', role='user',
                                       content='rolled back', created_at=stamp)
                        raise RuntimeError('rollback role state')

                with database.read(PublicReadScope()) as db:
                    assert db.query_one(query('SELECT pg_backend_pid() AS pid'))['pid'] == pid
                    assert db.query_all(query('SELECT content FROM chat_messages')) == []
                    assert db.query_all(query('SELECT action FROM audit_events')) == []
                    assert db.query_all(query('SELECT id FROM attachments')) == [{'id': 'public-file'}]
                    identity = db.query_one(query("SELECT profile FROM avatar_public_identity('rls-a',true)"))
                    assert json.loads(identity['profile']) == {'name': 'Public Name'}
                    directory = query("SELECT total FROM avatar_public_directory_page('',0,10)")
                    assert db.query_one(directory) == {'total': 1}
                    public_catalog = db.query_all(query('SELECT * FROM avatar_public_directory_catalog(false)'))
                    assert len(public_catalog) == 1
                    assert 'user_id' not in public_catalog[0]
                    assert public_catalog[0]['gender'] is None
                    assert public_catalog[0]['teacher_team'] is None
                    assert db.query_all(query('SELECT * FROM avatar_public_directory_catalog(true)')) == []
                admin.execute("UPDATE users SET account_status='disabled' WHERE id='rls-a'")
                try:
                    with database.read(PublicReadScope()) as db:
                        assert db.query_one(directory) == {'total': 0}
                        assert db.query_one(query(
                            "SELECT account_status FROM avatar_public_identity('rls-a',true)"
                        )) == {'account_status': 'disabled'}
                    with account_database_access('rls-a'), database.write(AccountScope('rls-a')) as db:
                        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.connection.transaction():
                            db.execute(query("UPDATE avatars SET account_status='active' WHERE user_id='rls-a'"))
                    assert admin.execute("SELECT account_status FROM avatars WHERE user_id='rls-a'").fetchone() == ('disabled',)
                finally:
                    admin.execute("UPDATE users SET account_status='active' WHERE id='rls-a'")
                with database.read(PublicReadScope()) as db:
                    assert db.query_one(directory) == {'total': 1}
                with database.read(ServiceScope('Verify service-role scope')) as db:
                    assert db.query_one(query('SELECT session_user AS role')) == {'role': service}
                    assert db.query_all(query('SELECT content FROM chat_messages ORDER BY content')) == [
                        {'content': 'private-a'}, {'content': 'private-b'},
                    ]
                    assert db.query_one(query('SELECT owner_user_id AS user_id FROM model_calls WHERE id=%s'),
                                        (call_id,)) == {'user_id': None}
                    service_catalog = db.query_all(query('SELECT * FROM avatar_public_directory_catalog(true)'))
                    assert len(service_catalog) >= 1 and 'user_id' not in service_catalog[0]

                records_app = FastAPI()
                records_app.include_router(records_router, prefix='/api')
                records_app.state.database = database
                records_app.state.settings = Settings()
                records_app.state.service = SimpleNamespace(database=database)
                admin_headers = {'Cookie': 'avatar_session=record-admin-fixture', 'X-CSRF-Token': 'csrf'}
                user_headers = {'Cookie': 'avatar_session=record-user-fixture', 'X-CSRF-Token': 'csrf'}
                with TestClient(records_app) as client:
                    path = '/api/admin/records/registrations'
                    result = client.get(path, params={'search':'RECORD-TEACHER'}, headers=admin_headers)
                    assert result.status_code == 200, result.text
                    assert [row['teacher_id'] for row in result.json()['items']] == ['RECORD-TEACHER']
                    assert client.get(path, headers=user_headers).status_code == 403
                    path = '/api/admin/records/identity_jobs/delete'
                    selection = {'ids': ['record-job']}
                    assert client.post(path, json=selection, headers=user_headers).status_code == 403
                    result = client.post(path, json=selection, headers=admin_headers)
                    assert result.status_code == 200, result.text
                    assert result.json() == {'deleted': 1}

                issuer = 'https://town-oidc.example.test'
                town = PublicVisitorAuthorization(database, Settings(
                    public_visitor_enabled=True, visitor_oidc_issuer=issuer, visitor_oidc_client_id='town-fixture',
                    visitor_oidc_audiences=('town-api',),
                ))
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
                jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), 'kid': 'fixture'}
                subjects = {}
                def headers(subject):
                    issued = int(time())
                    token = jwt.encode({
                        'iss': issuer, 'sub': subject, 'aud': 'town-api', 'iat': issued,
                        'exp': issued + 300, 'azp': 'town-fixture', 'scope': 'openid',
                    }, key, algorithm='RS256', headers={'kid': 'fixture'})
                    value = 'Bearer ' + token
                    subjects[value] = subject
                    return {'Authorization': value}
                async def discovery():
                    return {'jwks_uri': issuer + '/keys', 'userinfo_endpoint': issuer + '/userinfo'}
                async def provider(method, url, **kwargs):
                    assert method == 'GET'
                    if url == issuer + '/keys':
                        return {'keys': [jwk]}
                    assert url == issuer + '/userinfo' and kwargs['authentication']
                    return {'sub': subjects[kwargs['headers']['Authorization']]}
                monkeypatch.setattr(town.oidc, 'discovery', discovery)
                monkeypatch.setattr(town.oidc, 'request_json', provider)
                app = FastAPI()
                app.include_router(town_router)
                app.state.database = database
                app.state.personal_aip = SimpleNamespace(tasks=SimpleNamespace(public_authorization=town))
                with database.read(PublicReadScope()) as db:
                    assert db.query_one(query('SELECT session_user AS role')) == {'role': runtime}
                    assert db.query_all(query('SELECT subject FROM account_oidc_identities')) == []
                    assert db.query_all(query('SELECT subject FROM account_oidc_links')) == []
                with closing(TestClient(app)) as client:
                    endpoint = '/api/town/me/avatar'
                    with monkeypatch.context() as reject:
                        def forbid_database(*args, **kwargs):
                            pytest.fail('未验签请求不能进入绑定查询')
                        reject.setattr(database, 'read', forbid_database)
                        assert client.get(endpoint).status_code == 401
                        assert client.get(endpoint, headers={'Authorization': 'Bearer malformed-fixture'}).status_code == 401
                    for subject in ('fixture-primary', 'fixture-linked'):
                        response = client.get(endpoint, headers=headers(subject))
                        assert response.status_code == 200
                        assert response.json() == {'avatar_user_id':'rls-a', 'avatar_aic':'public-identity',
                                                   'identity_status':'active'}
                    for subject in ('fixture-no-avatar', 'fixture-unbound'):
                        response = client.get(endpoint, headers=headers(subject))
                        assert response.status_code == 404
                        assert 'public-identity' not in response.text

        finally:
            for role in (runtime, service):
                if admin.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (role,)).fetchone():
                    identifier = sql.Identifier(role)
                    admin.execute(sql.SQL('DROP OWNED BY {}').format(identifier))
                    admin.execute(sql.SQL('DROP ROLE {}').format(identifier))


def test_native_domain_migration_verifies_and_rolls_back(postgres_url):
    from hashlib import sha256
    from uuid import uuid4

    from avatar.runtime.domain_schema import domain_schema_registry
    from avatar.runtime.schema_access import install_target_security, verify_target_security
    from scripts.migrate_domain_storage import migrate

    with psycopg.connect(postgres_url, autocommit=True) as connection:
        schema, = connection.execute('SELECT current_schema()').fetchone()
        runtime, service = ('avatar_migrate_' + uuid4().hex for _ in range(2))
        with connection.transaction(force_rollback=True):
            for role in (runtime, service):
                connection.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(role)))
            connection.execute('CREATE TABLE avatar_schema_version (version bigint PRIMARY KEY)')
            connection.execute('INSERT INTO avatar_schema_version VALUES (1)')
            connection.execute("""CREATE TABLE users (
                id text PRIMARY KEY,username text NOT NULL,password text NOT NULL,role text NOT NULL,
                created_at text NOT NULL
            )""")
            user_id = 'fixture\\\\数据库'
            connection.execute("""INSERT INTO users(id,username,password,role,created_at)
                VALUES(%s,'fixture','private fixture','user','2026-01-01T00:00:00+00:00')""", (user_id,))
            connection.execute("""CREATE TABLE chat_conversations (
                id text PRIMARY KEY,user_id text NOT NULL,channel text NOT NULL,target_aic text NOT NULL,
                caller_id text,platform text NOT NULL,title text NOT NULL,created_at text NOT NULL,updated_at text NOT NULL
            )""")
            connection.execute("""CREATE TABLE model_calls (
                id bigint PRIMARY KEY,user_id text,provider text NOT NULL,model text NOT NULL,usage text NOT NULL,
                created_at text NOT NULL,caller_id text
            )""")
            for index, caller in enumerate((user_id, 'visitor:first'), 1):
                stamp = '2026-01-01T00:00:00+00:00'
                connection.execute("""INSERT INTO chat_conversations VALUES(
                    %s,%s,'assistant','',%s,'web','fixture',%s,%s
                )""", (str(index), user_id, caller, stamp, stamp))
                connection.execute("""INSERT INTO model_calls VALUES(%s,%s,'fixture','fixture','{}',%s,%s)""",
                                   (index, user_id, stamp, caller))
            connection.execute("""CREATE TABLE chat_pending (
                user_id text NOT NULL,conversation_id text NOT NULL,snapshot text NOT NULL,
                updated_at double precision NOT NULL,PRIMARY KEY(user_id,conversation_id)
            )""")
            connection.execute("""INSERT INTO chat_pending VALUES(%s,'1','{"legacy":true}',1.25)""", (user_id,))
            connection.execute("""CREATE TABLE style_learning_settings (
                conversation_id text NOT NULL,user_id text NOT NULL,enabled bigint NOT NULL,
                last_message_id bigint NOT NULL,updated_at text NOT NULL,PRIMARY KEY(user_id,conversation_id)
            )""")
            for conversation_id in ('1', 'missing-conversation'):
                connection.execute("""INSERT INTO style_learning_settings
                    VALUES(%s,%s,1,2,'2026-01-01T00:00:00+00:00')""", (conversation_id, user_id))
            connection.execute("""CREATE TABLE style_learning_runs (
                build_id text PRIMARY KEY,user_id text NOT NULL,mode text NOT NULL,day text NOT NULL,
                sources text NOT NULL,samples text NOT NULL,created_at text NOT NULL
            )""")
            connection.execute("""INSERT INTO style_learning_runs
                VALUES('missing-build',%s,'auto','2026-01-01','[]','[]','2026-01-01T00:00:00+00:00')""", (user_id,))
            registry = domain_schema_registry()
            with connection.transaction(force_rollback=True):
                receipts = migrate(connection, schema, registry, install_target_security,
                                   verify_target_security, runtime, service)
                assert len(receipts) == len(registry.table_names) + 1
                users = next(receipt for receipt in receipts if receipt.relation == 'users')
                assert users.count == 1 and len(users.sha256) == len(users.keys_sha256) == 64
                expected_callers = [(user_id, user_id), ('visitor:first', None)]
                assert connection.execute("""SELECT caller_id,caller_user_id FROM chat_conversations
                    ORDER BY id""").fetchall() == expected_callers
                assert connection.execute("""SELECT caller_id,caller_user_id FROM model_calls
                    ORDER BY id""").fetchall() == expected_callers
                assert connection.execute('SELECT owner_hash FROM users').fetchone() == (
                    sha256(user_id.encode('utf-8')).hexdigest(),
                )
                assert connection.execute("""SELECT conversation_id,snapshot,extract(epoch FROM updated_at)
                    FROM conversation_pending_archive""").fetchone() == ('1', '{"legacy":true}', 1.25)
                assert connection.execute("""SELECT conversation_id,conversation_ref_id,enabled,last_message_id
                    FROM style_learning_settings ORDER BY conversation_id""").fetchall() == [
                        ('1', '1', True, 2), ('missing-conversation', None, True, 2),
                    ]
                assert connection.execute("""SELECT build_id,build_ref_id,mode,day
                    FROM style_learning_runs""").fetchone() == ('missing-build', None, 'auto', '2026-01-01')
                assert not connection.execute("SELECT to_regclass('chat_pending') IS NOT NULL").fetchone()[0]
                assert connection.execute("""SELECT
                    has_table_privilege(%s,'conversation_pending_archive','SELECT'),
                    has_table_privilege(%s,'conversation_pending_archive','SELECT')
                """, (runtime, service)).fetchone() == (False, True)
                assert not connection.execute("""SELECT has_column_privilege(%s,'users','password','SELECT')""",
                                              (runtime,)).fetchone()[0]
                assert not connection.execute("SELECT has_table_privilege(%s,'avatar_account_key_seed','SELECT')",
                                              (service,)).fetchone()[0]
                assert connection.execute("SELECT proconfig FROM pg_proc WHERE oid='enforce_file_message_scope()'::regprocedure").fetchone() == (
                    ['search_path=' + schema + ', pg_temp'],
                )
                assert not migrate(connection, schema, registry, install_target_security,
                                   verify_target_security, runtime, service)
            assert connection.execute('SELECT version FROM avatar_schema_version').fetchall() == [(1,)]
            assert connection.execute('SELECT id FROM users').fetchall() == [(user_id,)]
