"""PostgreSQL 初始化、运行、隔离、协议存储及迁移。"""
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql

from avatar.core.chat_messages import all_user_tables, ensure_user_table, table_identifier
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

def test_schema_initializes_and_rejects_cross_account_owner(postgres_url):
    with psycopg.connect(postgres_url) as conn:
        with conn.transaction():
            install_schema(conn)
            indexes = {row[0] for row in conn.execute("""SELECT indexname FROM pg_indexes
                WHERE schemaname=current_schema() AND tablename='avatar_user_data'""")}
            assert {'aip_active_deadline', 'aip_guest_sent'} <= indexes
            assert indexes.isdisjoint({'avatar_aip_working_deadline', 'avatar_aip_guest_sent_at'})
            conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES ('schema-u','schema-u','x','user','x')")
            conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES ('schema-v','schema-v','x','user','x')")
            ensure_user_table(conn,'schema-u')
            ensure_user_table(conn,'schema-v')
            conn.execute("INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,caption,created_at,relative_path) VALUES ('schema-a','schema-u','x','x',1,'x','x','x','x','x')")
            with pytest.raises(psycopg.IntegrityError):
                with conn.transaction():
                    conn.execute("UPDATE knowledge_assets SET user_id='schema-v' WHERE id='schema-a'")


def test_existing_account_stays_out_of_first_run_on_upgrade(postgres_url):
    with psycopg.connect(postgres_url) as conn:
        with patch('avatar.core.postgres_schema.migrate_auth_records'):
            install_schema(conn)
            conn.execute("ALTER TABLE users DROP COLUMN onboarding_stage")
            conn.execute("INSERT INTO users(id,username,password,role,created_at) VALUES ('legacy','legacy','x','user','x')")
            conn.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                VALUES ('legacy-review','legacy','x','{"kept":true}','approved','x'),
                       ('system-review',NULL,'x','{}','pending','x')""")
            conn.execute("""INSERT INTO provision_jobs(id,submission_id,status,updated_at)
                VALUES ('legacy-job','legacy-review','queued','x')""")
        install_schema(conn)
        install_schema(conn)
        assert conn.execute("SELECT onboarding_stage FROM users WHERE id='legacy'").fetchone() == ('done',)
        assert conn.execute("SELECT relkind FROM pg_class WHERE oid='profile_submissions'::regclass").fetchone() == ('v',)
        assert conn.execute("""SELECT id,user_id,snapshot::jsonb FROM profile_submissions ORDER BY id""").fetchall() == [
            ('legacy-review','legacy',{'kept': True}), ('system-review',None,{})]
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute("DELETE FROM profile_submissions WHERE id='legacy-review'")


def seed_legacy_chat_messages(conn):
    with (patch('avatar.core.postgres_schema.migrate_private_records'),
          patch('avatar.core.postgres_schema.migrate_account_records'),
          patch('avatar.core.postgres_schema.migrate_identity_records'),
          patch('avatar.core.postgres_schema.migrate_wire_records'),
          patch('avatar.core.postgres_schema.migrate_auth_records'),
          patch('avatar.core.postgres_schema.install_shared_sources')):
        install_schema(conn)
    conn.execute("DELETE FROM data_migrations WHERE name='user-chat-message-tables-v1'")
    conn.execute("""CREATE TABLE chat_messages (
        id BIGINT PRIMARY KEY DEFAULT nextval('chat_messages_id_seq'), user_id TEXT REFERENCES users(id),
        channel TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
        profile_modified_at TEXT NOT NULL DEFAULT '', conversation_id TEXT REFERENCES chat_conversations(id),
        responder_aic TEXT, responder_name TEXT, tool_events TEXT NOT NULL DEFAULT '[]',
        used_skills TEXT NOT NULL DEFAULT '[]', task_event TEXT NOT NULL DEFAULT '{}')""")
    conn.execute("ALTER SEQUENCE chat_messages_id_seq OWNED BY chat_messages.id")
    conn.execute("DROP INDEX agent_intents_message, agent_task_memories_source_message")
    for table, column, trigger, action in (
        ('chat_file_usages', 'message_id', 'chat_file_usage_owner', 'CASCADE'),
        ('chat_message_materials', 'message_id', 'chat_message_material_owner', 'CASCADE'),
        ('chat_files', 'generated_message_id', 'chat_output_owner', 'SET NULL'),
        ('agent_intents', 'message_id', 'agent_intent_message_owner', 'SET NULL'),
        ('agent_task_memories', 'source_message_id', 'task_memory_message_owner', 'SET NULL'),
    ):
        conn.execute(f"ALTER TABLE {table} ADD CONSTRAINT legacy_ref FOREIGN KEY({column}) "
                     f"REFERENCES chat_messages(id) ON DELETE {action}, DISABLE TRIGGER {trigger}")

    conn.execute("""INSERT INTO users(id,username,password,role,created_at)
        VALUES ('a','a','x','user','x'), ('b','b','x','user','x'), ('empty','empty','x','user','x')""")
    conn.execute("""INSERT INTO chat_conversations(
        id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at,parent_id)
        VALUES ('a-root','a','assistant','','a','web','x','x','x',NULL),
            ('a-child','a','assistant','','a','web','x','x','x','a-root'),
            ('b-root','b','assistant','','b','web','x','x','x',NULL)""")
    conn.execute("""INSERT INTO chat_messages(id,user_id,channel,role,content,created_at,conversation_id,tool_events)
        VALUES (100,NULL,'assistant','user','question','x','a-child','[]'),
            (200,'a','assistant','assistant','answer','x','a-child','[1]'),
            (300,'b','assistant','assistant','other','x','b-root','[]')""")
    conn.execute("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,extraction_status,created_at)
        VALUES ('material','a','x','x',0,'x','x','x')""")
    conn.execute("""INSERT INTO chat_files(
        id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at,generated_message_id)
        VALUES ('file','a','a-root','x','x',0,'x','x',200)""")
    conn.execute("INSERT INTO chat_file_usages VALUES (100,'file')")
    conn.execute("INSERT INTO chat_message_materials(message_id,attachment_id,position) VALUES (200,'material',2)")
    conn.execute("""INSERT INTO agent_intents(id,user_id,conversation_id,document,created_at,message_id)
        VALUES ('intent','a','a-child','{}','x',200)""")
    conn.execute("""INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,created_at,updated_at)
        VALUES ('session','a','b','a','x','x')""")
    conn.execute("""INSERT INTO agent_task_memories(user_id,session_id,task_id,content,created_at,source_message_id)
        VALUES ('a','session','task','memory','x',200)""")


@pytest.mark.parametrize('legacy_sequence', [10, 1000])
def test_legacy_chat_messages_migrate_with_references(postgres_url, legacy_sequence):
    with psycopg.connect(postgres_url) as conn:
        seed_legacy_chat_messages(conn)
        conn.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES ('a','current-a','{}','{}','x','x','x')""")
        conn.execute("""INSERT INTO avatar_identity_changes(user_id,old_aic,new_aic,created_at)
            VALUES ('a','legacy-a','current-a','x')""")
        conn.execute("""INSERT INTO agent_wire_results VALUES
            ('legacy-command','legacy-a','external-peer','session','task','completed','{}',42)""")
        conn.execute("SELECT setval('chat_messages_id_seq',%s)", (legacy_sequence,))
        install_schema(conn)
        tables = dict(all_user_tables(conn))
        assert tables.keys() == {'a', 'b', 'empty'}
        a, b, empty = (table_identifier(tables[owner]) for owner in ('a', 'b', 'empty'))
        expected = [(100, 'a', 'question', '[]'), (200, 'a', 'answer', '[1]')]
        rows = sql.SQL('SELECT id,user_id,content,tool_events FROM {} WHERE id>0 ORDER BY id')
        assert conn.execute(rows.format(a)).fetchall() == expected
        assert conn.execute(rows.format(b)).fetchall() == [(300, 'b', 'other', '[]')]
        assert conn.execute(rows.format(empty)).fetchall() == []
        assert conn.execute("SELECT to_regclass('chat_messages')").fetchone() == (None,)
        assert conn.execute("SELECT to_regclass('private_intent_owner_message'), "
                            "to_regclass('private_memory_owner_message')").fetchone() == (
                                'private_intent_owner_message', 'private_memory_owner_message')
        assert conn.execute("SELECT count(*) FROM pg_constraint WHERE conname='legacy_ref' "
                            "AND connamespace=current_schema()::regnamespace").fetchone() == (0,)

        install_schema(conn)
        assert conn.execute("SELECT result_number,document FROM agent_wire_results").fetchone() == (42, '{}')
        assert conn.execute(sql.SQL("SELECT wire_local_aic FROM {} WHERE record_kind='agent_wire_results'")
                            .format(a)).fetchone() == ('legacy-a',)
        assert conn.execute("""INSERT INTO agent_wire_results VALUES
            ('new-command','current-a','external-peer','session','task','working','{}')
            RETURNING result_number""").fetchone() == (43,)
        assert conn.execute(rows.format(a)).fetchall() == expected
        for table in ('chat_file_usages', 'chat_message_materials'):
            assert conn.execute("SELECT relkind FROM pg_class WHERE oid=%s::regclass", (table,)).fetchone() == ('v',)
        assert conn.execute("SELECT message_id,position FROM chat_message_materials").fetchone() == (200, 2)
        assert conn.execute("""SELECT (SELECT message_id FROM chat_file_usages),
            (SELECT generated_message_id FROM chat_files),
            (SELECT message_id FROM agent_intents),
            (SELECT source_message_id FROM agent_task_memories)""").fetchone() == (100, 200, 200, 200)
        for invalid in (
            "DELETE FROM chat_conversations WHERE id='a-child'",
            "UPDATE chat_conversations SET user_id='b' WHERE id='a-child'",
            "UPDATE chat_file_usages SET message_id=200",
            "UPDATE chat_file_usages SET message_id=300",
            "UPDATE chat_files SET generated_message_id=100",
            "UPDATE chat_files SET generated_message_id=300",
            """INSERT INTO chat_files(
                id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at,generated_message_id)
                VALUES ('bad','a','a-root','x','x',0,'x','x',300)""",
            "UPDATE chat_message_materials SET message_id=300",
            "UPDATE agent_intents SET message_id=300",
            "UPDATE agent_task_memories SET source_message_id=300",
            sql.SQL('UPDATE {} SET id=400 WHERE id=200').format(a),
        ):
            with pytest.raises(psycopg.IntegrityError), conn.transaction():
                conn.execute(invalid)

        new_id = conn.execute(sql.SQL("""INSERT INTO {}(user_id,channel,role,content,created_at,conversation_id)
            VALUES ('b','assistant','user','new','x','b-root') RETURNING id""").format(b)).fetchone()[0]
        assert new_id == max(300, legacy_sequence) + 1
        conn.execute(sql.SQL('DELETE FROM {} WHERE id>0').format(a))
        assert not conn.execute("SELECT 1 FROM chat_file_usages").fetchone()
        assert not conn.execute("SELECT 1 FROM chat_message_materials").fetchone()
        assert conn.execute("""SELECT (SELECT generated_message_id FROM chat_files),
            (SELECT message_id FROM agent_intents),
            (SELECT source_message_id FROM agent_task_memories)""").fetchone() == (None, None, None)
        conn.execute("DELETE FROM chat_conversations WHERE id='a-child'")


def test_legacy_chat_message_migration_rejects_inconsistent_data(postgres_url):
    with psycopg.connect(postgres_url) as conn:
        seed_legacy_chat_messages(conn)
        conn.execute("""INSERT INTO chat_messages(id,channel,role,content,created_at)
            VALUES (400,'assistant','user','orphan','x')""")
        with pytest.raises(RuntimeError, match='旧消息存在缺失或不匹配的归属'), conn.transaction():
            install_schema(conn)
        assert conn.execute("SELECT content FROM chat_messages WHERE id=400").fetchone() == ('orphan',)
        conn.execute("DELETE FROM chat_messages WHERE id=400")
        conn.execute("UPDATE agent_intents SET message_id=300")
        with pytest.raises(RuntimeError, match='agent_intents'), conn.transaction():
            install_schema(conn)
        assert conn.execute("SELECT message_id FROM agent_intents").fetchone() == (300,)
        assert conn.execute("SELECT user_id FROM chat_messages WHERE id=100").fetchone() == (None,)
        assert conn.execute("SELECT last_value,is_called FROM chat_messages_id_seq").fetchone() == (1, False)
        assert not conn.execute("SELECT * FROM chat_message_tables").fetchall()
        assert not conn.execute("SELECT 1 FROM data_migrations WHERE name='user-chat-message-tables-v1'").fetchone()


def test_personal_records_share_the_message_partition(postgres_url):
    with psycopg.connect(postgres_url) as conn:
        seed_legacy_chat_messages(conn)
        conn.execute('ALTER TABLE knowledge_assets DROP COLUMN source_attachment_id')
        conn.execute("""INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,created_at)
            VALUES ('legacy-material','a','x','text/plain',1,'hash','document','x')""")
        conn.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES ('a',22100)")
        conn.execute("INSERT INTO avatar_identity_changes VALUES ('old','new','a','x')")
        conn.execute("INSERT INTO material_folders(user_id,path,visibility) VALUES ('a','docs','public')")
        # Rebuild the legacy tables before extending the cursor view and consolidating account keys.
        with (patch('avatar.core.postgres_schema.install_activity_locations'),
              patch('avatar.runtime.schema.migrate_key_directory')):
            install_schema(conn)
        assert conn.execute("""SELECT record_kind FROM avatar_user_data WHERE user_id='a'
            AND record_kind IN ('avatar_entity_ports','avatar_identity_changes','material_folders')
            ORDER BY record_kind""").fetchall() == [
                ('avatar_entity_ports',), ('avatar_identity_changes',), ('material_folders',)]
        assert conn.execute("SELECT * FROM avatar_entity_ports WHERE user_id='a'").fetchone() == ('a', 22100)
        conn.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES(NULL,'system','test','','x')")
        assert conn.execute("SELECT tableoid::regclass::text FROM avatar_user_data WHERE record_kind='audit_events'").fetchone() == ('avatar_system_records',)
        assert conn.execute("SELECT user_id FROM audit_events WHERE action='test'").fetchone() == (None,)
        assert conn.execute("SELECT * FROM avatar_identity_changes").fetchone() == ('old', 'new', 'a', 'x')
        assert conn.execute("SELECT * FROM material_folders").fetchone() == ('a', 'docs', '', 'public')
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES ('b',22100)")
        with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
            conn.execute("INSERT INTO avatar_identity_changes VALUES ('other','new','b','x')")
        conn.execute("INSERT INTO knowledge_folders(user_id,path) VALUES ('a','docs')")
        assert conn.execute("SELECT source_attachment_id FROM knowledge_assets WHERE id='legacy-material'").fetchone() == ('',)
        conn.execute("DELETE FROM data_migrations WHERE name='user-data-partitions-v1'")
        conn.execute("DROP VIEW model_settings, knowledge_asset_updates")
        conn.execute("""CREATE TABLE model_settings(user_id text PRIMARY KEY REFERENCES avatar_account_ids(id),
            model_config text NOT NULL, updated_at text NOT NULL)""")
        conn.execute("""CREATE TABLE knowledge_asset_updates(user_id text PRIMARY KEY REFERENCES avatar_account_ids(id),
            revision text NOT NULL, error text NOT NULL DEFAULT '', updated_at text NOT NULL)""")
        old_version = conn.execute("INSERT INTO model_settings VALUES ('a','{}','model') RETURNING xmin::text").fetchone()[0]
        conn.execute("INSERT INTO knowledge_asset_updates(user_id,revision,updated_at) VALUES ('a','r','update')")
        conn.commit()
        install_schema(conn)
        conn.execute("INSERT INTO attachment_collections(user_id,updated_at) VALUES ('b','files')")
        conn.execute("""INSERT INTO chat_agent_pauses(conversation_id,user_id,pause_id,document)
            VALUES ('a-child','a','pause','{}')""")
        assert conn.execute("""SELECT DISTINCT tableoid::regclass::text FROM avatar_user_data
            WHERE user_id='a'""").fetchall() == [(dict(all_user_tables(conn))['a'],)]
        assert conn.execute("SELECT id FROM avatar_user_data WHERE user_id='a' AND id>0 ORDER BY id").fetchall() == [(100,), (200,)]
        assert conn.execute("SELECT attempts,error FROM knowledge_asset_updates WHERE user_id='a'").fetchone() == (0, '')
        assert conn.execute("SELECT llm_revision,llm_row_version FROM avatar_model_sources WHERE user_id='a'").fetchone() == ('model', old_version)
        assert conn.execute("""SELECT DISTINCT relkind FROM pg_class
            WHERE relnamespace=current_schema()::regnamespace
            AND relname IN ('model_settings','knowledge_asset_updates','attachment_collections')""").fetchall() == [('v',)]
        install_schema(conn)
        assert conn.execute("SELECT revision FROM knowledge_asset_updates WHERE user_id='a'").fetchone() == ('r',)
        conn.execute("UPDATE model_settings SET updated_at='saved' WHERE user_id='a'")
        revision, version = conn.execute("SELECT llm_revision,llm_row_version FROM avatar_model_sources WHERE user_id='a'").fetchone()
        assert revision == 'saved' and version != old_version
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute("""INSERT INTO chat_agent_pauses(conversation_id,user_id,pause_id,document)
                VALUES ('b-root','a','wrong','{}')""")
        conn.execute(sql.SQL("DELETE FROM {} WHERE conversation_id='a-child'").format(table_identifier(dict(all_user_tables(conn))['a'])))
        conn.execute("DELETE FROM chat_conversations WHERE id='a-child'")
        assert conn.execute("SELECT 1 FROM chat_agent_pauses").fetchone() is None
        assert conn.execute("SELECT 1 FROM agent_intents WHERE id='intent'").fetchone() is None


# postgres runtime

@pytest.mark.quick
def test_postgres_transactions_and_rows(pg_database):
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ('runtime_test', 'first'))
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ('runtime_test', 'second'))
        row = db.execute("SELECT key,value FROM settings WHERE key=?", ('runtime_test',)).fetchone()
        assert row[0] == row['key'] == 'runtime_test'
        assert dict(row)['value'] == 'second'
    with pytest.raises(RuntimeError):
        with pg_database.connect(write=True) as db:
            db.execute("UPDATE settings SET value=? WHERE key=?", ('rolled back', 'runtime_test'))
            raise RuntimeError()
    with pg_database.connect(write=True) as db:
        assert db.execute("SELECT value FROM settings WHERE key=?", ('runtime_test',)).fetchone()[0] == 'second'
        db.execute("DELETE FROM settings WHERE key=?", ('runtime_test',))


def test_literal_placeholders_and_json_projection(pg_database):
    with pg_database.connect() as db:
        row = db.execute("SELECT '?' AS literal, (?::jsonb->>'name') AS name, strpos(?, ?) AS pos", ('{\"name\":\"A\"}', 'abc', 'b')).fetchone()
        assert tuple(row) == ('?', 'A', 2)
        assert db.execute("SELECT value FROM json_each(?)", ('[\"a\",\"b\"]',)).fetchall()[0][0] == 'a'



def test_postgres_business_keys_and_cache_lru(pg_database, monkeypatch):
    from avatar.core.chat_messages import ensure_user_table
    from avatar.models import artifact_cache
    db = pg_database
    db.initialize()
    with db.connect(write=True) as tx:
        assert tx.execute("SELECT count(*) FROM avatar_schema_version").fetchone()[0] == 1
        assert tx.execute("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema=current_schema() AND column_name='_rowid'""").fetchone()[0] == 0
        tx.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('cache-user','cache-user','hash','user','2026')")
        ensure_user_table(tx, 'cache-user')
        cursor = tx.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES(NULL,'test','test','','2026')")
        assert tx.execute('SELECT action FROM audit_events WHERE id=?', (cursor.lastrowid,)).fetchone()[0] == 'test'
    cache = artifact_cache.ArtifactCache(db)
    monkeypatch.setattr(artifact_cache, 'MAX_ITEMS', 2)
    for key in ('a', 'b'):
        cache.put('cache-user', 'test', 's', key, '你好')
    with db.connect(write=True) as tx:
        tx.execute("UPDATE model_artifact_cache SET updated_at='2020-01-01' WHERE digest=?",
                   (artifact_cache.fingerprint('a'),))
    assert cache.get('cache-user', 'test', 's', 'a') == '你好'
    def last_touch():
        with db.connect() as tx:
            return tx.execute("SELECT updated_at FROM model_artifact_cache WHERE digest=?",
                              (artifact_cache.fingerprint('a'),)).fetchone()[0]
    refreshed = last_touch()
    assert refreshed > '2020-01-01'
    assert cache.get('cache-user', 'test', 's', 'a') == '你好'
    assert last_touch() == refreshed
    cache.put('cache-user', 'test', 's', 'c', 3)
    assert cache.get('cache-user', 'test', 's', 'b') is None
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
        assert prune_batch.call_count == 2


def test_upgrade_preserves_protocol_file_and_checkpoint_keys(postgres_url):
    with psycopg.connect(postgres_url) as raw:
        with patch('avatar.core.postgres_schema.migrate_aip_records'):
            install_schema(raw)
        raw.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','hash','user','2025')")
        raw.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES ('owner','a','{}','{}','x','x','x')""")
        key = raw.execute("""INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
            VALUES('a','b','g','s','t','cmd','{"id":"existing","file_token":"keep"}') RETURNING task_number""").fetchone()[0]
        run_id, = raw.execute("""INSERT INTO agent_loop_runs(owner,scope,scope_id,run_id,writer)
            VALUES('owner','protocol',%s,'run','writer') RETURNING id""",(str(key),)).fetchone()
        raw.execute("INSERT INTO agent_loop_chunks VALUES(%s,'draft',0,true,%s)", (run_id, b'\x00fixture'))
        raw.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
            VALUES ('diagram-chat','owner','peer','','owner','web','x','x','x')""")
        raw.execute("""INSERT INTO conversation_diagrams(id,user_id,conversation_id,cache_key,source,svg,png,height,created_at,updated_at)
            VALUES('diagram','owner','diagram-chat','cache','source','svg',%s,20,'x','x')""", (b'\x00png',))
        raw.execute("INSERT INTO avatar_aip_task_commands VALUES ('a','b','g','s','t','cmd')")
        raw.execute("""INSERT INTO avatar_direct_receipts(task_number,local_aic,peer_aic,group_id,command_id,fingerprint,document,operation)
            VALUES (%s,'a','b','g','cmd','hash','{}','start')""", (key,))
        raw.execute("ALTER TABLE avatar_aip_tasks RENAME COLUMN task_number TO _rowid")
        raw.execute("DELETE FROM data_migrations WHERE name='personal-task-message-ids-v1'")
    with psycopg.connect(postgres_url) as raw:
        install_schema(raw)
        install_schema(raw)
        migrated = ('agent_loop_runs', 'agent_loop_chunks', 'conversation_diagrams',
                    'chat_conversations', 'chat_files', 'chat_generation_jobs', 'agent_peer_sessions',
                    'agent_dialogues', 'agent_dialogue_messages', 'agent_session_members',
                    'agent_task_members', 'agent_task_files', 'agent_shared_workspaces',
                    'attachments', 'file_rag_documents', 'file_rag_nodes', 'rag_publications')
        for name in migrated:
            assert raw.execute('SELECT relkind FROM pg_class WHERE oid=%s::regclass', (name,)).fetchone() == ('v',)
        assert raw.execute("""SELECT t.task_number, t.document::jsonb->>'id',t.document::jsonb->>'file_token',
            t.document::jsonb->>'sentAt' IS NOT NULL FROM avatar_aip_tasks t
            JOIN agent_loop_runs r ON r.protocol_id=t.task_number""").fetchone() == (key,'existing','keep',True)
        next_key = raw.execute("""INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
            VALUES('a','b','g','s','next','other','{}') RETURNING task_number""").fetchone()[0]
        assert next_key > key

        assert raw.execute("SELECT task_id FROM avatar_aip_task_commands").fetchone() == ('t',)
        assert raw.execute("SELECT task_number FROM avatar_direct_receipts").fetchone() == (key,)
        assert raw.execute("SELECT run,content FROM agent_loop_chunks").fetchone() == (run_id, b'\x00fixture')
        assert raw.execute("SELECT png,expires_at IS NOT NULL FROM conversation_diagrams").fetchone() == (b'\x00png', True)
        raw.execute("DELETE FROM chat_conversations WHERE id='diagram-chat'")
        assert raw.execute("SELECT count(*) FROM conversation_diagrams").fetchone() == (0,)
        raw.execute("DELETE FROM avatar_aip_tasks WHERE task_number=%s", (key,))
        for table in ('avatar_aip_task_commands','avatar_direct_receipts','agent_loop_runs','agent_loop_chunks'):
            assert raw.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table))).fetchone() == (0,)


def test_scoped_writers_share_only_the_schema_barrier(postgres_url):
    from avatar.core.postgres import WRITE_LOCK, lock_schema_transaction
    with psycopg.connect(postgres_url) as owner, psycopg.connect(postgres_url) as other:
        lock_schema_transaction(owner,WRITE_LOCK,account_scope='one',dispatch=True)
        assert owner.execute("SELECT current_setting('avatar.dispatch_enabled')").fetchone() == ('on',)
        lock_schema_transaction(other,WRITE_LOCK,account_scope='two')
        other.rollback()
        for scope in ('one',None):
            with pytest.raises(psycopg.errors.LockNotAvailable), other.transaction():
                other.execute("SET LOCAL lock_timeout='100ms'")
                lock_schema_transaction(other,WRITE_LOCK,account_scope=scope)
        owner.commit()
        lock_schema_transaction(other,WRITE_LOCK)


def test_postgres_lexical_search_and_contains(pg_database):
    from avatar.rag.stores.lexical import LexicalStore
    store = LexicalStore(pg_database)
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,?,?,?)", ('lex-user', 'lex-user', 'hash', 'user', '2026'))
        db.execute("INSERT INTO file_rag_documents(source,file_id,user_id) VALUES(?,?,?)", ('chat', 'lex-file', 'lex-user'))
        db.execute("""INSERT INTO rag_publications(id,user_id,source,file_id,revision,signature,collection,coverage,record_ids,manifest,lexical_ready,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", ('lex-pub', 'lex-user', 'chat', 'lex-file', 'r1', 'sig', 'profile', 'full', '[]', '[]', 1, '2026'))
        db.execute("UPDATE file_rag_documents SET active_publication=? WHERE file_id=?", ('lex-pub', 'lex-file'))
        db.execute("INSERT INTO file_rag_nodes(source,file_id,user_id,ordinal,collection,record_id) VALUES(?,?,?,?,?,?)", ('chat', 'lex-file', 'lex-user', 0, 'profile', 'rec-1'))
    store.stage('lex-user', 'profile', (['rec-1'], [{'file_id': 'lex-file', 'source': 'chat', 'filename': 'guide.md'}], ['PostgreSQL 迁移指南全文']))
    assert store.contains('lex-user', 'profile', ['rec-1'])
    results = store.search('lex-user', 'profile', ['rec-1'], ['迁移'])
    assert [row['id'] for row in results] == ['rec-1']
    assert results[0]['metadata']['source'] == 'chat'
    assert store.search('lex-user', 'profile', ['rec-1'], ['absenttermxyz']) == []
    assert store.search('lex-user', 'profile', [], ['迁移']) == []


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
        with generation_scope(job):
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
            db.execute("INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       (uid, 'fixture-aic', '{}', '{}', now(), now(), now()))
            db.execute('INSERT INTO avatar_entity_ports(user_id,port) VALUES(?,?)', (uid, settings.entity_aip_port))
        overview = client.get('/api/admin/agents/operations')
        agents = client.get('/api/records/agents', params={'scope': 'admin'})
        assert overview.status_code == agents.status_code == 200
        assert overview.json()['entity_port_pool']['allocated'] == 1
        assert agents.json()['items'][0]['protocol']['endpoint'].endswith(f':{settings.entity_aip_port}/aip/rpc')
    assert not (tmp_path / 'avatar.sqlite3').exists()


def test_postgres_soul_progress_is_monotonic_and_preserves_cancellation(pg_database):
    import asyncio
    from types import SimpleNamespace
    from avatar.knowledge.build_worker import SoulBuildWorker

    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','hash','user','2026')")
        db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at)
                      VALUES('job','owner','','[]','{}','','running','','2026','2026')""")
        assert db.execute("SELECT relkind FROM pg_class WHERE oid='soul_builds'::regclass").fetchone()[0] == 'v'
        db.execute("INSERT INTO active_souls(user_id,build_id) VALUES ('owner','job')")
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.raw.transaction():
            db.execute("DELETE FROM soul_builds WHERE id='job'")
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
    from contextlib import contextmanager
    from types import SimpleNamespace
    from fastapi import HTTPException
    from avatar.rag.service import MaterialRag
    from avatar.rag.indexing.service import revision

    with pg_database.connect(write=True) as db:
        db.executemany("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'hash','user','2026')",
                       [('owner','owner'), ('peer','peer')])
        ensure_user_table(db, 'owner')
        db.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES('owner','aic','','{}','','','')""")
        db.execute("""INSERT INTO chat_conversations(id,user_id,channel,target_aic,caller_id,platform,title,created_at,updated_at)
                      VALUES('parent','peer','avatar','aic','peer','web','','','')""")
        db.execute("INSERT INTO material_folders(user_id,path,caption) VALUES('owner','folder','context')")

    queries = []
    @contextmanager
    def counted_connection():
        with pg_database.connect() as db:
            def execute(query, params=()):
                queries.append(query)
                return db.execute(query, params)
            yield SimpleNamespace(execute=execute)

    rag = object.__new__(MaterialRag)
    rag.database = SimpleNamespace(connect=counted_connection)
    selected = []
    scope = ('owner','aic',{'id':'child','parent_id':'parent'},selected,False)
    count = 0
    for size in (1, 100, 500):
        with pg_database.connect(write=True) as db:
            db.executemany("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,extraction_status,created_at,visibility,saved_at,relative_path)
                              VALUES(?,'owner','note.txt','text/plain',1,'hash','ready','','public','2026-01-01','folder/note.txt')""",
                           [(f'profile-{i}',) for i in range(count, size)])
            db.executemany("""INSERT INTO chat_files(id,user_id,conversation_id,filename,content_type,size,extraction_status,created_at)
                              VALUES(?,'peer','parent','chat.txt','text/plain',1,'ready','')""",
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
        db.execute("UPDATE chat_files SET expires_at=NULL,referenced=0 WHERE id='chat-0'")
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
                    db.execute("UPDATE chat_files SET referenced=0 WHERE id='chat-2'")
                delivered.set()
        assert error.value.status_code == 409
        assert texts == ['first']

    asyncio.run(stream_with_revocation(final_event=False))
    with pg_database.connect(write=True) as db:
        db.execute("UPDATE chat_files SET referenced=1 WHERE id='chat-2'")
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
    acs = build_system_acs('https://example.invalid', 'https://example.invalid/aip/rpc')
    directory = SimpleNamespace(select=AsyncMock(return_value=SimpleNamespace(
        aic='system', material=SimpleNamespace(acs=acs))))
    context = AipContext('system', 'peer')
    command = {'type': 'task-command', 'senderRole': 'leader', 'sentAt': now(),
               'senderId': 'peer', 'command': 'start', 'taskId': 'rules', 'id': 'first',
               'commandParams': {'skillId': 'avatar.manager.settings'},
               'dataItems': [{'type': 'text', 'text': '在哪配置模型？'}]}

    async def check():
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AipAuthorization(directory=directory))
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
                task_id,command_id,document,deadline) VALUES('system','peer','','','assigned',?,?,?,4102444800)""",
                       (task, 'old' if task == 'old-task' else 'interrupted', json.dumps(document)))

    async def check():
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AsyncMock())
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
        from pathlib import Path

        async def main():
            dsn, directory, command = json.load(sys.stdin)
            service = SystemManagementService(Database(Path(directory), dsn), 'https://example.invalid')
            service.model = lambda: {'model': 'interrupted'}
            async def abort(*_):
                os._exit(17)
            service.answer = abort
            runtime = SystemTaskStore(service, 'system', AsyncMock(), AsyncMock())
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
        retry = SystemTaskStore(service, 'system', AsyncMock(side_effect=OSError('audit unavailable')), AsyncMock())
        with pytest.raises(OSError):
            await retry.open()
        with pg_database.connect() as db:
            assert db.execute('SELECT pending_outcome FROM system_management_receipts').fetchone()[0] == 'interrupted'
        audit = AsyncMock()
        runtime = SystemTaskStore(service, 'system', audit, AsyncMock())
        await runtime.open()
        try:
            query = {**command, 'id': 'after-restart', 'command': 'get'}
            recovered = await runtime.execute(query, AipContext('system', 'peer'))
            assert recovered['status']['state'] == 'failed' and not recovered['products']
            audit.assert_awaited_once_with(command, AipContext('system', 'peer'), 'outcome', 'interrupted')
            blocked = SystemTaskStore(service, 'system', AsyncMock(), AsyncMock())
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
    from avatar.protocols.tasks.store import SystemTaskStore, initialize_system_tasks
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
            session_id,task_id,command_id,document) VALUES('system','peer','','s','s','skills','first',?)""",
                   (json.dumps(document),))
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


def test_rls_restricts_runtime_transactions_and_new_message_tables(postgres_url, monkeypatch, tmp_path):
    from uuid import uuid4

    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from avatar.core.chat_messages import ensure_user_table
    from avatar.core.database_access import account_database_access, service_database_access
    from avatar.core.postgres import PostgresDatabase
    from avatar.core.row_security import install_row_security, remove_row_security

    suffix = uuid4().hex
    runtime, worker = 'runtime_' + suffix, 'service_' + suffix
    roles = sql.SQL(',').join(map(sql.Identifier, (runtime, worker)))
    options = conninfo_to_dict(postgres_url)
    password = suffix
    with psycopg.connect(postgres_url, autocommit=True) as admin:
        if not admin.execute('SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname=current_user').fetchone()[0]:
            pytest.skip('requires an isolated PostgreSQL test administrator')
        try:
            with admin.transaction():
                for role in (runtime, worker):
                    admin.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}')
                                  .format(sql.Identifier(role), sql.Literal(password)))
                install_schema(admin)
                admin.execute("""INSERT INTO users(id,username,password,role,created_at)
                                  VALUES ('rls-a','a','fixture','user','x'),('rls-b','b','fixture','user','x'),('rls-c','c','fixture','user','x')""")
                a = ensure_user_table(admin, 'rls-a')
                admin.execute("""INSERT INTO oidc_identities(issuer,subject,user_id)
                    VALUES ('https://town-oidc.example.test','fixture-primary','rls-a'),
                           ('https://town-oidc.example.test','fixture-no-avatar','rls-c')""")
                admin.execute("""INSERT INTO oidc_identity_links(issuer,subject,user_id,evidence)
                    VALUES ('https://town-oidc.example.test','fixture-linked','rls-a','{}')""")
                admin.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,identity_status)
                    VALUES ('rls-a','formal-fixture','private certificate',
                    '{"name":"Public Name","email":"private email","bio":"unset bio","visibility":{"name":"private","email":"private","bio":null}}','x','x','x','retired')""")
                admin.execute("INSERT INTO account_reviews(user_id,approved,reason,created_at) VALUES ('rls-a',1,'private review','x')")
                admin.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES (NULL,'system','private system event','','x')")
                ensure_user_table(admin, 'rls-b')
                admin.execute("""INSERT INTO avatar_identity_changes(user_id,old_aic,new_aic,created_at)
                    VALUES ('rls-a','historic-fixture','formal-fixture','x'),
                           ('rls-b','other-fixture','next-fixture','x')""")
                admin.execute("""INSERT INTO agent_wire_receipts VALUES
                    ('historic-fixture','other-fixture','reverse','private-a','private document'),
                    ('other-fixture','historic-fixture','command','legacy fingerprint','other document')""")
                assert admin.execute("SELECT relkind FROM pg_class WHERE oid='users'::regclass").fetchone() == ('v',)
                assert admin.execute("SELECT relkind FROM pg_class WHERE oid='chat_message_tables'::regclass").fetchone() == ('v',)
                assert admin.execute("SELECT count(*) FROM chat_message_tables").fetchone() == (3,)
                for name in ('login_limits','recovery_limits','oidc_login_states','avatar_account_ids',
                             'avatar_aip_task_keys','avatar_dispatch_events','system_management_tasks',
                             'system_management_receipts','system_management_continuations','ops_metric_minutes',
                             'protocol_message_versions','settings','platform_model_defaults','soul_question_categories',
                             'soul_questions','avatar_schema_version','data_migrations','avatar_account_key_seed'):
                    assert admin.execute("SELECT relkind FROM pg_class WHERE oid=%s::regclass", (name,)).fetchone() == ('v',)
                assert admin.execute("SELECT relkind FROM pg_class WHERE oid='model_calls'::regclass").fetchone() == ('v',)
                assert admin.execute("SELECT relkind FROM pg_class WHERE oid='chat_session_skills'::regclass").fetchone() == ('v',)
                assert admin.execute("""SELECT array_agg(attname::text ORDER BY attnum) FROM pg_attribute
                    WHERE attrelid='avatar_account_ids'::regclass AND attnum>0 AND NOT attisdropped""").fetchone() == (['id','chat_table_name','chat_table_created_at'],)
                admin.execute("""INSERT INTO sessions(token,user_id,csrf,expires)
                    VALUES ('a-session','rls-a','a-csrf',99999999),('b-session','rls-b','b-csrf',99999999)""")
                admin.execute("""INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
                    VALUES ('historic-fixture','peer','','s','a-task','a-start','{}'),
                           ('other-fixture','peer','','s','b-task','b-start','{}')""")
                admin.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                    VALUES ('review-a','rls-a','x','{}','pending','x'),
                           ('review-b','rls-b','x','{}','pending','x'),
                           ('review-system',NULL,'x','{}','pending','x')""")
                call_id, = admin.execute("""INSERT INTO model_calls(user_id,provider,model,usage,created_at)
                    VALUES(NULL,'system','fixture','{}','x') RETURNING id""").fetchone()
                install_row_security(admin, runtime, worker)
                for table in ('settings','platform_model_defaults','soul_question_categories','soul_questions',
                              'avatar_dispatch_events',
                              'system_management_tasks','system_management_receipts','system_management_continuations',
                              'ops_metric_minutes','protocol_message_versions'):
                    assert admin.execute("SELECT has_table_privilege(%s,%s,'INSERT,UPDATE,DELETE')",
                                         (runtime, table)).fetchone() == (False,)
                    assert admin.execute("SELECT has_table_privilege(%s,%s,'INSERT,UPDATE,DELETE')",
                                         (worker, table)).fetchone() == (True,)
                assert admin.execute("SELECT has_function_privilege(%s,'avatar_emit(text[])','EXECUTE')",
                                     (runtime,)).fetchone() == (False,)
                for role, allowed in ((runtime, False), (worker, True)):
                    assert admin.execute(
                        "SELECT has_function_privilege(%s,'avatar_read_session(text,double precision,text,integer)','EXECUTE')",
                        (role,),
                    ).fetchone() == (allowed,)
                assert admin.execute("SELECT id FROM avatar_read_session('a-session',0,'',0)").fetchone()[0] == 'rls-a'
                assert admin.execute("SELECT id FROM avatar_read_session('missing-token',0,'',0)").fetchone() is None

            monkeypatch.setenv('AVATAR_PG_POOL_MIN', '1')
            monkeypatch.setenv('AVATAR_PG_POOL_MAX', '1')
            with closing(PostgresDatabase(make_conninfo(**{**options, 'user': runtime, 'password': password}),
                         service_url=make_conninfo(**{**options, 'user': worker, 'password': password}))) as database:
                database.initialize()
                from time import time
                import jwt
                from cryptography.hazmat.primitives.asymmetric import rsa
                from fastapi import FastAPI
                from fastapi.testclient import TestClient
                from avatar.api.town_routes import router as town_router
                from avatar.core.config import Settings
                from avatar.protocols.tasks.town_public import TownPublicAuthorization

                from hashlib import sha256
                from avatar.api.admin_routes import router as records_router

                records_app = FastAPI()
                records_app.include_router(records_router, prefix='/api')
                records_app.state.database = database
                records_app.state.settings = Settings()
                records_app.state.service = SimpleNamespace(database=database)
                admin_token, user_token = 'record-admin-fixture', 'record-user-fixture'
                tokens = [(sha256(token.encode()).hexdigest(), account, 'csrf', time()+300)
                          for token, account in ((admin_token, 'rls-c'), (user_token, 'rls-a'))]
                with admin.transaction():
                    stored = admin.execute("""SELECT role,person_type,teacher_id,account_reason
                                              FROM users WHERE id='rls-c'""").fetchone()
                    admin.execute("""UPDATE users SET role='admin',person_type='teacher',
                                     teacher_id='RECORD-TEACHER',account_reason='record-reason' WHERE id='rls-c'""")
                    with admin.cursor() as cursor:
                        cursor.executemany('INSERT INTO sessions(token,user_id,csrf,expires) VALUES (%s,%s,%s,%s)',
                                           tokens)
                try:
                    with closing(TestClient(records_app)) as records_client:
                        path = '/api/records/registrations'
                        args = {'scope': 'admin', 'search': 'RECORD-TEACHER'}
                        result = records_client.get(path, params=args, headers={'Cookie': f'avatar_session={admin_token}'})
                        assert result.status_code == 200
                        registrations = result.json()['items']
                        assert [row['teacher_id'] for row in registrations] == ['RECORD-TEACHER']
                        assert registrations[0]['account_reason'] == 'record-reason'
                        denied = records_client.get(path, params=args, headers={'Cookie': f'avatar_session={user_token}'})
                        assert denied.status_code == 403
                    with account_database_access('rls-c'), database.connect() as conn:
                        assert conn.execute('SELECT session_user').fetchone()[0] == runtime
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                            conn.execute("SELECT teacher_id FROM users WHERE id='rls-c'")
                finally:
                    with admin.transaction():
                        admin.execute("""UPDATE users SET role=%s,person_type=%s,teacher_id=%s,account_reason=%s
                                         WHERE id='rls-c'""", stored)
                        admin.execute('DELETE FROM sessions WHERE token=ANY(%s)', ([row[0] for row in tokens],))

                issuer = 'https://town-oidc.example.test'
                town = TownPublicAuthorization(database, Settings(
                    town_public_enabled=True, town_oidc_issuer=issuer, town_oidc_client_id='town-fixture',
                    town_oidc_audiences=('town-api',),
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
                with database.connect() as conn:
                    assert conn.execute("SELECT session_user").fetchone()[0] == runtime
                    assert conn.execute("SELECT count(*) FROM oidc_identities").fetchone()[0] == 0
                    assert conn.execute("SELECT count(*) FROM oidc_identity_links").fetchone()[0] == 0
                with closing(TestClient(app)) as client:
                    endpoint = '/api/town/me/avatar'
                    with monkeypatch.context() as reject:
                        def forbid_database(*args, **kwargs):
                            pytest.fail('未验签请求不能进入绑定查询')
                        reject.setattr(database, 'connect', forbid_database)
                        assert client.get(endpoint).status_code == 401
                        assert client.get(endpoint, headers={'Authorization': 'Bearer malformed-fixture'}).status_code == 401
                    for subject in ('fixture-primary', 'fixture-linked'):
                        response = client.get(endpoint, headers=headers(subject))
                        assert response.status_code == 200
                        assert response.json() == {'avatar_user_id':'rls-a', 'avatar_aic':'formal-fixture',
                                                   'identity_status':'retired'}
                    for subject in ('fixture-no-avatar', 'fixture-unbound'):
                        response = client.get(endpoint, headers=headers(subject))
                        assert response.status_code == 404
                        assert 'formal-fixture' not in response.text

                def paths(table):
                    return sql.SQL('SELECT content FROM {} WHERE id>0').format(table_identifier(table))
                def insert(conn, table, uid):
                    conn.raw.execute(sql.SQL("""INSERT INTO {} (user_id,channel,role,content,created_at)
                        VALUES (%s,'web','user',%s,'x')""").format(table_identifier(table)), (uid, uid))
                with account_database_access('rls-a'), database.connect(write=True, account_scope='rls-b') as conn:
                    pid = conn.raw.info.backend_pid
                    assert conn.execute("SHOW constraint_exclusion").fetchone()[0] == 'off'
                    assert conn.execute("SHOW enable_partition_pruning").fetchone()[0] == 'on'
                    assert [row[0] for row in conn.execute("SELECT id FROM profile_submissions")] == ['review-a']
                    assert conn.execute("UPDATE profile_submissions SET snapshot='{}' WHERE id='review-b'").rowcount == 0
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                            VALUES ('review-forged','rls-b','x','{}','pending','x')""")
                    assert [row[0] for row in conn.execute("SELECT task_id FROM avatar_aip_tasks")] == ['a-task']
                    assert conn.execute("DELETE FROM avatar_aip_tasks WHERE task_id='b-task'").rowcount == 0
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("""INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,command_id,document)
                            VALUES ('other-fixture','peer','','s','forged','forged','{}')""")

                    from hashlib import sha256
                    from avatar.knowledge.everos_storage import archive_blob, load_blob, queue_upsert

                    owner_a = (sha256(b'rls-a').hexdigest(), 'e' * 24)
                    owner_b = (sha256(b'rls-b').hexdigest(), 'e' * 24)
                    entries = [{'md_path': 'notes.md', 'kind': 'episode', 'mtime': 1}]
                    assert queue_upsert(conn, owner_a, 'learning', entries) == 1
                    assert queue_upsert(conn, owner_a, 'learning', entries) == 0
                    archive_blob(conn, owner_a, 'synthetic', 'archive', b'fixture')
                    assert load_blob(conn, owner_a, 'synthetic', 'archive')['payload'] == b'fixture'
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        archive_blob(conn, owner_b, 'synthetic', 'archive', b'forged')
                    with pytest.raises(psycopg.errors.CheckViolation), conn.raw.transaction():
                        conn.execute("""UPDATE account_record_everos_queue SET owner_hash=?
                            WHERE project_id='learning'""", (owner_b[0],))
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("""INSERT INTO account_record_everos_queue(user_id,owner_hash,index_signature,
                            project_id,md_path,kind,mtime) VALUES('rls-b',?,?,'learning','x','episode',1)""", owner_b)

                    assert [row[0] for row in conn.execute("SELECT token FROM sessions")] == ['a-session']
                    assert conn.execute("DELETE FROM sessions WHERE token='b-session'").rowcount == 0
                    assert conn.execute("DELETE FROM sessions WHERE token='a-session'").rowcount == 1
                    assert conn.execute("SELECT count(*) FROM avatar_user_data WHERE record_kind='users'").fetchone()[0] == 0
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("INSERT INTO sessions(token,user_id,csrf,expires) VALUES ('forged','rls-a','x',99)")
                    assert conn.execute("SELECT certificate FROM avatar_records").fetchone()[0]=='private certificate'
                    assert conn.execute("SELECT agent->>'certificate' FROM avatar_own_profile_overview('rls-a')").fetchone()[0] == 'private certificate'
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("SELECT * FROM avatar_own_profile_overview('rls-b')")
                    assert tuple(conn.execute("SELECT * FROM avatar_activity_cursor('rls-a')").fetchone()) == (False, None, None)
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("SELECT * FROM avatar_activity_cursor('rls-b')")
                    conn.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES ('rls-a','a','private owned event','','x')")
                    assert conn.execute("SELECT action FROM audit_events").fetchone()[0]=='private owned event'
                    for visibility in ('private', 'public'):
                        conn.execute("""INSERT INTO attachments(id,user_id,filename,content_type,size,sha256,
                            extraction_status,created_at,saved_at,visibility) VALUES(?,'rls-a',?,
                            'text/plain',1,?,'ready','x','x',?)""",
                                     (visibility, visibility+'.txt', visibility, visibility))
                        conn.execute("""INSERT INTO account_record_rag_lexical_records
                            (user_id,collection,record_id,file_id,source,text,metadata,tokens)
                            VALUES('rls-a','test',?,?,'profile','content','{}','content')""", (visibility, visibility))
                        conn.execute("""INSERT INTO account_record_rag_vector_records
                            (user_id,collection,record_id,document,metadata,embedding)
                            VALUES('rls-a','test',?,'content','{}',ARRAY[1]::real[])""", (visibility,))
                        conn.execute("""INSERT INTO file_rag_nodes(source,file_id,user_id,ordinal,collection,record_id)
                            VALUES('profile',?,'rls-a',1,'test',?)""", (visibility, visibility))
                        conn.execute("UPDATE file_rag_documents SET active_publication=? WHERE file_id=?",
                                     (visibility, visibility))
                    for table in ('rag_lexical_records', 'rag_vector_records'):
                        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 2
                        conn.execute("SELECT set_config('avatar.user_id','',true)")
                        assert [row[0] for row in conn.execute(f"SELECT record_id FROM {table}")] == ['public']
                        conn.execute("SELECT set_config('avatar.user_id','rls-a',true)")
                    assert conn.execute("SELECT reason FROM account_reviews").fetchone()[0]=='private review'
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("INSERT INTO audit_events(actor,action,detail,created_at) VALUES ('system','forged','','x')")
                    conn.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES ('rls-a',22100)")
                    conn.execute("INSERT INTO material_folders(user_id,path,visibility) VALUES ('rls-a','public','public'),('rls-a','private',NULL)")
                    for _ in range(2):
                        conn.execute("INSERT INTO agent_peer_auto_accept(user_id,peer_user_id) VALUES ('rls-a','rls-b') ON CONFLICT DO NOTHING")
                    assert conn.execute('SELECT count(*) FROM agent_peer_auto_accept').fetchone()[0] == 1
                    conn.execute("""INSERT INTO agent_wire_command_times(local_aic,peer_aic,command_id,sent_at)
                        VALUES ('historic-fixture','other-fixture','command','x')""")
                    assert conn.execute("SELECT fingerprint FROM agent_wire_receipts").fetchone()[0] == 'private-a'
                    assert conn.execute("SELECT avatar_wire_reverse_fingerprint('historic-fixture','other-fixture','command')").fetchone()[0] == 'legacy fingerprint'
                    assert conn.execute("SELECT avatar_wire_reverse_fingerprint('other-fixture','historic-fixture','reverse')").fetchone()[0] is None
                    for statement in (
                        "INSERT INTO agent_wire_receipts VALUES ('other-fixture','historic-fixture','forged','x',NULL)",
                        """INSERT INTO avatar_user_data(id,user_id,record_kind,wire_local_aic,wire_peer_aic,wire_command_id,wire_fingerprint)
                           VALUES(-12000,'rls-a','agent_wire_receipts','other-fixture','historic-fixture','spoof','x')""",
                    ):
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                            conn.execute(statement)
                    insert(conn, a, 'rls-a')
                    assert conn.raw.execute(paths(a)).fetchall() == [('rls-a',)]
                    conn.execute("INSERT INTO model_settings(user_id,model_config,updated_at) VALUES ('rls-a','{}','x')")
                    conn.execute("INSERT INTO attachment_collections(user_id,updated_at) VALUES ('rls-a','visible date')")
                    conn.execute("INSERT INTO profile_records(user_id,updated_at) VALUES ('rls-a','private profile')")
                    conn.execute("INSERT INTO style_learning_settings VALUES ('private-conversation','rls-a',0,0,'x')")
                    conn.execute("INSERT INTO agent_notifications(user_id,kind,title,content,created_at,dedupe_key) VALUES ('rls-a','activity','private','private','x','private')")
                    conn.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,
                        profile_revision,status,stage,created_at,updated_at,document)
                        VALUES('private-build','rls-a','private prompt','[]','{}','x','approved','','x','x',
                        '{"voice":"public style","uncertainties":"private notes"}')""")
                    conn.execute("INSERT INTO active_souls(user_id,build_id) VALUES ('rls-a','private-build')")
                    for statement in (sql.SQL('TRUNCATE {}').format(table_identifier(a)),
                                      sql.SQL('SET ROLE {}').format(sql.Identifier(worker)),
                                      'SELECT password FROM users',
                                      'SELECT id FROM avatar_account_ids',
                                      'SELECT secret FROM avatar_account_key_seed',
                                      "SELECT avatar_find_login_account('a','a')",
                                      'SELECT state_hash FROM oidc_login_states',
                                      "UPDATE users SET role='admin' WHERE id='rls-a'",
                                      'SELECT business_key FROM avatar_user_record_keys'):
                        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                            conn.raw.execute(statement)
                with pytest.raises(RuntimeError), account_database_access('rls-b'), database.connect(write=True) as conn:
                    assert conn.raw.info.backend_pid == pid
                    assert conn.raw.execute(paths(a)).fetchall() == []
                    assert conn.execute("SELECT port FROM avatar_entity_ports WHERE user_id='rls-a'").fetchone() is None
                    assert conn.execute("SELECT document FROM agent_wire_receipts").fetchone()[0] == 'other document'
                    assert conn.execute("DELETE FROM agent_wire_receipts WHERE local_aic='historic-fixture'").rowcount == 0
                    assert conn.execute("SELECT count(*) FROM avatar_records").fetchone()[0]==0
                    assert conn.execute("SELECT count(*) FROM account_reviews").fetchone()[0]==0
                    assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0]==0
                    assert conn.execute("SELECT profile::jsonb->>'name',profile::jsonb->>'email',profile::jsonb->>'bio' FROM avatar_directory").fetchone()[:]==('Public Name',None,None)
                    with pytest.raises(psycopg.errors.UndefinedColumn), conn.raw.transaction():
                        conn.execute("SELECT certificate FROM avatar_directory")
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("SELECT acs_document FROM avatar_published_acs")
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("SELECT count(*) FROM avatar_system_records")
                    assert conn.execute('SELECT avatar_available_entity_port(22100,22102)').fetchone()[0] == 22101
                    assert conn.execute("SELECT path FROM material_folders WHERE user_id='rls-a'").fetchone()[0] == 'public'
                    assert conn.execute("UPDATE material_folders SET caption='forbidden' WHERE user_id='rls-a'").rowcount == 0
                    assert conn.execute("SELECT 1 FROM agent_peer_auto_accept WHERE user_id='rls-a'").fetchone()
                    assert conn.execute("DELETE FROM agent_peer_auto_accept WHERE user_id='rls-a'").rowcount == 0
                    assert conn.execute("SELECT model_config FROM model_settings WHERE user_id='rls-a'").fetchone() is None
                    assert conn.execute("SELECT updated_at FROM attachment_collections WHERE user_id='rls-a'").fetchone() is None
                    for relation in ('profile_records','style_learning_settings','agent_notifications'):
                        assert conn.execute(f"SELECT count(*) FROM {relation} WHERE user_id='rls-a'").fetchone()[0] == 0
                    assert conn.execute("SELECT content FROM avatar_user_data WHERE user_id='rls-a' AND id>0").fetchone() is None
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("UPDATE model_settings SET user_id='rls-a' WHERE user_id='rls-b'")
                        conn.execute("INSERT INTO model_settings(user_id,updated_at) VALUES ('rls-a','other')")
                    conn.execute("SELECT set_config('avatar.model_user_id','rls-a',true)")
                    assert conn.execute("SELECT model_config FROM model_settings WHERE user_id='rls-a'").fetchone() is None
                    conn.execute("INSERT INTO agent_peer_sessions(id,left_user_id,right_user_id,creator_id,accepted,created_at,updated_at) VALUES ('rls-pair','rls-a','rls-b','rls-b',1,'x','x')")
                    conn.execute("INSERT INTO agent_session_members(session_id,user_id) VALUES ('rls-pair','rls-b')")
                    assert conn.execute("SELECT updated_at FROM attachment_collections WHERE user_id='rls-a'").fetchone()[0] == 'visible date'
                    assert conn.execute("SELECT 1 FROM soul_builds WHERE user_id='rls-a'").fetchone() is None
                    assert conn.execute("SELECT style::jsonb->>'voice', style::jsonb->>'uncertainties' FROM avatar_approved_soul_styles WHERE user_id='rls-a'").fetchone()[:] == ('public style', None)
                    conn.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,
                        objective,request_id,created_at,updated_at,session_id)
                        VALUES('rls-task','rls-b','b','rls-a','a','x','x','x','x','rls-pair')""")
                    conn.execute("""INSERT INTO agent_dialogue_messages(dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at)
                        VALUES('rls-task',1,'a','fixture','protected text','{}','x')""")
                    assert conn.execute("UPDATE agent_dialogue_messages SET state='sent' WHERE dialogue_id='rls-task'").rowcount == 1
                    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.raw.transaction():
                        conn.execute("""INSERT INTO account_record_agent_dialogue_messages
                            (user_id,dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at)
                            VALUES('rls-a','rls-task',2,'a','fixture','wrong owner','{}','x')""")
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("UPDATE avatar_user_data SET pmsg_content='forged' WHERE pmsg_dialogue_id='rls-task'")
                    b = ensure_user_table(conn, 'rls-b')
                    conn.execute("UPDATE agent_dialogues SET status='ended' WHERE id='rls-task'")
                    conn.execute("SELECT set_config('avatar.user_id','rls-a',true)")
                    conn.execute("INSERT INTO agent_protocol_controls(task_id,action) VALUES ('rls-task','complete')")
                    assert conn.execute("SELECT action FROM agent_protocol_controls WHERE task_id='rls-task'").fetchone()[0]=='complete'
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("UPDATE agent_protocol_controls SET status='running' WHERE task_id='rls-task'")
                    conn.execute("SELECT set_config('avatar.user_id','rls-b',true)")
                    conn.execute("INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES ('rls-task','rls-b','input','text')")
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("INSERT INTO agent_pending_inputs(task_id,user_id,request_id,message) VALUES ('rls-task','rls-a','forged','text')")
                    conn.execute("SELECT set_config('avatar.user_id','rls-c',true)")
                    assert conn.execute("SELECT count(*) FROM agent_pending_inputs").fetchone()[0] == 0
                    assert conn.execute('SELECT count(*) FROM agent_protocol_controls').fetchone()[0]==0
                    assert conn.execute("SELECT count(*) FROM agent_peer_auto_accept").fetchone()[0] == 0
                    conn.execute("SELECT set_config('avatar.user_id','rls-a',true)")
                    assert conn.execute("SELECT message FROM agent_pending_inputs WHERE task_id='rls-task'").fetchone()[0] == 'text'
                    assert conn.execute("UPDATE agent_pending_inputs SET applied=1 WHERE task_id='rls-task'").rowcount == 1
                    with pytest.raises(psycopg.errors.CheckViolation), conn.raw.transaction():
                        conn.execute("UPDATE agent_pending_inputs SET message='rewrite' WHERE task_id='rls-task'")
                    conn.execute("SELECT set_config('avatar.user_id','rls-b',true)")
                    conn.execute("""INSERT INTO agent_notifications(user_id,kind,session_id,task_id,title,
                        content,created_at,dedupe_key) VALUES ('rls-a','request','rls-pair','rls-task','x','x','x','sent')""")
                    assert conn.execute("SELECT 1 FROM agent_notifications WHERE dedupe_key='sent'").fetchone() is None
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        conn.execute("""INSERT INTO agent_notifications(user_id,kind,task_id,title,content,created_at,dedupe_key)
                            VALUES('rls-a','request','rls-task','x','x','x','wrong-session')""")
                    assert conn.execute("SELECT count(*) FROM model_calls WHERE user_id IS NULL").fetchone()[0] == 0
                    with pytest.raises(psycopg.errors.UniqueViolation), conn.raw.transaction():
                        conn.execute("""INSERT INTO model_calls(id,user_id,provider,model,usage,created_at)
                            VALUES(?,'rls-b','duplicate','fixture','{}','x')""", (call_id,))
                    from avatar.models.usage import insert_usage
                    insert_usage(conn, 'rls-a', 'fixture', 'model', '{}', 'x', caller_id='rls-b')
                    assert conn.execute("SELECT 1 FROM model_calls WHERE user_id='rls-a'").fetchone() is None
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        insert_usage(conn, 'rls-a', 'fixture', 'model', '{}', 'x', caller_id='rls-a')
                    assert conn.execute("UPDATE model_settings SET updated_at='denied' WHERE user_id='rls-a'").rowcount == 0
                    conn.raw.execute(sql.SQL('DELETE FROM {}').format(table_identifier(a)))
                    insert(conn, b, 'rls-b')
                    raise RuntimeError('rollback the new table and user identity')
                with database.connect() as conn:
                    assert conn.raw.info.backend_pid == pid
                    assert conn.raw.execute(paths(a)).fetchall() == []
                    assert conn.execute('SELECT count(*) FROM chat_message_tables').fetchone()[0] == 0
                    visible = conn.execute("SELECT record_kind,record_id FROM avatar_user_data ORDER BY record_kind").fetchall()
                    assert [tuple(row) for row in visible] == [
                        ('attachments',None), ('file_rag_documents',None), ('file_rag_nodes',None),
                        ('rag_lexical_records','public'), ('rag_vector_records','public')]
                    assert conn.execute('SELECT avatar_available_entity_port(22100,22102)').fetchone()[0] is None
                    with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.raw.transaction():
                        insert(conn, a, 'rls-a')
                with account_database_access('rls-b'), database.connect(write=True) as conn:
                    for table in ('rag_lexical_records', 'rag_vector_records'):
                        assert [row[0] for row in conn.execute(f"SELECT record_id FROM {table}")] == ['public']
                        assert conn.execute(f"DELETE FROM {table}").rowcount == 0
                    assert load_blob(conn, owner_a, 'synthetic', 'archive') is None
                    assert conn.execute("SELECT count(*) FROM everos_queue").fetchone()[0] == 0
                    assert conn.raw.execute(sql.SQL("SELECT count(*) FROM {} WHERE record_kind='everos_queue'")
                                            .format(table_identifier(a))).fetchone() == (0,)
                    b = ensure_user_table(conn, 'rls-b')
                    insert(conn, b, 'rls-b')
                    assert conn.raw.execute(paths(b)).fetchall() == [('rls-b',)]
                    assert conn.raw.execute(paths(a)).fetchall() == []
                with account_database_access('rls-a'), database.connect() as conn:
                    assert conn.raw.execute(paths(b)).fetchall() == []
                    assert conn.raw.execute(paths(a)).fetchall() == [('rls-a',)]
                with service_database_access(), database.connect() as conn:
                    assert conn.raw.execute(paths(b)).fetchall() == [('rls-b',)]
                    assert conn.execute("SELECT user_id FROM model_calls WHERE id=?", (call_id,)).fetchone()[0] is None
                    assert conn.execute("SELECT user_id FROM audit_events WHERE action='private system event'").fetchone()[0] is None


                from avatar.conversation.collaboration.dialogues import AgentDialogues
                from avatar.files.conversation.attachments import ChatFiles

                database.data_dir = tmp_path
                files = ChatFiles(database)
                dialogues = AgentDialogues(database, SimpleNamespace(chat_files=files))
                for bulk in (False, True):
                    session_id = f'files-{int(bulk)}'
                    counterpart = 'rls-c' if bulk else 'rls-b'
                    with service_database_access(), database.connect(write=True) as conn:
                        conn.execute("""INSERT INTO agent_peer_sessions
                            (id,left_user_id,right_user_id,creator_id,accepted,created_at,updated_at)
                            VALUES (?,'rls-a',?,'rls-a',1,'x','x')""", (session_id, counterpart))
                        conn.execute("""INSERT INTO agent_session_members(session_id,user_id)
                            VALUES (?,'rls-a'),(?,?)""", (session_id, session_id, counterpart))
                        workspace = dialogues.resources.workspace(conn, 'rls-a', session_id)
                        conn.execute("""INSERT INTO chat_files(id,user_id,conversation_id,filename,
                            content_type,size,extraction_status,created_at)
                            VALUES (?,'rls-a',?,'shared.txt','text/plain',1,'ready','x')""", (session_id, workspace))
                    original = files.directory.path('rls-a', workspace, session_id + '.blob')
                    original.write_bytes(b'x')
                    for owner, retained in (('rls-a', True), (counterpart, False)):
                        with account_database_access(owner):
                            if bulk:
                                assert dialogues.dismiss_all_history({'id': owner})['sessions'] == 1
                            else:
                                assert dialogues.clear_session({'id': owner}, session_id, hide=True)['cleared']
                        assert original.exists() is retained
                    with service_database_access(), database.connect() as conn:
                        assert conn.execute("SELECT 1 FROM agent_shared_workspaces WHERE scope_id=?", (session_id,)).fetchone() is None

                from avatar.conversation.collaboration.inbox import AgentInbox
                from avatar.core.migrations.activity_records import install_activity_access

                with admin.transaction():
                    admin.execute("UPDATE users SET role='admin' WHERE id='rls-c'")
                    admin.execute("""
                        INSERT INTO audit_events(user_id,actor,action,detail,created_at,actor_id)
                        VALUES ('rls-a','a','提交创建审核','资料修改于 x','2026-01-01','rls-a'),
                               ('rls-a','a','private applicant event','private applicant event','2026-01-01','rls-a')
                    """)
                with admin.transaction():
                    admin.execute("""
                        INSERT INTO agent_activity_cursors(user_id,admin,activity_snapshot)
                        VALUES ('rls-c',1,pg_current_snapshot())
                    """)
                    admin.execute("DELETE FROM data_migrations WHERE name='audit-pending-review-visibility-v1'")
                    install_activity_access(admin)
                inbox = AgentInbox(database)
                with account_database_access('rls-c'):
                    pending = inbox.list('rls-c', category='request')['items']
                    assert [item['title'] for item in pending] == ['提交创建审核']
                    assert inbox.list('rls-c', search='private applicant event')['total'] == 0
                with account_database_access('rls-b'):
                    assert inbox.list('rls-b', category='request')['total'] == 0
                    with database.connect() as conn:
                        assert conn.execute("SELECT avatar_review_request_visible('rls-a','提交创建审核','资料修改于 x')").fetchone()[0] is False
                admin.execute("UPDATE profile_submissions SET status='approved' WHERE id='review-a'")
                with account_database_access('rls-c'):
                    assert inbox.list('rls-c', category='request')['total'] == 0

            with admin.transaction():
                remove_row_security(admin, runtime, worker)
                assert admin.execute("SELECT to_regprocedure('avatar_visible_rag_records()') IS NULL").fetchone() == (True,)
                assert admin.execute('''SELECT COUNT(*) FROM pg_proc p CROSS JOIN unnest(%s::name[]) AS app_role
                    WHERE p.pronamespace=current_schema()::regnamespace AND p.prosecdef
                      AND has_function_privilege(app_role,p.oid,'EXECUTE')''', ([runtime, worker],)).fetchone() == (0,)
                admin.execute("""INSERT INTO agent_dialogues(id,user_id,own_aic,target_user_id,target_aic,
                    objective,request_id,created_at,updated_at)
                    VALUES('rollback-task','rls-a','a','rls-b','b','x','x','x','x')""")
                admin.execute("""INSERT INTO agent_dialogue_messages(dialogue_id,turn,speaker_aic,speaker_name,content,usage,created_at)
                    VALUES('rollback-task',1,'x','x','text','{}','x')""")
                assert admin.execute("UPDATE agent_dialogue_messages SET state='sent' WHERE dialogue_id='rollback-task'").rowcount == 1
                assert (admin.execute(paths(a)).fetchall(), admin.execute(paths(b)).fetchall()) == (
                    [('rls-a',)], [('rls-b',)])
        finally:
            for role in (worker, runtime):
                exists = admin.execute('SELECT EXISTS(SELECT FROM pg_roles WHERE rolname=%s)', (role,)).fetchone()[0]
                if exists:
                    admin.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
            admin.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(roles))
