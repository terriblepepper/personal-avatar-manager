"""Consolidate typed personal records in the existing account message partitions."""
from psycopg import sql

from avatar.core.migrations import diagram_record_types as diagrams
from avatar.core.migrations import loop_record_types as loop, submission_record_types as submission, soul_build_types as builds
from avatar.core.migrations import chat_reference_types as refs, session_skill_types as skills
from avatar.core.migrations import everos_record_types as everos, rag_record_types as rag, usage_record_types as usage
from avatar.core.migrations import aip_record_types as aip, auth_record_types as auth, wire_record_types as wire

from avatar.core.chat_messages import all_user_tables, ensure_user_table, install_message_view
from avatar.core.postgres_helpers import install_model_sources
from avatar.core.migrations import account_record_types as account, identity_record_types as identity, private_record_types as private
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
                'soul_build_id': 'build_id', **private.COLUMN_NAMES, **account.COLUMN_NAMES}
CONVERSATION_RECORDS = frozenset(('chat_pending', 'chat_agent_pauses'))


def _predicate(name, identifier):
    bound = 'id <= -1000' if identifier is None else f'id = {identifier}'
    return f"record_kind = '{name}' AND {bound}"


def _shape_constraint(*, account_records=False, identity_records=False, wire_records=False, auth_records=False, aip_records=False,
                      everos_records=False, rag_records=False, usage_records=False, chat_references=False, session_skills=False,
                      loop_records=False, submission_records=False, soul_build_records=False, diagram_records=False, extra_business=None):
    layouts = FIELDS | account.FIELDS if account_records else FIELDS
    records = RECORDS | account.RECORDS if account_records else RECORDS
    if identity_records:
        layouts = layouts | identity.FIELDS
        records = records | identity.RECORDS
    optional = private.NULLABLE.union(TOWN_FIELDS, ('visibility',), identity.NULLABLE)
    if wire_records:
        layouts = layouts | wire.FIELDS
        records = records | wire.RECORDS
        optional = optional | wire.NULLABLE
    if auth_records:
        layouts = layouts | auth.FIELDS
        records = records | auth.RECORDS | {auth.LIMIT_KIND: auth.LIMIT_RECORD}
        optional = optional | auth.NULLABLE
    if aip_records:
        layouts = layouts | aip.FIELDS
        records = records | aip.RECORDS
        optional = optional | aip.NULLABLE
    if everos_records:
        layouts = layouts | everos.FIELDS
        records = records | everos.RECORDS
        optional = optional | everos.NULLABLE
    if rag_records:
        layouts = layouts | rag.FIELDS
        records = records | rag.RECORDS
    if usage_records:
        layouts = layouts | usage.FIELDS
        records = records | usage.RECORDS
        optional = optional | usage.NULLABLE
    if chat_references:
        layouts = layouts | refs.FIELDS
        records = records | refs.RECORDS
    if session_skills:
        layouts = layouts | skills.FIELDS
        records = records | skills.RECORDS
    if loop_records:
        layouts = layouts | loop.FIELDS
        records = records | loop.RECORDS
        optional = optional | loop.NULLABLE
    if submission_records:
        layouts = layouts | submission.FIELDS
        records = records | submission.RECORDS
        optional = optional | submission.NULLABLE
    if soul_build_records:
        layouts = layouts | builds.FIELDS
        records = records | builds.RECORDS
        optional = optional | builds.NULLABLE
    if diagram_records:
        layouts = layouts | diagrams.FIELDS
        records = records | diagrams.RECORDS
        optional = optional | diagrams.NULLABLE
    if extra_business:
        extra_fields, extra_records, extra_nullable = extra_business
        layouts = layouts | extra_fields
        records = records | extra_records
        optional = optional | extra_nullable
    branches = ["(record_kind='message' AND id>0 AND channel IS NOT NULL AND role IS NOT NULL "
                "AND content IS NOT NULL AND created_at IS NOT NULL AND "
                + ' AND '.join(f'{field} IS NULL' for field in layouts) + ')']
    for name, (identifier, fields, _, condition) in records.items():
        columns = fields.split()
        required = [f'{field} IS NOT NULL' for field in columns if field not in optional]
        omitted = set(layouts) - set(columns)
        if name in MODEL_CONFIGS:
            omitted.remove('source_xmin')
        if 'created_at' not in columns:
            omitted.add('created_at')
        omitted_columns = sorted(omitted)
        nulls = ['num_nonnulls(' + ','.join(omitted_columns[start:start + 100]) + ')=0'
                 for start in range(0, len(omitted_columns), 100)]
        branches.append('(' + ' AND '.join([_predicate(name, identifier), *required, *nulls]
                        + ([f'({condition})'] if condition else [])
                        + ['channel IS NULL', 'role IS NULL', 'content IS NULL',
                           'conversation_id IS NULL', 'responder_aic IS NULL', 'responder_name IS NULL',
                           "profile_modified_at=''", "tool_events='[]'", "used_skills='[]'", "task_event='{}'"]) + ')')
    return ' OR '.join(branches)


def install_user_data_parent(connection, *, soul_builds=False, business_records=False):
    columns = ', '.join(f'{field} {kind}' for field, kind in FIELDS.items())
    if not soul_builds:
        connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS avatar_soul_build_owner ON soul_builds(user_id,id)')
    connection.execute('CREATE SEQUENCE IF NOT EXISTS avatar_user_record_id_seq AS bigint INCREMENT -1 START -1000')
    if not business_records:
        connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS chat_conversations_owner_key ON chat_conversations(user_id,id)')
    chat_reference = ('' if business_records else 'FOREIGN KEY(user_id,pending_conversation) REFERENCES '
                      'chat_conversations(user_id,id) ON DELETE CASCADE,')
    soul_reference = '' if soul_builds else 'FOREIGN KEY(user_id,soul_build_id) REFERENCES soul_builds(user_id,id),'
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {PARENT} (
        id bigint NOT NULL DEFAULT nextval('chat_messages_id_seq'), user_id text NOT NULL,
        channel text, role text, content text, created_at text, profile_modified_at text NOT NULL DEFAULT '',
        conversation_id text, responder_aic text, responder_name text, tool_events text NOT NULL DEFAULT '[]',
        used_skills text NOT NULL DEFAULT '[]', task_event text NOT NULL DEFAULT '{{}}',
        record_kind text NOT NULL DEFAULT 'message', {columns},
        PRIMARY KEY(user_id,id), UNIQUE(user_id,path), UNIQUE(user_id,record_kind,collection,record_id),
        UNIQUE(user_id,record_kind,pending_conversation), UNIQUE(user_id,kind,signature,digest),
        {soul_reference}
        {chat_reference}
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


def _copy_records(connection, table, owner, fields, identifier, *, source=None):
    names = COLUMN_NAMES | identity.COLUMN_NAMES if table in identity.RECORDS else COLUMN_NAMES
    if table in wire.RECORDS:
        names = wire.COLUMN_NAMES
    if table in aip.RECORDS:
        names = aip.COLUMN_NAMES
    if table in everos.RECORDS:
        names = everos.COLUMN_NAMES
    if table in rag.RECORDS:
        names = rag.COLUMN_NAMES[table]
    if table in usage.RECORDS:
        names = usage.COLUMN_NAMES
    if table in refs.RECORDS:
        names = refs.COLUMN_NAMES
    if table in skills.RECORDS:
        names = skills.COLUMN_NAMES
    if table in loop.RECORDS:
        names = loop.COLUMN_NAMES
    if table in submission.RECORDS:
        names = submission.COLUMNS
    if table == builds.TABLE:
        names = builds.COLUMNS
    if table == diagrams.TABLE:
        names = diagrams.COLUMNS
    if table == 'knowledge_asset_updates':
        connection.execute('ALTER TABLE knowledge_asset_updates ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0')
    fields = fields + (('source_xmin',) if table in MODEL_CONFIGS else ())
    if table == 'agent_dialogue_controls':
        names = names | account.DIALOGUE_ID
    source_fields = [sql.SQL('old.xmin::text') if field == 'source_xmin'
                     else sql.Identifier('old', names.get(field, field))
                     for field in fields]
    columns = sql.SQL(',').join(map(sql.Identifier, ('user_id', *fields)))
    if source is not None:
        origin = source.format(sql.SQL(',').join(source_fields))
    elif table == 'chat_agent_pauses':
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
    split_views = account.RECORDS.keys() | identity.RECORDS.keys() | rag.RECORDS.keys() | refs.RECORDS.keys() | skills.RECORDS.keys() | builds.RECORDS.keys() | diagrams.RECORDS.keys()
    for table, (identifier, fields, defaults, _) in records.items():
        owner = 'user_id AS owner_id' if table in ('town_access_limits','town_visitor_requests') else 'user_id'
        names = COLUMN_NAMES
        if table in identity.RECORDS:
            names = names | identity.COLUMN_NAMES
        if table == 'agent_dialogue_controls':
            names = names | account.DIALOGUE_ID
        if table in rag.RECORDS:
            names = rag.COLUMN_NAMES[table]
        if table in refs.RECORDS:
            names = refs.COLUMN_NAMES
        if table == skills.TABLE:
            names = skills.COLUMN_NAMES
        if table == builds.TABLE:
            names = builds.COLUMNS
        if table == diagrams.TABLE:
            names = diagrams.COLUMNS
        projections = [f'{column} AS {names[column]}'
                       if column in names else column for column in fields.split()]
        if table in account.RECORDS:
            projections.insert(account.OWNER_OFFSET.get(table, 0), owner)
        elif table != 'agent_protocol_controls':
            projections.insert(int(table in CONVERSATION_RECORDS | private.OWNER_SECOND | {builds.TABLE, diagrams.TABLE}), owner)
        if table == 'model_artifact_cache':
            projections.append('octet_length(value)::bigint AS byte_size')
        # Keep storage defaults available to the updatable view without changing SELECT *.
        business = ', '.join(column.rsplit(' AS ', 1)[-1] for column in projections)
        write_view = account.WRITE_VIEW_PREFIX + table if table in split_views else table
        if table in refs.RECORDS:
            business = ', '.join(refs.COLUMN_NAMES[field] for field in fields.split())
        if table == skills.TABLE:
            projections.append('chat_skill_key_kind AS skill_kind')
            business = ', '.join(skills.COLUMN_NAMES[field] for field in fields.split()) + ', skill_kind'
        storage_id = 'storage_id' if 'id' in projections or any(
            projection.endswith(' AS id') for projection in projections) else 'id'
        projections.extend(('id' if storage_id=='id' else 'id AS storage_id', 'record_kind'))
        if table in rag.RECORDS or table == skills.TABLE:
            projections.append('xmin')
        if table in ('active_souls','agent_skills','material_folders',builds.TABLE):
            projections.append('xmin::text AS row_version')
        connection.execute(f"""CREATE OR REPLACE VIEW {write_view} WITH (security_invoker=true) AS
            SELECT {', '.join(projections)}
            FROM {PARENT} WHERE {_predicate(table, identifier)} WITH LOCAL CHECK OPTION""")
        record_id = "nextval('avatar_user_record_id_seq')" if identifier is None else str(identifier)
        for column, value in {'record_kind': f"'{table}'", storage_id: record_id, **defaults}.items():
            connection.execute(f'ALTER VIEW {write_view} ALTER COLUMN {column} SET DEFAULT {value}')
        if write_view != table:
            connection.execute(f'''CREATE OR REPLACE VIEW {table} WITH (security_invoker=true) AS
                SELECT {business} FROM {write_view}''')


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


def install_global_text_key(connection, schema, table, field):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_{table}_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF NEW.{field}=OLD.{field} THEN RETURN NULL; END IF;
                DELETE FROM {KEY_TABLE} WHERE (record_kind,business_key,user_id,storage_id)=
                    (OLD.record_kind,OLD.{field},OLD.user_id,OLD.id);
            END IF;
            INSERT INTO {KEY_TABLE} VALUES(NEW.record_kind,NEW.{field},NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_register_{table}_key() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_register_{table}_key
        AFTER INSERT OR UPDATE OF {field} ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind='{table}') EXECUTE FUNCTION avatar_register_{table}_key()""")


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


def account_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (account.MIGRATION,)).fetchone()
            is not None)


def _install_account_record_keys(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"""ALTER TABLE {KEY_TABLE}
        DROP CONSTRAINT avatar_user_record_keys_user_id_storage_id_key,
        ADD UNIQUE(user_id,storage_id,record_kind)""")
    values = sql.SQL(',').join(
        sql.SQL('({},{},NEW.{}::text)').format(sql.Literal(kind), sql.Literal(key), sql.Identifier(field))
        for kind, keys in account.GLOBAL_KEYS.items() for key, field in keys.items()
    )
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_register_account_record_keys() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE k record;
        BEGIN
            FOR k IN SELECT key_kind,key_value FROM (VALUES {}) AS keys(kind,key_kind,key_value)
                WHERE keys.kind=NEW.record_kind
            LOOP
                IF TG_OP='INSERT' THEN
                    INSERT INTO avatar_user_record_keys VALUES(k.key_kind,k.key_value,NEW.user_id,NEW.id);
                ELSIF NOT EXISTS (SELECT FROM avatar_user_record_keys
                    WHERE (record_kind,business_key,user_id,storage_id)=(k.key_kind,k.key_value,NEW.user_id,NEW.id)) THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='user record business key is immutable';
                END IF;
            END LOOP;
            RETURN NULL;
        END $body$
    """).format(schema, values))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_account_record_keys() FROM PUBLIC')
    columns = ','.join(field for keys in account.GLOBAL_KEYS.values() for field in keys.values())
    kinds = ','.join(sql.Literal(kind).as_string(connection) for kind in account.GLOBAL_KEYS)
    connection.execute(f"""CREATE TRIGGER avatar_register_account_record_keys AFTER INSERT OR UPDATE OF {columns}
        ON {PARENT} FOR EACH ROW WHEN (NEW.record_kind IN ({kinds}))
        EXECUTE FUNCTION avatar_register_account_record_keys()""")


def migrate_account_records(connection):
    if not first_migration(connection, account.MIGRATION):
        return
    connection.execute(sql.SQL('LOCK TABLE avatar_user_data,{} IN ACCESS EXCLUSIVE MODE')
                       .format(sql.SQL(',').join(map(sql.Identifier, account.RECORDS))))
    for (owner,) in connection.execute('SELECT id FROM users ORDER BY id').fetchall():
        ensure_user_table(connection, owner)
    columns = ','.join(f'ADD COLUMN {column} {kind}' for column, kind in account.FIELDS.items())
    required = ','.join(sql.Literal(kind).as_string(connection) for kind in account.RECORDS
                        if kind not in account.CASCADE_OWNER)
    cascading = ','.join(sql.Literal(kind).as_string(connection) for kind in account.CASCADE_OWNER)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN account_record_owner text GENERATED ALWAYS AS
            (CASE WHEN record_kind IN ({required}) THEN user_id END) STORED REFERENCES users(id),
        ADD COLUMN cascading_record_owner text GENERATED ALWAYS AS
            (CASE WHEN record_kind IN ({cascading}) THEN user_id END) STORED REFERENCES users(id) ON DELETE CASCADE,
        ADD FOREIGN KEY(peer_user_id) REFERENCES users(id) ON DELETE CASCADE,
        ADD FOREIGN KEY(preview_actor_id) REFERENCES users(id),
        ADD FOREIGN KEY(receipt_task_id) REFERENCES agent_dialogues(id) ON DELETE CASCADE,
        ADD FOREIGN KEY(input_task_id) REFERENCES agent_dialogues(id) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({_shape_constraint(account_records=True)})""")
    _install_account_record_keys(connection)
    indexes = (
        ('account_identity_change_old', 'user_id,old_aic', 'old_aic IS NOT NULL', False),
        ('account_identity_change_new', 'user_id,new_aic', 'new_aic IS NOT NULL', False),
        ('account_identity_job', 'user_id,identity_job_id', 'identity_job_id IS NOT NULL', True),
        ('account_identity_job_busy', 'user_id', "identity_job_status IN ('queued','running','waiting')", True),
        ('account_identity_preview', 'preview_token_hash', 'preview_token_hash IS NOT NULL', False),
        ('account_identity_preview_actor', 'preview_actor_id', 'preview_actor_id IS NOT NULL', False),
        ('account_request_key', 'user_id,receipt_scope,receipt_request_id', 'receipt_scope IS NOT NULL', True),
        ('account_control_key', 'user_id,receipt_task_id,receipt_request_id', "record_kind='agent_dialogue_controls'", True),
        ('account_request_task', 'receipt_task_id,receipt_scope', 'receipt_task_id IS NOT NULL', False),
        ('account_peer_consent', 'user_id,peer_user_id', 'peer_user_id IS NOT NULL', True),
        ('account_peer_consent_peer', 'peer_user_id', 'peer_user_id IS NOT NULL', False),
        ('account_material_folder', 'user_id,material_path', 'material_path IS NOT NULL', True),
        ('account_pending_input_key', 'user_id,input_task_id,input_request_id', 'input_task_id IS NOT NULL', True),
        ('account_pending_input_task', 'input_task_id,pending_input_id', 'input_task_id IS NOT NULL', False),
        ('account_pending_input_id', 'pending_input_id', 'pending_input_id IS NOT NULL', False),
    )
    for name, fields, condition, unique in indexes:
        connection.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {PARENT}({fields}) WHERE {condition}")
    connection.execute('ALTER SEQUENCE agent_pending_inputs_id_seq OWNED BY NONE')
    for table, (identifier, fields, _, _) in account.RECORDS.items():
        _copy_records(connection, table, 'user_id', tuple(fields.split()), identifier)
    for table in account.RECORDS:
        connection.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(table)))
    _install_views(connection, account.RECORDS)
    connection.execute('''CREATE FUNCTION avatar_preserve_pending_input() RETURNS trigger
        LANGUAGE plpgsql AS $body$ BEGIN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='pending input content and task are immutable';
        END $body$''')
    connection.execute(f'''CREATE TRIGGER avatar_preserve_pending_input
        BEFORE UPDATE OF input_task_id,input_request_id,input_message,skill_commands,removed_skills ON {PARENT}
        FOR EACH ROW WHEN (OLD.record_kind='agent_pending_inputs' AND
            (OLD.input_task_id,OLD.input_request_id,OLD.input_message,OLD.skill_commands,OLD.removed_skills)
            IS DISTINCT FROM
            (NEW.input_task_id,NEW.input_request_id,NEW.input_message,NEW.skill_commands,NEW.removed_skills))
        EXECUTE FUNCTION avatar_preserve_pending_input()''')


def install_port_lookup(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_available_entity_port(first_port bigint,last_port bigint) RETURNS bigint
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF to_regclass('avatar_rls_configuration') IS NOT NULL
                AND nullif(current_setting('avatar.user_id', true), '') IS NULL THEN
                IF EXISTS (SELECT FROM avatar_rls_configuration WHERE runtime_role=session_user) THEN
                    RETURN NULL;
                END IF;
            END IF;
            RETURN (
                WITH allocated AS MATERIALIZED (
                    SELECT business_key::bigint AS port FROM avatar_user_record_keys
                    WHERE record_kind='avatar_entity_ports'
                ), candidates AS (
                    SELECT greatest(first_port,1024) AS port
                    UNION ALL
                    SELECT port+1 FROM allocated WHERE port>=greatest(first_port,1024)
                )
                SELECT min(c.port) FROM candidates c
                WHERE c.port<=least(last_port,65535)
                  AND NOT EXISTS (SELECT FROM allocated a WHERE a.port=c.port)
            );
        END
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_available_entity_port(bigint,bigint) FROM PUBLIC')
