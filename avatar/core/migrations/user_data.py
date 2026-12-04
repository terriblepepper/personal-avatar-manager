"""Consolidate typed personal records in the existing account message partitions."""
from psycopg import sql

from avatar.core.chat_messages import all_user_tables, ensure_user_table, install_message_view
from avatar.core.postgres_helpers import install_model_sources
from avatar.core.migrations import private_record_types as private
from avatar.core.schema.performance import first_migration

MIGRATION = 'user-data-partitions-v1'
PARENT = 'avatar_user_data'
FIELDS = {
    'max_rounds': 'bigint',
    'document': 'text',
    'updated_at': 'text',
    'revision': 'text',
    'error': 'text',
    'attempts': 'integer',
    'model_config': 'text',
    'config': 'text',
    'epoch': 'text',
    'last_served': 'double precision',
    'visitor_daily_limit': 'bigint',
    'total_daily_limit': 'bigint',
    'path': 'text',
    'caption': 'text',
    'collection': 'text',
    'record_id': 'text',
    'source_xmin': 'text',
    'last_event': 'bigint',
    'admin': 'bigint',
    'source': 'text',
    'file_id': 'text',
    'delete_after': 'double precision',
    'pending_conversation': 'text',
    'pause_id': 'text',
    'snapshot': 'text',
    'pending_updated_at': 'double precision',
    'soul_build_id': 'text',
    'kind': 'text',
    'signature': 'text',
    'digest': 'text',
    'source_hash': 'text',
    'value': 'bytea',
    **private.FIELDS,
}
# Stable negative identifiers for singleton records. Collection records use their own negative sequence.
# Each tuple keeps the old view's column order, defaults, and value constraints.
RECORDS = {
    'agent_dialogue_preferences': (-1, 'max_rounds', {'max_rounds': '10'}, 'max_rounds BETWEEN 1 AND 1000'),
    'style_learning_memory': (-2, 'document updated_at', {}, ''),
    'knowledge_collections': (-3, 'updated_at', {}, ''),
    'knowledge_asset_updates': (-4, 'revision error updated_at attempts', {'error': "''", 'attempts': '0'}, ''),
    'attachment_collections': (-5, 'updated_at', {}, ''),
    'agent_skill_collections': (-6, 'updated_at', {}, ''),
    'file_rag_epochs': (-7, 'epoch', {}, ''),
    'rag_schedule_users': (-8, 'last_served', {'last_served': '0'}, ''),
    'model_settings': (-9, 'model_config updated_at', {'model_config': "'{}'"}, ''),
    'embedding_settings': (-10, 'config updated_at', {}, ''),
    'town_access_limits': (-11, 'visitor_daily_limit total_daily_limit', {},
                           'visitor_daily_limit BETWEEN 0 AND 9007199254740991 AND '
                           'total_daily_limit BETWEEN 0 AND 9007199254740991'),
    'knowledge_folders': (None, 'path caption', {'caption': "''"}, ''),
    'record_dismissals': (None, 'collection record_id created_at', {}, ''),
    'agent_activity_cursors': (-12, 'last_event admin', {'last_event': '0', 'admin': '0'}, ''),
    'file_rag_gc': (None, 'source file_id collection record_id delete_after', {}, ''),
    'chat_pending': (None, 'pending_conversation snapshot pending_updated_at', {}, ''),
    'chat_agent_pauses': (None, 'pending_conversation pause_id document', {}, ''),
    'active_souls': (-13, 'soul_build_id', {}, ''),
    'model_artifact_cache': (None, 'kind signature digest source_hash value updated_at', {'source_hash': "''"}, ''),
    **private.RECORDS,
}
MODEL_CONFIGS = {'model_settings', 'embedding_settings'}
PEER_METADATA = ('agent_dialogue_preferences', 'attachment_collections', 'agent_skill_collections', 'active_souls')
TOWN_FIELDS = ('visitor_daily_limit', 'total_daily_limit')
COLUMN_NAMES = {'pending_conversation': 'conversation_id', 'pending_updated_at': 'updated_at',
                'soul_build_id': 'build_id', **private.COLUMN_NAMES}
CONVERSATION_RECORDS = frozenset(('chat_pending', 'chat_agent_pauses'))


def _predicate(name, identifier):
    bound = 'id <= -1000' if identifier is None else f'id = {identifier}'
    return f"record_kind = '{name}' AND {bound}"


def _shape_constraint():
    branches = ["(record_kind='message' AND id>0 AND channel IS NOT NULL AND role IS NOT NULL "
                "AND content IS NOT NULL AND created_at IS NOT NULL AND "
                + ' AND '.join(f'{field} IS NULL' for field in FIELDS) + ')']
    for name, (identifier, fields, _, condition) in RECORDS.items():
        columns = fields.split()
        required = [f'{field} IS NOT NULL' for field in columns if field not in TOWN_FIELDS and field not in private.NULLABLE]
        omitted = set(FIELDS) - set(columns)
        if name in MODEL_CONFIGS:
            omitted.remove('source_xmin')
        if 'created_at' not in columns:
            omitted.add('created_at')
        nulls = ['num_nonnulls(' + ','.join(sorted(omitted)) + ')=0']
        branches.append('(' + ' AND '.join([_predicate(name, identifier), *required, *nulls]
                        + ([f'({condition})'] if condition else [])
                        + ['channel IS NULL', 'role IS NULL', 'content IS NULL',
                           'conversation_id IS NULL', 'responder_aic IS NULL', 'responder_name IS NULL',
                           "profile_modified_at=''", "tool_events='[]'", "used_skills='[]'", "task_event='{}'"]) + ')')
    return ' OR '.join(branches)


def install_user_data_parent(connection):
    columns = ', '.join(f'{field} {kind}' for field, kind in FIELDS.items())
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS avatar_soul_build_owner ON soul_builds(user_id,id)')
    connection.execute('CREATE SEQUENCE IF NOT EXISTS avatar_user_record_id_seq AS bigint INCREMENT -1 START -1000')
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS chat_conversations_owner_key ON chat_conversations(user_id,id)')
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {PARENT} (
        id bigint NOT NULL DEFAULT nextval('chat_messages_id_seq'), user_id text NOT NULL,
        channel text, role text, content text, created_at text, profile_modified_at text NOT NULL DEFAULT '',
        conversation_id text, responder_aic text, responder_name text, tool_events text NOT NULL DEFAULT '[]',
        used_skills text NOT NULL DEFAULT '[]', task_event text NOT NULL DEFAULT '{{}}',
        record_kind text NOT NULL DEFAULT 'message', {columns},
        PRIMARY KEY(user_id,id), UNIQUE(user_id,path), UNIQUE(user_id,record_kind,collection,record_id),
        UNIQUE(user_id,record_kind,pending_conversation), UNIQUE(user_id,kind,signature,digest),
        FOREIGN KEY(user_id,soul_build_id) REFERENCES soul_builds(user_id,id),
        FOREIGN KEY(user_id,pending_conversation) REFERENCES chat_conversations(user_id,id) ON DELETE CASCADE,
        CONSTRAINT avatar_user_record_shape CHECK ({_shape_constraint()})
    ) PARTITION BY LIST (user_id)""")
    connection.execute(f"""CREATE INDEX IF NOT EXISTS avatar_user_cache_recent
        ON {PARENT}(user_id,updated_at DESC,kind,signature,digest) WHERE record_kind='model_artifact_cache'""")
    connection.execute(f"""CREATE INDEX IF NOT EXISTS avatar_user_data_gc_due ON {PARENT}(delete_after)
        WHERE record_kind='file_rag_gc'""")
    connection.execute("""CREATE OR REPLACE FUNCTION avatar_validate_user_record_update() RETURNS trigger
        LANGUAGE plpgsql AS $body$ BEGIN
            IF (NEW.user_id,NEW.id,NEW.record_kind) IS DISTINCT FROM (OLD.user_id,OLD.id,OLD.record_kind) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='user record identity is immutable';
            END IF;
            NEW.source_xmin=NULL;
            RETURN NEW;
        END $body$""")
    connection.execute(f"""CREATE OR REPLACE TRIGGER avatar_validate_user_record_update
        BEFORE UPDATE ON {PARENT} FOR EACH ROW WHEN (
            (NEW.user_id,NEW.id,NEW.record_kind) IS DISTINCT FROM (OLD.user_id,OLD.id,OLD.record_kind)
            OR OLD.source_xmin IS NOT NULL OR NEW.source_xmin IS NOT NULL)
        EXECUTE FUNCTION avatar_validate_user_record_update()""")


def _attach_existing(connection, schema, owner, name):
    table = sql.Identifier(schema, name)
    if connection.execute('SELECT relispartition FROM pg_class WHERE oid=%s::regclass',
                          (table.as_string(connection),)).fetchone()[0]:
        return
    connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(table))
    if connection.execute(sql.SQL('SELECT 1 FROM {} WHERE id<=0 LIMIT 1').format(table)).fetchone():
        raise RuntimeError('Existing message IDs overlap with personal record IDs')
    # The historical message check becomes part of the parent row-shape constraint.
    additions = [sql.SQL('ADD COLUMN record_kind text NOT NULL DEFAULT {}').format(sql.Literal('message'))]
    additions.extend(sql.SQL('ADD COLUMN {} {}').format(sql.Identifier(field), sql.SQL(kind))
                     for field, kind in FIELDS.items())
    additions.extend(sql.SQL('ALTER COLUMN {} DROP NOT NULL').format(sql.Identifier(field))
                     for field in ('channel', 'role', 'content', 'created_at'))
    additions.append(sql.SQL(f'ADD CONSTRAINT avatar_user_record_shape CHECK ({_shape_constraint()})'))
    connection.execute(sql.SQL('ALTER TABLE {} {}').format(table, sql.SQL(', ').join(additions)))
    connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}')
                       .format(table, sql.Identifier(name + '_pkey')))
    connection.execute(sql.SQL('ALTER TABLE {} ATTACH PARTITION {} FOR VALUES IN ({})')
                       .format(sql.Identifier(schema, PARENT), table, sql.Literal(owner)))
    install_message_view(connection, schema, name)


def _legacy_table(connection, table):
    return connection.execute("""SELECT relkind FROM pg_class
        WHERE relnamespace=current_schema()::regnamespace AND relname=%s""", (table,)).fetchone() == ('r',)


def _copy_records(connection, table, owner, fields, identifier):
    if table == 'knowledge_asset_updates':
        connection.execute('ALTER TABLE knowledge_asset_updates ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0')
    fields = fields + (('source_xmin',) if table in MODEL_CONFIGS else ())
    source_fields = [sql.SQL('old.xmin::text') if field == 'source_xmin'
                     else sql.Identifier('old', COLUMN_NAMES.get(field, field))
                     for field in fields]
    columns = sql.SQL(',').join(map(sql.Identifier, ('user_id', *fields)))
    if table == 'chat_agent_pauses':
        origin = sql.SQL('SELECT c.user_id,{} FROM {} old JOIN chat_conversations c ON c.id=old.conversation_id')
        origin = origin.format(sql.SQL(',').join(source_fields), sql.Identifier(table))
    else:
        origin = sql.SQL('SELECT old.{} AS user_id,{} FROM {} old').format(
            sql.Identifier(owner), sql.SQL(',').join(source_fields), sql.Identifier(table))
    target = sql.SQL('SELECT {} FROM avatar_user_data WHERE record_kind={}').format(columns, sql.Literal(table))
    record_id = sql.SQL("nextval('avatar_user_record_id_seq')") if identifier is None else sql.Literal(identifier)
    connection.execute(sql.SQL('INSERT INTO avatar_user_data(id,record_kind,{}) SELECT {},{},old.* FROM ({}) old')
                       .format(columns, record_id, sql.Literal(table), origin))
    mismatch = connection.execute(sql.SQL("""SELECT EXISTS(
        ({} EXCEPT ALL {}) UNION ALL ({} EXCEPT ALL {}))""").format(origin, target, target, origin)).fetchone()[0]
    counts_differ = connection.execute(sql.SQL(
        'SELECT (SELECT count(*) FROM {})<>(SELECT count(*) FROM ({}) copied)'
    ).format(sql.Identifier(table), target)).fetchone()[0]
    if mismatch or counts_differ:
        raise RuntimeError(f'Personal record copy did not match {table}')


def _install_views(connection, records):
    for table, (identifier, fields, defaults, _) in records.items():
        owner = 'user_id AS owner_id' if table in ('town_access_limits','town_visitor_requests') else 'user_id'
        projections = [f'{column} AS {COLUMN_NAMES[column]}'
                       if column in COLUMN_NAMES else column for column in fields.split()]
        projections = [owner, *projections] if table not in CONVERSATION_RECORDS | private.OWNER_SECOND else [
            projections[0], owner, *projections[1:]]
        if table == 'model_artifact_cache':
            projections.append('octet_length(value)::bigint AS byte_size')
        # Internal write columns follow the business fields.
        storage_id = 'storage_id' if table in ('knowledge_assets','agent_skills','agent_intents','agent_notifications') else 'id'
        projections.extend(('id' if storage_id=='id' else 'id AS storage_id', 'record_kind'))
        if table in ('active_souls','agent_skills'):
            projections.append('xmin::text AS row_version')
        connection.execute(f"""CREATE OR REPLACE VIEW {table} WITH (security_invoker=true) AS
            SELECT {', '.join(projections)}
            FROM {PARENT} WHERE {_predicate(table, identifier)} WITH LOCAL CHECK OPTION""")
        record_id = "nextval('avatar_user_record_id_seq')" if identifier is None else str(identifier)
        for column, value in {'record_kind': f"'{table}'", storage_id: record_id, **defaults}.items():
            connection.execute(f'ALTER VIEW {table} ALTER COLUMN {column} SET DEFAULT {value}')


def migrate_user_data(connection):
    if not first_migration(connection, MIGRATION):
        return
    schema = connection.execute('SELECT current_schema()').fetchone()[0]
    first_records = {name: spec for name, spec in RECORDS.items() if name not in private.RECORDS}
    legacy = [table for table in first_records if _legacy_table(connection, table)]
    if legacy:
        connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE')
                           .format(sql.SQL(', ').join(map(sql.Identifier, legacy))))
    for owner, name in all_user_tables(connection):
        _attach_existing(connection, schema, owner, name)
    for (owner,) in connection.execute('SELECT id FROM users ORDER BY id').fetchall():
        ensure_user_table(connection, owner)
    for table in legacy:
        identifier, fields, _, _ = RECORDS[table]
        owner = 'owner_id' if table == 'town_access_limits' else 'user_id'
        _copy_records(connection, table, owner, tuple(fields.split()), identifier)
    install_model_sources(connection)
    for table in legacy:
        connection.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(table)))
    connection.execute('DROP FUNCTION IF EXISTS avatar_trigger_active_soul_owner_insert(), avatar_trigger_active_soul_owner_update()')
    _install_views(connection, first_records)


PRIVATE_MIGRATION = 'user-data-private-records-v2'
KEY_TABLE = 'avatar_user_record_keys'


def private_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (PRIVATE_MIGRATION,)).fetchone()
            is not None)


def _install_record_keys(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"""CREATE TABLE {KEY_TABLE} (
        record_kind text NOT NULL, business_key text NOT NULL, user_id text NOT NULL, storage_id bigint NOT NULL,
        PRIMARY KEY(record_kind,business_key), UNIQUE(user_id,storage_id),
        FOREIGN KEY(user_id,storage_id) REFERENCES {PARENT}(user_id,id) ON DELETE CASCADE
    )""")
    connection.execute(f'REVOKE ALL ON {KEY_TABLE} FROM PUBLIC')
    cases = sql.SQL(' ').join(sql.SQL('WHEN {} THEN NEW.{}::text').format(sql.Literal(kind), sql.Identifier(field))
                             for kind, field in private.GLOBAL_KEYS.items())
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_register_user_record_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE key_value text;
        BEGIN
            key_value := CASE NEW.record_kind {} ELSE NULL END;
            IF key_value IS NULL THEN RETURN NULL; END IF;
            IF TG_OP='UPDATE' THEN
                IF NOT EXISTS (SELECT FROM avatar_user_record_keys k WHERE
                       (k.record_kind,k.business_key,k.user_id,k.storage_id)=
                       (NEW.record_kind,key_value,NEW.user_id,NEW.id)) THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='user record business key is immutable';
                END IF;
                RETURN NULL;
            END IF;
            INSERT INTO avatar_user_record_keys VALUES(NEW.record_kind,key_value,NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema, cases))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_user_record_key() FROM PUBLIC')
    fields = ','.join(private.GLOBAL_KEYS.values())
    kinds = ','.join(sql.Literal(kind).as_string(connection) for kind in private.GLOBAL_KEYS)
    connection.execute(f"""CREATE TRIGGER avatar_register_user_record_key AFTER INSERT OR UPDATE OF {fields}
        ON {PARENT} FOR EACH ROW WHEN (NEW.record_kind IN ({kinds}))
        EXECUTE FUNCTION avatar_register_user_record_key()""")


def migrate_private_records(connection):
    if not first_migration(connection, PRIVATE_MIGRATION):
        return
    connection.execute(f'LOCK TABLE {PARENT} IN ACCESS EXCLUSIVE MODE')
    columns = ','.join(f'ADD COLUMN IF NOT EXISTS {column} {kind}' for column,kind in private.FIELDS.items())
    connection.execute(f'ALTER TABLE {PARENT} {columns}')
    connection.execute(f"""ALTER TABLE {PARENT} DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({_shape_constraint()}),
        ADD FOREIGN KEY(user_id,intent_conversation) REFERENCES chat_conversations(user_id,id) ON DELETE CASCADE,
        ADD FOREIGN KEY(memory_session_id) REFERENCES agent_peer_sessions(id) ON DELETE CASCADE""")
    _install_record_keys(connection)
    indexes = (
        ('private_style_settings', 'user_id,learning_conversation', 'learning_conversation IS NOT NULL', True),
        ('private_style_daily', 'user_id,day', "record_kind='style_learning_runs' AND mode='auto'", True),
        ('private_device', 'user_id,device_hash', 'device_hash IS NOT NULL', True),
        ('private_knowledge_sha', 'user_id,sha256', 'asset_id IS NOT NULL', True),
        ('private_knowledge_source', 'user_id,source_attachment_id', 'asset_id IS NOT NULL', False),
        ('private_login_device', 'user_id,device_hash', 'device_hash IS NOT NULL', True),
        ('private_skill_name', 'user_id,name', 'skill_id IS NOT NULL', True),
        ('private_intent_owner_message', 'user_id,message_id', 'intent_id IS NOT NULL AND message_id IS NOT NULL', False),
        ('private_intent_owner_conversation', 'user_id,intent_conversation', 'intent_id IS NOT NULL', False),
        ('private_memory_task', 'user_id,memory_task_id', 'memory_task_id IS NOT NULL', True),
        ('private_memory_owner_message', 'user_id,source_message_id', 'source_message_id IS NOT NULL', False),
        ('private_memory_session', 'memory_session_id', 'memory_session_id IS NOT NULL', False),
        ('private_notice_dedupe', 'user_id,dedupe_key', 'dedupe_key IS NOT NULL', True),
        ('private_notice_inbox', 'user_id,deleted_at,read_at,notification_id', 'notification_id IS NOT NULL', False),
        ('private_visitor_quota', 'user_id,created_at,visitor_id', 'visitor_id IS NOT NULL', False),
    )
    for name, columns, condition, unique in indexes:
        connection.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {PARENT}({columns}) WHERE {condition}")
    connection.execute('ALTER SEQUENCE agent_notifications_id_seq OWNED BY NONE')
    for table, (identifier, fields, _, _) in private.RECORDS.items():
        connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(sql.Identifier(table)))
        owner = 'owner_id' if table=='town_visitor_requests' else 'user_id'
        _copy_records(connection, table, owner, tuple(fields.split()), identifier)

    connection.execute("""ALTER TABLE chat_session_skills DROP CONSTRAINT IF EXISTS chat_session_skills_skill_id_fkey,
        ADD COLUMN skill_kind text GENERATED ALWAYS AS ('agent_skills'::text) STORED,
        ADD FOREIGN KEY(skill_kind,skill_id)
            REFERENCES avatar_user_record_keys(record_kind,business_key) ON DELETE CASCADE""")
    # Replace only the storage relations. The old names remain typed SQL views.
    for table in private.RECORDS:
        connection.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(table)))
    _install_views(connection, private.RECORDS)
    connection.execute(f"""CREATE TRIGGER avatar_private_intent_message BEFORE INSERT OR UPDATE OF message_id
        ON {PARENT} FOR EACH ROW WHEN (NEW.record_kind='agent_intents')
        EXECUTE FUNCTION avatar_trigger_agent_intent_message_owner()""")
    connection.execute(f"""CREATE TRIGGER avatar_private_memory_message BEFORE INSERT OR UPDATE OF source_message_id
        ON {PARENT} FOR EACH ROW WHEN (NEW.record_kind='agent_task_memories')
        EXECUTE FUNCTION avatar_trigger_task_memory_message_owner()""")
