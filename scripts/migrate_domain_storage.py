"""Offline migration from supported pre-v19 PostgreSQL layouts to native domain tables."""
from dataclasses import dataclass
from hashlib import sha256
import re
from uuid import uuid4

from psycopg import Error, sql
from psycopg.pq import TransactionStatus


class CopyError(RuntimeError):
    """The source cannot be transformed and verified without losing data."""


@dataclass(frozen=True, slots=True)
class CopyReceipt:
    relation: str
    count: int
    sha256: str
    keys_sha256: str


def _set_search_path(connection, schema):
    connection.execute(sql.SQL('SET LOCAL search_path TO {}, pg_temp').format(sql.Identifier(schema)))


def _destination_columns(connection, schema, relation):
    return connection.execute("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),
          t.typname,a.attgenerated,a.attidentity,a.attnotnull,d.oid IS NOT NULL
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid JOIN pg_type t ON t.oid=a.atttypid
        LEFT JOIN pg_attrdef d ON (d.adrelid,d.adnum)=(a.attrelid,a.attnum)
        WHERE n.nspname=%s AND c.relname=%s AND c.relkind IN ('r','p')
          AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""", (schema, relation)).fetchall()


def _primary_key(connection, schema, relation):
    keys = connection.execute("""SELECT a.attname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_index i ON i.indrelid=c.oid AND i.indisprimary
        CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS p(attnum,ordinal)
        JOIN pg_attribute a ON (a.attrelid,a.attnum)=(c.oid,p.attnum)
        WHERE n.nspname=%s AND c.relname=%s AND p.ordinal<=i.indnkeyatts
        ORDER BY p.ordinal""", (schema, relation)).fetchall()
    if not keys:
        raise CopyError(f'Missing destination primary key for {relation}')
    return tuple(name for (name,) in keys)


def _normalized(value, source_type, destination_type, destination_name):
    if destination_name == 'timestamptz':
        if source_type in ('int2', 'int4', 'int8', 'float4', 'float8', 'numeric'):
            return sql.SQL('to_timestamp({}::double precision)').format(value)
        if source_type in ('text', 'varchar', 'bpchar'):
            value = sql.SQL("NULLIF({}, '')").format(value)
    elif destination_name == 'bool' and source_type in ('int2', 'int4', 'int8'):
        # PostgreSQL's native boolean input rejects counter values other than 0/1.
        value = sql.SQL('{}::text').format(value)
    return sql.SQL('({})::{}').format(value, sql.SQL(destination_type))


def _canonical(relation, columns):
    names = sql.SQL(', ').join(map(sql.Identifier, columns))
    return sql.SQL('SELECT to_jsonb(r) AS value FROM (SELECT {} FROM {}) AS r').format(names, relation)


def _different(connection, left, right):
    return connection.execute(sql.SQL("""SELECT EXISTS(
        ({} EXCEPT ALL {}) UNION ALL ({} EXCEPT ALL {}))""").format(left, right, right, left)).fetchone()[0]


def _digest(connection, query):
    digest = sha256()
    ordered = sql.SQL('SELECT value::text FROM ({}) AS data ORDER BY value::text COLLATE "C"').format(query)
    with connection.cursor(name='avatar_migration_hash') as cursor:
        cursor.execute(ordered)
        for (text,) in cursor:
            value = text.encode('utf-8')
            digest.update(len(value).to_bytes(8, 'big'))
            digest.update(value)
    return digest.hexdigest()


def _copy_rows(connection, schema, relation, source):
    with connection.execute(sql.SQL('SELECT * FROM ({}) AS source LIMIT 0').format(source)) as cursor:
        metadata = {column.name: column.type_code for column in cursor.description}
        if len(metadata) != len(cursor.description):
            raise CopyError(f'Duplicate source columns for {relation}')
    types = dict(connection.execute('SELECT oid,typname FROM pg_type WHERE oid=ANY(%s::oid[])',
                                    (list(set(metadata.values())),)).fetchall())
    destination = sql.Identifier(schema, relation)
    keys = _primary_key(connection, schema, relation)
    known, copied, writable, normalized = set(), [], [], []
    for name, type_sql, type_name, generated, identity, required, default in _destination_columns(
        connection, schema, relation,
    ):
        known.add(name)
        if name not in metadata:
            if required and not (default or identity or generated):
                raise CopyError(f'Missing source column {relation}.{name}')
            continue
        expression = _normalized(sql.Identifier('source', name), types[metadata[name]], type_sql, type_name)
        normalized.append(sql.SQL('{} AS {}').format(expression, sql.Identifier(name)))
        copied.append(name)
        if not generated:
            writable.append(name)
    unmapped = set(metadata) - known
    if unmapped:
        raise CopyError(f'Unexpected source columns for {relation}: {", ".join(sorted(unmapped))}')
    if not set(keys) <= set(copied):
        raise CopyError(f'Primary key must be explicitly mapped for {relation}')
    if connection.execute(sql.SQL('SELECT EXISTS (SELECT FROM {})').format(destination)).fetchone()[0]:
        raise CopyError(f'Destination is not empty for {relation}')

    staged = sql.Identifier('expected_' + uuid4().hex)
    connection.execute(sql.SQL('CREATE TEMP TABLE {} ON COMMIT DROP AS SELECT {} FROM ({}) AS source').format(
        staged, sql.SQL(', ').join(normalized), source,
    ))
    columns = sql.SQL(', ').join(map(sql.Identifier, writable))
    connection.execute(sql.SQL('INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE SELECT {} FROM {}').format(
        destination, columns, columns, staged,
    ))
    count, actual = connection.execute(sql.SQL('SELECT (SELECT count(*) FROM {}), (SELECT count(*) FROM {})').format(
        staged, destination,
    )).fetchone()
    if count != actual:
        raise CopyError(f'Row count mismatch for {relation}: {count} expected, {actual} copied')
    expected_content, actual_content = (_canonical(table, copied) for table in (staged, destination))
    expected_keys, actual_keys = (_canonical(table, keys) for table in (staged, destination))
    if _different(connection, expected_keys, actual_keys):
        raise CopyError(f'Primary key mismatch for {relation}')
    if _different(connection, expected_content, actual_content):
        raise CopyError(f'Row content mismatch for {relation}')
    key_hash = _digest(connection, expected_keys)
    content_hash = _digest(connection, expected_content)
    if key_hash != _digest(connection, actual_keys) or content_hash != _digest(connection, actual_content):
        raise CopyError(f'SHA-256 mismatch for {relation}')
    connection.execute(sql.SQL('DROP TABLE {}').format(staged))
    return CopyReceipt(relation, count, content_hash, key_hash)


# Only logical relations and explicitly listed physical fields are authoritative.
_RENAMED_TABLES = {
    'sessions': 'account_sessions',
    'oidc_identities': 'account_oidc_identities',
    'oidc_identity_links': 'account_oidc_links',
    'platform_bindings': 'account_platform_bindings',
    'platform_entry_tokens': 'account_platform_entry_tokens',
    'provision_jobs': 'account_provision_jobs',
    'oidc_login_states': 'account_oidc_login_states',
    'login_devices': 'account_login_devices',
    'identity_migration_previews': 'account_identity_migration_previews',
    'profile_records': 'profiles',
    'avatar_records': 'avatars',
    'rag_publications': 'file_rag_publications',
    'chat_pending': 'conversation_pending_archive',
    'settings': 'system_settings',
}
_UNCHANGED_TABLES = tuple("""
    users profile_submissions account_reviews avatar_identity_jobs avatar_identity_changes avatar_entity_ports
    audit_events record_dismissals platform_model_defaults model_artifact_cache model_calls agent_skills
    agent_skill_collections material_folders attachments attachment_collections chat_conversations chat_files
    chat_file_usages chat_message_materials conversation_diagrams chat_session_skills file_rag_documents
    file_rag_nodes file_rag_epochs file_rag_gc rag_schedule_users knowledge_folders knowledge_collections
    knowledge_assets knowledge_asset_updates soul_builds active_souls style_learning_settings style_learning_runs
    style_learning_memory soul_question_categories soul_questions everos_queue everos_vectors everos_vector_stage
    everos_archive_rows everos_archive_blobs chat_generation_jobs chat_agent_pauses agent_loop_runs
    agent_loop_chunks agent_peer_sessions agent_session_members agent_dialogue_preferences agent_dialogues
    agent_dialogue_messages agent_dialogue_controls agent_protocol_controls agent_peer_auto_accept
    agent_shared_workspaces agent_task_members agent_task_files agent_task_memories agent_intents
    agent_request_receipts agent_pending_inputs agent_notifications agent_activity_cursors avatar_aip_tasks
    avatar_aip_task_commands avatar_direct_receipts agent_wire_results agent_wire_receipts agent_wire_audits
    agent_wire_command_times agent_wire_delegated_results town_visitor_requests town_access_limits
    protocol_message_versions system_management_tasks system_management_continuations system_management_receipts
    avatar_dispatch_events ops_metric_minutes avatar_account_key_seed data_migrations
""".split())
_COMBINED_SOURCES = {
    'account_auth_rate_limits': ('account_auth_limits', 'login_limits', 'recovery_limits'),
    'account_model_settings': ('model_settings', 'embedding_settings'),
    'file_rag_vector_stage': ('rag_lexical_records', 'rag_vector_records'),
}
_BUSINESS_TABLES = {name: name for name in _UNCHANGED_TABLES} | _RENAMED_TABLES
_LEGACY_KINDS = set(_BUSINESS_TABLES) | {name for group in _COMBINED_SOURCES.values() for name in group} | {
    'chat_pending', 'message',
}
_AUXILIARY_RELATIONS = {
    'avatar_aip_task_keys', 'avatar_account_ids', 'chat_message_tables', 'avatar_user_data',
    'avatar_system_records', 'avatar_user_record_keys', 'avatar_schema_metadata', 'avatar_schema_version',
    'avatar_rls_configuration',
}
_WIRE_OWNERS = {
    'avatar_aip_tasks', 'avatar_aip_task_commands', 'avatar_direct_receipts',
    'agent_wire_results', 'agent_wire_receipts', 'agent_wire_audits',
    'agent_wire_command_times', 'agent_wire_delegated_results',
}
_SYSTEM_WIRE_KEY = ('local_aic', 'peer_aic', 'group_id', 'session_key', 'task_id')
_DERIVED_OWNERS = {
    'agent_dialogue_messages': ('agent_dialogues', 'dialogue_id', 'user_id'),
    'agent_task_files': ('agent_dialogues', 'task_id', 'user_id'),
    'agent_protocol_controls': ('agent_dialogues', 'task_id', 'user_id'),
    'agent_shared_workspaces': ('chat_conversations', 'conversation_id', 'user_id'),
    'agent_loop_chunks': ('agent_loop_runs', 'run', 'owner'),
    'provision_jobs': ('profile_submissions', 'submission_id', 'user_id'),
    'chat_file_usages': ('chat_files', 'file_id', 'user_id'),
    'chat_message_materials': ('attachments', 'attachment_id', 'user_id'),
}
_MESSAGE_COLUMNS = (
    'id', 'user_id', 'channel', 'role', 'content', 'created_at', 'profile_modified_at',
    'conversation_id', 'responder_aic', 'responder_name', 'tool_events', 'used_skills', 'task_event',
)


class LegacyLayout:
    def __init__(self, connection, schema):
        self.connection = connection
        self.schema = schema
        rows = connection.execute("""SELECT c.relname,c.relkind,a.attname FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid
            WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','f')
              AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum""", (schema,))
        self.columns = {}
        self.kinds = {}
        for name, kind, column in rows:
            self.columns.setdefault(name, []).append(column)
            self.kinds[name] = kind

    def relation(self, name):
        return sql.Identifier(self.schema, name)

    def has(self, relation, column):
        return column in self.columns.get(relation, ())

    def _physical_projection(self, name, original, fields):
        names = original | fields
        return sql.SQL('SELECT {} FROM {} AS old WHERE record_kind={}').format(
            sql.SQL(', ').join(sql.SQL('{} AS {}').format(sql.Identifier('old', source), sql.Identifier(target))
                              for target, source in names.items()),
            self.relation('avatar_user_data'), sql.Literal(name),
        )

    def plain(self, name):
        columns = self.columns[name]
        original = {column: column for column in columns}
        if 'record_kind' in original:
            del original['record_kind']
            original.pop('storage_id' if 'storage_id' in original else 'id', None)
        for version_column in ('xmin', 'row_version'):
            original.pop(version_column, None)
        parent_columns = self.columns.get('avatar_user_data', ())
        if name in _WIRE_OWNERS and 'wire_local_aic' in parent_columns:
            names = {column: 'wire_' + column for column in original}
            aip = {'task_number': 'aip_number', 'deadline': 'aip_deadline',
                   'direct_peer': 'aip_direct_peer', 'direct_skill': 'aip_direct_skill',
                   'settled': 'aip_settled', 'audit_until': 'aip_audit_until'}
            names.update({col: field for col, field in aip.items() if col in names and field in parent_columns})
            if name == 'avatar_aip_task_commands' and 'aip_number' in parent_columns:
                names['task_number'] = 'aip_number'
            if 'record_kind' in parent_columns and set(names.values()) <= set(parent_columns) and self.merged_kind(name):
                return self._physical_projection(name, names, {'user_id': 'user_id'})
        if name == 'platform_entry_tokens' and 'auth_bound_user' in parent_columns and self.merged_kind(name):
            return self._physical_projection(name, {col: 'auth_' + col for col in original},
                                             {'bound_user_id': 'auth_bound_user'})
        fields = {column: sql.Identifier('old', column) for column in original}
        relation = name
        writer = 'account_record_' + name
        joins = sql.SQL('')
        if 'user_id' not in fields and self.has(writer, 'user_id'):
            relation = writer
            fields['user_id'] = sql.Identifier('old', 'user_id')
        elif name in _DERIVED_OWNERS and 'user_id' not in fields:
            parent, reference, owner = _DERIVED_OWNERS[name]
            joins = sql.SQL(' LEFT JOIN {} AS parent ON parent.id={}').format(
                self.relation(parent), sql.Identifier('old', reference),
            )
            fields['user_id'] = sql.Identifier('parent', owner)
        elif name.startswith('everos_') and 'user_id' not in fields:
            joins = sql.SQL(" LEFT JOIN {} AS owner ON encode(sha256(convert_to(owner.id,'UTF8')),'hex')=old.owner_hash").format(
                self.relation('users'),
            )
            fields['user_id'] = sql.Identifier('owner', 'id')
        elif name in _WIRE_OWNERS and 'user_id' not in fields:
            owners = [sql.SQL('SELECT user_id,aic FROM {}').format(self.relation('avatar_records'))]
            if 'avatar_identity_changes' in self.columns:
                owners += [sql.SQL('SELECT user_id,old_aic AS aic FROM {}').format(
                    self.relation('avatar_identity_changes'),
                )]
            joins = sql.SQL(' LEFT JOIN (SELECT DISTINCT user_id,aic FROM ({}) AS ids) AS owner '
                            'ON owner.aic=old.local_aic').format(_union(owners))
            fields['user_id'] = sql.Identifier('owner', 'user_id')
        if name == 'audit_events' and self.has('avatar_user_record_keys', 'audit_xid'):
            joins = sql.SQL(""" LEFT JOIN {} AS audit ON audit.record_kind='audit_events'
                AND audit.business_key=old.id::text AND audit.user_id=coalesce(old.user_id,'')""").format(
                self.relation('avatar_user_record_keys'),
            )
            fields['audit_xid'] = sql.Identifier('audit', 'audit_xid')
        return self.project(relation, fields, joins)

    def merged_kind(self, kind):
        if not self.has('avatar_user_data', 'record_kind'):
            return False
        if self.kinds.get(kind) == 'v':
            return True
        return self.connection.execute(sql.SQL(
            'SELECT EXISTS(SELECT FROM {} WHERE record_kind=%s)',
        ).format(self.relation('avatar_user_data')), (kind,)).fetchone()[0]

    def project(self, relation, fields, joins=sql.SQL('')):
        return sql.SQL('SELECT {} FROM {} AS old{}').format(
            sql.SQL(', ').join(sql.SQL('{} AS {}').format(expression, sql.Identifier(name))
                              for name, expression in fields.items()),
            self.relation(relation), joins,
        )

    def message_parts(self):
        if 'chat_messages' in self.columns:
            yield 'chat_messages', sql.SQL('TRUE')
        if self.has('avatar_user_data', 'record_kind'):
            yield 'avatar_user_data', sql.SQL("m.record_kind='message'")
        detached = self.connection.execute("""SELECT c.relname FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=%s AND c.relkind='r' AND c.relname ~ '^chat_messages_u_[0-9a-f]{24}$'
              AND NOT EXISTS (SELECT FROM pg_inherits i WHERE i.inhrelid=c.oid)
            ORDER BY c.relname""", (self.schema,)).fetchall()
        for (name,) in detached:
            if self.has(name, 'record_kind') and self.connection.execute(sql.SQL(
                "SELECT EXISTS(SELECT FROM {} WHERE record_kind<>'message')",
            ).format(self.relation(name))).fetchone()[0]:
                raise CopyError(f'Detached chat table {name} contains non-message records')
            yield name, sql.SQL('TRUE')

    def messages(self):
        added_columns = {
            'profile_modified_at': sql.SQL('NULL::text'),
            'responder_aic': sql.SQL("''::text"),
            'responder_name': sql.SQL("''::text"),
            'tool_events': sql.SQL("'[]'::text"),
            'used_skills': sql.SQL("'[]'::text"),
            'task_event': sql.SQL("'{}'::text"),
        }
        parts = []
        for name, condition in self.message_parts():
            fields = {}
            columns = self.columns[name]
            if (set(_MESSAGE_COLUMNS)-added_columns.keys()) - set(columns):
                raise CopyError(f'Missing required message columns in {name}')
            for column in _MESSAGE_COLUMNS:
                fields[column] = sql.Identifier('m', column) if column in columns else added_columns[column]
            fields['user_id'] = sql.SQL('coalesce(m.user_id,c.user_id)')
            parts.append(sql.SQL('SELECT {} FROM {} AS m LEFT JOIN {} AS c ON c.id=m.conversation_id WHERE {}').format(
                _projection(fields), self.relation(name), self.relation('chat_conversations'), condition,
            ))
        return _union(parts)

    def auth_limits(self):
        queries = []
        if self.has('avatar_user_data', 'auth_limit_kind'):
            queries.append(sql.SQL("""SELECT user_id, auth_limit_kind AS limit_kind, auth_limit_key AS limit_key,
                auth_attempts AS attempts, auth_expires AS expires_at
                FROM {} WHERE record_kind='account_auth_limits'""").format(self.relation('avatar_user_data')))
        for name in ('login_limits', 'recovery_limits'):
            if name in self.columns:
                queries.append(sql.SQL("""SELECT NULL::text AS user_id, {} AS limit_kind,
                    key AS limit_key, attempts, reset_at AS expires_at FROM {}""").format(
                    sql.Literal(name), self.relation(name),
                ))
        return _union(queries)

    def model_settings(self):
        return _union(sql.SQL('SELECT user_id, {} AS kind, {} AS config, updated_at FROM {}').format(
            sql.Literal(kind), sql.Identifier(column), self.relation(name),
        ) for name, column, kind in (
            ('model_settings', 'model_config', 'llm'),
            ('embedding_settings', 'config', 'embedding'),
        ) if name in self.columns)

    def rag_stage(self):
        lexical, vector = 'rag_lexical_records', 'rag_vector_records'
        legacy_lexical = self.relation(lexical) if lexical in self.columns else sql.SQL(
            "(SELECT NULL::text AS user_id, ''::text AS collection, ''::text AS record_id,"
            " ''::text AS file_id,''::text AS source,''::text AS text,''::text AS metadata,''::text AS tokens WHERE false)",
        )
        legacy_vector = self.relation(vector) if vector in self.columns else sql.SQL(
            "(SELECT NULL::text AS user_id, ''::text AS collection, ''::text AS record_id,"
            " ''::text AS document,NULL::jsonb AS metadata,NULL::real[] AS embedding WHERE false)",
        )
        return sql.SQL("""SELECT user_id,collection,record_id,l.file_id,l.source,
                l.text AS lexical_text,l.metadata AS lexical_metadata,coalesce(l.tokens,'') AS tokens,
                r.document AS vector_document,r.metadata AS vector_metadata,r.embedding
            FROM {} AS l FULL JOIN {} AS r USING(user_id,collection,record_id)""").format(
            legacy_lexical, legacy_vector,
        )


def _union(queries):
    statements = list(queries)
    return sql.SQL(' UNION ALL ').join(statements) if statements else None


_COLUMN_ALIASES = {
    'account_sessions': {'expires': 'expires_at'},
    'account_platform_entry_tokens': {'expires': 'expires_at'},
    'account_oidc_login_states': {'expires': 'expires_at'},
    'account_identity_migration_previews': {'expires': 'expires_at'},
    'avatar_aip_tasks': {'_rowid': 'task_number'},
    'agent_loop_runs': {'owner': 'user_id'},
    'agent_loop_chunks': {'run': 'run_id'},
    'town_visitor_requests': {'owner_id': 'user_id'},
    'town_access_limits': {'owner_id': 'user_id'},
}
_PROMOTED_FIELDS = {
    'audit_events': {'upload_batch_id': "CASE WHEN pg_input_is_valid(src.detail,'jsonb') THEN src.detail::jsonb->>'upload_batch_id' END",
                     'event_location': "CASE WHEN pg_input_is_valid(src.detail,'jsonb') THEN src.detail::jsonb->>'location' END"},
    'avatar_aip_tasks': {
        'state': "coalesce(src.document::jsonb #>> '{status,state}','')",
        'sent_at': "src.document::jsonb ->> 'sentAt'",
        'writer_id': """CASE WHEN src.document::jsonb #>> '{status,state}'='working' THEN src.document::jsonb->>'id'
            ELSE src.document::jsonb #>> '{_wit,writer}' END""",
        'skill_id': "coalesce(src.direct_skill,src.document::jsonb->>'_skill')",
        'finished_at': """CASE WHEN src.document::jsonb #>> '{status,state}' IN ('completed','failed','rejected','canceled')
            THEN coalesce(src.document::jsonb->>'sentAt',src.document::jsonb#>>'{status,stateChangedAt}') END""",
        'is_guest': "strpos(src.peer_aic,'#guest:')>0",
        'visitor_session': "nullif(src.document::jsonb->>'sessionId','')",
    },
    'avatar_direct_receipts': {'expires_at': 'src.audit_until'},
    'agent_dialogues': {
        'resume_wire': "src.agent_checkpoint::jsonb ->> 'resume_wire'",
        'unconfirmed_wire': "src.agent_checkpoint::jsonb ->> 'unconfirmed_wire'",
    },
    'agent_wire_delegated_results': {
        'state': "coalesce(src.document::jsonb #>> '{status,state}','')",
        'sent_at': "src.document::jsonb->>'sentAt'",
    },
    'system_management_tasks': {
        'state': "coalesce(src.document::jsonb #>> '{status,state}','')",
        'target_user_id': "src.document::jsonb ->> '_target_user_id'",
        'kind': "src.document::jsonb ->> '_skill'",
        'updated_at': "src.document::jsonb ->> 'sentAt'",
        'active_command_id': "src.document::jsonb ->> '_active'",
    },
}
_SEQUENCE_NAMES = {
    ('avatar_aip_tasks', 'task_number'): ('avatar_personal_task_number_seq', 'avatar_aip_task_keys_task_number_seq',
                                          'avatar_aip_tasks_task_number_seq'),
    ('agent_wire_results', 'result_number'): ('avatar_wire_result_number_seq', 'agent_wire_results_result_number_seq'),
}


def _projection(fields):
    return sql.SQL(', ').join(sql.SQL('{} AS {}').format(expr, sql.Identifier(name)) for name, expr in fields.items())


def _columns(connection, query):
    with connection.execute(sql.SQL('SELECT * FROM ({}) AS source LIMIT 0').format(query)) as cursor:
        return tuple(column.name for column in cursor.description)


def _stage_source(connection, layout, target_schema, relation, source):
    targets = {column[0] for column in _destination_columns(connection, target_schema, relation)}
    source_columns = _columns(connection, source)
    renamed = _COLUMN_ALIASES.get(relation, {})
    fields = {renamed.get(name, name) if renamed.get(name) in targets else name: sql.Identifier('src', name)
              for name in source_columns}
    for name, expression in _PROMOTED_FIELDS.get(relation, {}).items():
        if name in targets and name not in fields:
            dependencies = set(re.findall(r'\bsrc\.([a-z_]+)\b', expression))
            if dependencies <= set(source_columns):
                fields[name] = sql.SQL(expression)
    if relation == 'avatar_aip_tasks' and 'skill_id' in targets and 'skill_id' not in fields:
        fields['skill_id'] = sql.SQL("src.document::jsonb->>'_skill'")
    joins = sql.SQL('')
    if relation in ('audit_events', 'model_calls') and 'user_id' in targets:
        fields['user_id'] = sql.SQL("coalesce(src.user_id,'__system__')")
    if 'caller_user_id' in targets and 'caller_id' in source_columns and 'caller_user_id' not in fields:
        fields['caller_user_id'] = sql.SQL(
            '(SELECT caller.id FROM {} AS caller WHERE caller.id=src.caller_id)'
        ).format(layout.relation('users'))
    if relation == 'knowledge_assets' and 'source_attachment_id' in fields:
        fields['source_attachment_id'] = sql.SQL("''")
        if 'attachments' in layout.columns:
            fields['source_attachment_id'] = sql.SQL("""CASE WHEN EXISTS (SELECT 1 FROM {} AS a
                WHERE (a.user_id,a.id,a.sha256)=(src.user_id,src.source_attachment_id,src.sha256))
                THEN src.source_attachment_id ELSE '' END""").format(layout.relation('attachments'))
    if relation == 'agent_task_files' and 'file_owner_id' in targets and 'file_owner_id' not in fields:
        fields['file_owner_id'] = sql.SQL(
            '(SELECT f.user_id FROM {} AS f WHERE f.id=src.file_id)'
        ).format(layout.relation('chat_files'))
    if relation == 'style_learning_settings' and 'conversation_ref_id' not in fields:
        fields['conversation_ref_id'] = sql.SQL('NULL::text')
        if 'chat_conversations' in layout.columns:
            fields['conversation_ref_id'] = sql.SQL(
                '(SELECT c.id FROM {} AS c WHERE (c.user_id,c.id)=(src.user_id,src.conversation_id))'
            ).format(layout.relation('chat_conversations'))
    if relation == 'style_learning_runs' and 'build_ref_id' not in fields:
        fields['build_ref_id'] = sql.SQL('NULL::text')
        if 'soul_builds' in layout.columns:
            fields['build_ref_id'] = sql.SQL(
                '(SELECT b.id FROM {} AS b WHERE (b.user_id,b.id)=(src.user_id,src.build_id))'
            ).format(layout.relation('soul_builds'))
    if relation == 'agent_loop_chunks' and 'seq' in targets:
        fields['seq'] = sql.SQL('row_number() OVER (PARTITION BY src.user_id,src.run '
                                'ORDER BY src.draft,src.is_binary,src.start_byte)')
    if relation in ('town_visitor_requests', 'system_management_tasks'):
        ordered = ('owner_id', 'created_at', 'visitor_id') if relation == 'town_visitor_requests' else _SYSTEM_WIRE_KEY
        key = 'request_id' if relation == 'town_visitor_requests' else 'id'
        fields[key] = sql.SQL('row_number() OVER (ORDER BY {})').format(
            sql.SQL(', ').join(sql.Identifier('src', column) for column in ordered),
        )
    if relation in ('system_management_continuations', 'system_management_receipts'):
        conditions = sql.SQL(' AND ').join(sql.SQL('{}={}').format(
            sql.Identifier('parent', key), sql.Identifier('src', key),
        ) for key in _SYSTEM_WIRE_KEY)
        joins = sql.SQL(' LEFT JOIN {} AS parent ON {}').format(
            sql.Identifier(target_schema, 'system_management_tasks'), conditions,
        )
        fields['management_task_id'] = sql.Identifier('parent', 'id')
    if relation == 'model_artifact_cache':
        fields['last_used_at'] = sql.Identifier('src', 'updated_at')
    if relation in ('account_model_settings','platform_model_defaults'):
        fields['has_encrypted_key'] = sql.SQL("coalesce(src.config::jsonb->>'encrypted_key','')<>''")
        fields['is_complete'] = sql.SQL("""
            nullif(src.config::jsonb->>'model','') IS NOT NULL
            AND nullif(src.config::jsonb->>'base_url','') IS NOT NULL
            AND nullif(src.config::jsonb->>'encrypted_key','') IS NOT NULL
        """)
    if relation == 'avatar_aip_task_commands' and 'task_number' not in fields:
        key = ('local_aic','peer_aic','group_id','session_id','task_id')
        match = sql.SQL(' AND ').join(sql.SQL('{}={}').format(
            sql.Identifier('task', col),sql.Identifier('src', col),
        ) for col in key)
        joins = sql.SQL(' LEFT JOIN {} AS task ON {}').format(layout.relation('avatar_aip_tasks'),match)
        stable_number = 'task_number' if layout.has('avatar_aip_tasks','task_number') else '_rowid'
        fields['task_number'] = sql.Identifier('task',stable_number)
    if relation == 'avatars':
        joins = sql.SQL(' LEFT JOIN {} AS account ON account.id=src.user_id').format(layout.relation('users'))
        status = sql.Identifier('account', 'account_status') if layout.has('users','account_status') else sql.Literal('active')
        profile = _json_object('profile')
        acs = _json_object('acs_document') if 'acs_document' in source_columns else sql.SQL("'{}'::jsonb")
        certificate = _json_object('certificate')
        promoted = {
            'avatar_name': sql.SQL("coalesce({}->>'avatar_name','')").format(profile),
            'public_summary_json': _public_profile(profile),
            'acs_version': sql.SQL("coalesce({}->>'version','')").format(acs),
            'environment': sql.SQL("coalesce({}#>>'{{entityMeta,environment}}','')").format(acs),
            'is_published': sql.SQL("src.identity_status='active' AND {}='active' AND src.aic NOT LIKE 'DEMO-%'").format(status),
            'cert_id': sql.SQL("{}->>'id'").format(certificate),
            'cert_mode': sql.SQL("{}->>'mode'").format(certificate),
            'cert_expires_at': sql.SQL("{}->>'expires_at'").format(certificate),
            'account_status': status,
        }
        fields.update({name: expression for name, expression in promoted.items()
                       if name in targets and name not in fields})
    return sql.SQL('SELECT {} FROM ({}) AS src{}').format(_projection(fields), source, joins)


def _json_object(column):
    key = sql.Identifier('src', column)
    return sql.SQL("CASE WHEN {} IS JSON OBJECT THEN {}::jsonb ELSE '{{}}'::jsonb END").format(key, key)


def _public_profile(profile):
    from avatar.contracts.profile_fields import FIELDS, FIXED_PUBLIC_FIELDS

    data = sql.SQL(', ').join(sql.SQL('({},{},{},{})').format(
        sql.Literal(key), sql.Literal(audience), sql.Literal(visibility), sql.Literal(key in FIXED_PUBLIC_FIELDS),
    ) for key, _, _, audience, visibility in FIELDS)
    return sql.SQL("""(
        SELECT coalesce(jsonb_object_agg(key,doc->key) FILTER (WHERE key IS NOT NULL),'{{}}'::jsonb) || jsonb_build_object(
            'person_type',coalesce(doc->>'person_type','student'),
            'visibility',coalesce(jsonb_object_agg(key,'public'::text) FILTER (WHERE key IS NOT NULL),'{{}}'::jsonb))
        FROM (SELECT {} AS doc) AS profile
        LEFT JOIN LATERAL (
            SELECT key FROM (VALUES {}) AS allowed(key,audience,visibility,fixed_public)
            WHERE doc ? key AND audience IN ('both',coalesce(doc->>'person_type','student'))
              AND (fixed_public OR CASE WHEN doc->'visibility' ? key THEN doc->'visibility'->>key
                                       ELSE visibility END='public')
        ) AS visible ON true GROUP BY doc
    )""").format(profile, data)


def _rag_publication_vectors(connection, schema):
    relation = lambda name: sql.Identifier(schema, name)
    columns = {column[0] for column in _destination_columns(connection, schema, 'file_rag_vectors')}
    fields = {
        'user_id': sql.Identifier('p', 'user_id'),
        'publication_id': sql.Identifier('p', 'id'),
        'node_id': sql.Identifier('n', 'node_id'),
        'record_id': sql.Identifier('n', 'node_id'),
        'file_id': sql.Identifier('p', 'file_id'),
        'source': sql.Identifier('p', 'source'),
        'collection': sql.Identifier('p', 'collection'),
    }
    stage_payload = ('lexical_text', 'lexical_metadata', 'tokens', 'vector_document',
                     'vector_metadata', 'embedding')
    fields.update({column: sql.Identifier('s', column) for column in stage_payload})
    return sql.SQL("""SELECT {} FROM {} AS p
        CROSS JOIN LATERAL jsonb_array_elements_text(p.record_ids::jsonb) AS n(node_id)
        JOIN {} AS s ON (s.user_id,s.collection,s.record_id)=(p.user_id,p.collection,n.node_id)""").format(
        _projection({name: expr for name, expr in fields.items() if name in columns}),
        relation('file_rag_publications'), relation('file_rag_vector_stage'),
    )


def _find_sequence(connection, schema, relation, column):
    sequence = connection.execute('SELECT pg_get_serial_sequence(%s,%s)::regclass::oid',
                                  (sql.Identifier(schema, relation).as_string(connection), column)).fetchone()[0]
    if sequence is None:
        row = connection.execute("""SELECT s.oid FROM pg_class v
            JOIN pg_namespace n ON n.oid=v.relnamespace
            JOIN pg_attribute a ON a.attrelid=v.oid
            JOIN pg_attrdef ad ON (ad.adrelid,ad.adnum)=(v.oid,a.attnum)
            JOIN pg_depend d ON d.classid='pg_attrdef'::regclass AND d.objid=ad.oid
            JOIN pg_class s ON d.refclassid='pg_class'::regclass AND s.oid=d.refobjid
            WHERE n.nspname=%s AND v.relname=%s AND a.attname=%s AND s.relkind='S'""",
                                 (schema, relation, column)).fetchone()
        sequence = row[0] if row else None
    if sequence is None:
        for name in _SEQUENCE_NAMES.get((relation, column), ()):
            sequence = connection.execute('SELECT to_regclass(%s)::oid',
                                          (sql.Identifier(schema, name).as_string(connection),)).fetchone()[0]
            if sequence is not None:
                break
    return sequence


def _sequence_state(connection, oid):
    schema, name, increment = connection.execute("""SELECT n.nspname,c.relname,s.seqincrement
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE s.seqrelid=%s""", (oid,)).fetchone()
    last, called = connection.execute(sql.SQL('SELECT last_value,is_called FROM {}').format(
        sql.Identifier(schema, name),
    )).fetchone()
    return last, called, increment


def _preserve_sequences(connection, layout, target_schema, targets):
    originals = {target: old for old, target in _BUSINESS_TABLES.items()} | {'chat_messages': 'chat_messages'}
    for target in targets:
        for column, _, _, _, identity, _, default in _destination_columns(connection, target_schema, target):
            if not (identity or default):
                continue
            target_sequence = _find_sequence(connection, target_schema, target, column)
            if target_sequence is None:
                continue
            source = originals.get(target)
            aliases = _COLUMN_ALIASES.get(target, {})
            old_name = next((old for old, new in aliases.items() if new == column and layout.has(source,old)), column)
            original = _find_sequence(connection, layout.schema, source, old_name) if source and layout.has(source,old_name) else None
            if target == 'chat_messages' and original is None:
                original = connection.execute('SELECT to_regclass(%s)::oid',
                                              (layout.relation('chat_messages_id_seq').as_string(connection),)).fetchone()[0]
            current, called, increment = _sequence_state(connection, target_sequence)
            highest = connection.execute(sql.SQL('SELECT max({}) FROM {}').format(
                sql.Identifier(column), sql.Identifier(target_schema, target),
            )).fetchone()[0]
            if original is not None:
                current, called, old_increment = _sequence_state(connection, original)
                if old_increment != increment:
                    raise CopyError(f'Unexpected sequence increment for {target}.{column}')
            if increment <= 0:
                raise CopyError(f'Invalid sequence direction for {target}.{column}')
            if highest is not None and (highest > current or (highest == current and not called)):
                current, called = highest, True
            connection.execute('SELECT setval(%s::regclass,%s,%s)', (target_sequence, current, called))


_MARKER = 'physical-domain-storage-v19'


def _freeze_legacy(connection, schema):
    for domain in (1096172627, 1096172626):
        acquired, = connection.execute("""SELECT pg_try_advisory_xact_lock_shared(%s::bigint)
            AND pg_try_advisory_xact_lock(%s::integer,hashtext(%s))""", (domain, domain, schema)).fetchone()
        if not acquired:
            raise CopyError('The application schema is busy; stop all writers before migrating')
    _set_search_path(connection, schema)
    connection.execute("SET LOCAL row_security TO off")
    connection.execute("SET LOCAL TimeZone TO 'UTC'")
    connection.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
    connection.execute("SET LOCAL bytea_output TO 'hex'")
    # The legacy shape checks are large and declarative pruning still applies.
    connection.execute("SET LOCAL constraint_exclusion TO off")
    connection.execute("SET LOCAL jit TO off")
    relations = connection.execute("""SELECT c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND c.relkind IN ('r','p') AND NOT c.relispartition ORDER BY c.relname""",
                                   (schema,)).fetchall()
    if relations:
        connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE NOWAIT').format(
            sql.SQL(', ').join(sql.Identifier(schema, name) for (name,) in relations),
        ))


def _is_legacy_message_view(connection, layout, name):
    table = name.removeprefix('message_view_')
    if name == table or not re.fullmatch(r'chat_messages_u_[a-f0-9]{24}', table) or layout.kinds.get(table) != 'r':
        return False
    options, definition = connection.execute("""SELECT reloptions,pg_get_viewdef(oid,true)
        FROM pg_class WHERE relnamespace=%s::regnamespace AND relname=%s
    """, (layout.schema,name)).fetchone()
    projected = ','.join(_MESSAGE_COLUMNS)
    expected = f'SELECT {projected} FROM {table} WHERE id > 0;'
    return {'security_invoker=true','check_option=local'} <= set(options or ()) and (
        re.sub(r'\s+', '', definition) == re.sub(r'\s+', '', expected)
    )


def _preflight_schema(connection, layout):
    schema = layout.schema
    known = set(_BUSINESS_TABLES) | _AUXILIARY_RELATIONS | _LEGACY_KINDS | {'chat_messages'}
    unknown = sorted(name for name, kind in layout.kinds.items()
                     if kind in ('p', 'r', 'f', 'm') and name not in known
                     and not re.fullmatch(r'chat_messages_u_[a-f0-9]{24}', name))
    if unknown:
        raise CopyError(f'Unexpected stored relations in application schema: {", ".join(unknown)}')
    projections = {'avatar_directory', 'avatar_approved_soul_styles', 'avatar_model_sources', 'avatar_published_acs'}
    for name, kind in layout.kinds.items():
        if kind != 'v' or name in known or name in projections:
            continue
        if any(name.startswith(prefix) and name[len(prefix):] in known for prefix in
               ('account_record_', 'avatar_system_write_', 'avatar_meta_write_')):
            continue
        if _is_legacy_message_view(connection, layout, name):
            continue
        raise CopyError(f'Unexpected view in application schema: {name}')
    if connection.execute("""SELECT EXISTS(SELECT FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE n.nspname=%s)""", (schema,)).fetchone()[0]:
        raise CopyError('Move PostgreSQL extensions out of the application schema before migrating')
    dependencies = connection.execute("""SELECT DISTINCT o.type, o.identity
        FROM pg_depend d CROSS JOIN LATERAL pg_identify_object(d.refclassid,d.refobjid,d.refobjsubid) r
        CROSS JOIN LATERAL pg_identify_object(d.classid,d.objid,d.objsubid) o
        WHERE r.schema=%s AND o.schema IS NOT NULL AND o.schema<>%s
          AND o.schema NOT IN ('pg_toast','pg_catalog') AND o.schema NOT LIKE 'pg_toast_temp_%%'""",
                                      (schema, schema)).fetchall()
    if dependencies:
        raise CopyError('The application schema has dependent objects in another namespace')
    if connection.execute("""SELECT EXISTS (
        SELECT FROM pg_constraint x JOIN pg_class parent ON x.confrelid=parent.oid
        JOIN pg_namespace n ON n.oid=parent.relnamespace JOIN pg_class child ON child.oid=x.conrelid
        WHERE x.contype='f' AND n.nspname=%s AND child.relnamespace<>parent.relnamespace
    ) OR EXISTS (
        SELECT FROM pg_rewrite w JOIN pg_class view ON w.ev_class=view.oid
        JOIN pg_depend d ON d.classid='pg_rewrite'::regclass AND d.objid=w.oid
        JOIN pg_class source ON d.refclassid='pg_class'::regclass AND d.refobjid=source.oid
        JOIN pg_namespace n ON n.oid=source.relnamespace
        WHERE n.nspname=%s AND view.relnamespace<>source.relnamespace
    )""", (schema, schema)).fetchone()[0]:
        raise CopyError('A relation outside the application schema depends on the source')


def _verify_source_coverage(connection, layout):
    if not layout.has('avatar_user_data', 'record_kind'):
        return
    merged = connection.execute(sql.SQL('SELECT record_kind,count(*) FROM {} GROUP BY record_kind').format(
        layout.relation('avatar_user_data'),
    )).fetchall()
    checked_in_derived_sources = {'message', 'account_auth_limits'}
    for kind, count in merged:
        if kind not in _LEGACY_KINDS:
            raise CopyError(f'Unmapped merged legacy data kind: {kind}')
        if kind in checked_in_derived_sources:
            continue
        if kind not in layout.columns:
            raise CopyError(f'Missing legacy projection for {kind}')
        objects, = connection.execute(sql.SQL('SELECT count(*) FROM {}').format(layout.relation(kind))).fetchone()
        if objects != count:
            raise CopyError(f'Legacy projection count mismatch for {kind}: {count} stored, {objects} projected')


def _verify_chat_relationships(connection):
    invalid = connection.execute("""
        SELECT 'chat_file_usages' FROM chat_file_usages u
        JOIN chat_messages m ON (m.user_id,m.id)=(u.user_id,u.message_id)
        JOIN chat_files f ON (f.user_id,f.id)=(u.user_id,u.file_id)
        LEFT JOIN chat_conversations c ON (c.user_id,c.id)=(u.user_id,m.conversation_id)
        WHERE m.role<>'user' OR c.id IS NULL OR
          (f.conversation_id IS DISTINCT FROM c.id AND f.conversation_id IS DISTINCT FROM c.parent_id)
        UNION ALL
        SELECT 'chat_files' FROM chat_files f
        LEFT JOIN chat_messages m ON (m.user_id,m.id)=(f.user_id,f.generated_message_id)
        LEFT JOIN chat_conversations c ON (c.user_id,c.id)=(f.user_id,m.conversation_id)
        WHERE f.generated_message_id IS NOT NULL AND
          (m.id IS NULL OR m.role<>'assistant' OR c.id IS NULL OR
          (f.conversation_id IS DISTINCT FROM c.id AND f.conversation_id IS DISTINCT FROM c.parent_id))
        UNION ALL
        SELECT 'agent_intents' FROM agent_intents i
        WHERE i.message_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM chat_messages m WHERE (m.user_id,m.id)=(i.user_id,i.message_id)
        )
        UNION ALL
        SELECT 'agent_task_memories' FROM agent_task_memories t
        WHERE t.source_message_id IS NOT NULL AND NOT EXISTS (
            SELECT FROM chat_messages m WHERE (m.user_id,m.id)=(t.user_id,t.source_message_id)
        )
        LIMIT 1
    """).fetchone()
    if invalid:
        raise CopyError(f'Invalid legacy chat message association: {invalid[0]}')


def _check_roles(connection, schema, layout, runtime_role, service_role):
    owner, = connection.execute('SELECT current_user').fetchone()
    if len({owner,runtime_role,service_role}) != 3:
        raise CopyError('The migration owner, runtime role and service role must be distinct')
    roles = connection.execute('SELECT rolname,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=ANY(%s)',
                               ([runtime_role, service_role],)).fetchall()
    if {(role, superuser, bypass) for role, superuser, bypass in roles} != {
        (runtime_role, False, False), (service_role, False, False),
    }:
        raise CopyError('Invalid PostgreSQL runtime or service role')
    if layout.has('avatar_rls_configuration', 'runtime_role'):
        active = connection.execute(sql.SQL('SELECT runtime_role::text,service_role::text FROM {}').format(
            sql.Identifier(schema,'avatar_rls_configuration'),
        )).fetchall()
        if active and active != [(runtime_role, service_role)]:
            raise CopyError('Runtime and service roles must match the existing installation')


def _copy_legacy(connection, layout, target, tables):
    sources = {new: old for old, new in _BUSINESS_TABLES.items()}
    combined = {
        'account_auth_rate_limits': layout.auth_limits,
        'account_model_settings': layout.model_settings,
        'file_rag_vector_stage': layout.rag_stage,
        'chat_messages': layout.messages,
        'file_rag_vectors': lambda: _rag_publication_vectors(connection,target),
    }
    dependencies = {
        'file_rag_vectors': ('file_rag_publications', 'file_rag_vector_stage'),
        'system_management_continuations': ('system_management_tasks',),
        'system_management_receipts': ('system_management_tasks',),
    }
    ordered = tuple(dict.fromkeys(name for table in tables for name in (*dependencies.get(table, ()), table)))
    receipts = []
    for table in ordered:
        source = None
        if table in combined:
            source = combined[table]()
        elif sources.get(table) in layout.columns:
            source = layout.plain(sources[table])
        if source is not None:
            try:
                source = _stage_source(connection, layout, target, table, source)
                receipts.append(_copy_rows(connection, target, table, source))
            except Error as exc:
                column = f'.{exc.diag.column_name}' if exc.diag.column_name else ''
                raise CopyError(f'Copy failed for {table}{column} (PostgreSQL {exc.sqlstate})') from exc
            if table == 'file_rag_vector_stage':
                for old, field in (('rag_lexical_records','lexical_text'), ('rag_vector_records','vector_document')):
                    if old not in layout.columns:
                        continue
                    counts = connection.execute(sql.SQL("""
                        SELECT (SELECT count(*) FROM {}),(SELECT count({}) FROM {})
                    """).format(layout.relation(old),sql.Identifier(field),
                                sql.Identifier(target,table))).fetchone()
                    if counts[0] != counts[1]:
                        raise CopyError(f'Legacy RAG payload count mismatch for {old}')
            continue
        if table not in sources and table not in combined:
            raise CopyError(f'No migration source declaration for {table}')
        digest = sha256(b'').hexdigest()
        receipts.append(CopyReceipt(table, 0, digest, digest))
    unhandled = {legacy for legacy in _BUSINESS_TABLES if legacy in layout.columns} - {
        old for old, new in _BUSINESS_TABLES.items() if new in tables
    }
    if unhandled:
        raise CopyError(f'No target relation for {", ".join(sorted(unhandled))}')
    return receipts


def _legacy_peer_tail(content):
    """Read only legacy state markers outside fenced examples."""
    text = content.strip()
    fence, control, position = None, None, 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        edge = re.match(r'^(`{3,}|~{3,})', stripped)
        if edge:
            token = edge[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not stripped[len(token):].strip():
                fence = None
        elif fence is None:
            marker = re.fullmatch(r'\[(任务结束|任务完成|等待用户|方案待确认|继续聊天)(?::(?:initiator|target|both))?\][ \t]*.*',
                                  stripped)
            if marker:
                control = position, position + line.index(']') + 1, marker[1]
            else:
                # Older models sometimes attached a marker directly to the final body line.
                marker = re.search(r'\[(任务结束|任务完成|等待用户|方案待确认|继续聊天)\]$', line.rstrip())
                if marker and position + len(line) >= len(text) and not stripped.startswith(('>', '- ', '* ', '+ ')):
                    control = position + marker.start(), position + marker.end(), marker[1]
        position += len(line)
    if control is None:
        return None
    start, end, marker = control
    detail = re.sub(r'^原因[：:][ \t]*', '', text[end:].strip())
    if marker in ('任务结束', '任务完成'):
        return text[:start].rstrip(), 'ended', detail, 'end_task'
    if marker in ('等待用户', '方案待确认'):
        return text[:start].rstrip(), 'awaiting_input', detail, 'wait_for_user'
    return text[:start].rstrip(), 'queued', detail, 'send_message'


def _project_legacy_peer_states(connection, layout):
    relation = 'agent_dialogue_messages'
    if layout.kinds[relation] in ('r', 'p'):
        connection.execute("""ALTER TABLE agent_dialogue_messages
            ADD COLUMN IF NOT EXISTS legacy_display_content TEXT,
            ADD COLUMN IF NOT EXISTS state TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS state_detail TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS task_action TEXT NOT NULL DEFAULT ''""")
    speaker = sql.SQL("m.speaker_role='agent'") if layout.has(relation, 'speaker_role') else sql.SQL('true')
    delivery = (sql.SQL("d.delivery_mode<>'message'") if layout.has('agent_dialogues', 'delivery_mode')
                else sql.SQL('true'))
    query = sql.SQL("""SELECT m.id,m.content FROM agent_dialogue_messages m
        JOIN agent_dialogues d ON d.id=m.dialogue_id
        WHERE m.id>%s AND {} AND {} AND m.task_action='' AND strpos(m.content,'[')>0
        ORDER BY m.id LIMIT 128""").format(speaker, delivery)
    last_id = 0
    while rows := connection.execute(query, (last_id,)).fetchall():
        for message_id, content in rows:
            if projected := _legacy_peer_tail(content):
                connection.execute("""UPDATE agent_dialogue_messages SET legacy_display_content=%s,
                    state=%s,state_detail=coalesce(nullif(%s,''),state_detail),task_action=%s WHERE id=%s""",
                                   (*projected, message_id))
        last_id = rows[-1][0]


def _project_legacy_filename_revisions(connection, layout):
    # Retain the name originally embedded in each publication.
    connection.execute("""UPDATE rag_publications p SET revision=p.revision||':'||
        encode(sha256(convert_to(v.metadata->>'filename','UTF8')),'hex')
        FROM rag_vector_records v WHERE length(p.revision)=64 AND v.user_id=p.user_id
        AND v.collection=p.collection AND v.record_id=(p.record_ids::jsonb->>0)
        AND v.metadata->>'filename' IS NOT NULL""")
    files = _union(
        sql.SQL("SELECT {} AS source,id,user_id,filename FROM {}").format(sql.Literal(source), sql.Identifier(table))
        for source, table in (('profile','attachments'), ('chat','chat_files')) if table in layout.columns
    )
    if files is not None:
        connection.execute(sql.SQL("""UPDATE file_rag_documents d SET revision=p.revision FROM rag_publications p
            JOIN ({}) f ON (f.source,f.id,f.user_id)=(p.source,p.file_id,p.user_id)
            WHERE (d.user_id,d.source,d.file_id,d.active_publication)=(p.user_id,p.source,p.file_id,p.id)
            AND length(d.revision)=64 AND p.revision=d.revision||':'||
                encode(sha256(convert_to(f.filename,'UTF8')),'hex')""").format(files))
    connection.execute("""UPDATE file_rag_documents SET status='queued',error='',generation=generation+1
        WHERE status='ready' AND length(revision)=64""")


def _project_legacy_layout(connection, layout):
    updates = (
        ('peer-structured-states-v1', ('agent_dialogues','agent_dialogue_messages'), _project_legacy_peer_states),
        ('file-rag-filename-revisions-v1', ('file_rag_documents','rag_publications','rag_vector_records'),
         _project_legacy_filename_revisions),
    )
    changed = False
    for marker, relations, project in updates:
        if not all(relation in layout.columns for relation in relations):
            continue
        connection.execute("""CREATE TABLE IF NOT EXISTS data_migrations (
            name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        applied = connection.execute("""INSERT INTO data_migrations(name,applied_at) VALUES (%s,CURRENT_TIMESTAMP)
            ON CONFLICT(name) DO NOTHING RETURNING name""", (marker,)).fetchone()
        if applied:
            project(connection, layout)
            changed = True
    return LegacyLayout(connection, layout.schema) if changed else layout


def migrate(connection, schema, registry, security_install, security_verify, runtime_role, service_role):
    """Execute with autocommit off in one caller-controlled transaction."""
    if connection.autocommit and connection.info.transaction_status == TransactionStatus.IDLE:
        raise CopyError('An explicit transaction is required for migration')
    _freeze_legacy(connection, schema)
    layout = LegacyLayout(connection, schema)
    _check_roles(connection, schema, layout, runtime_role, service_role)
    if 'avatar_schema_version' not in layout.columns or not layout.has('users','id'):
        raise CopyError('The source is not an Avatar PostgreSQL installation')
    versions = connection.execute(sql.SQL('SELECT version FROM {} ORDER BY version').format(
        layout.relation('avatar_schema_version'),
    )).fetchall()
    if versions == [(19,)]:
        if set(registry.table_names) - set(layout.columns) or 'avatar_user_data' in layout.columns:
            raise CopyError('The target version marker does not match deployed tables')
        connection.execute("SET LOCAL constraint_exclusion TO partition")
        security_verify(connection, runtime_role, service_role)
        return []
    if versions != [(1,)]:
        raise CopyError('Unsupported legacy schema version')
    _preflight_schema(connection, layout)
    _verify_source_coverage(connection, layout)
    layout = _project_legacy_layout(connection, layout)
    target = 'avatar_native_migration_' + uuid4().hex
    previous = 'avatar_previous_migration_' + uuid4().hex
    connection.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(target)))
    _set_search_path(connection, target)
    registry.install(connection, foreign_keys=False)
    _set_search_path(connection, schema)
    tables = (*registry.table_names, 'data_migrations')
    receipts = _copy_legacy(connection, layout,target,tables)
    _preserve_sequences(connection, layout, target, tables)
    connection.execute(sql.SQL('ALTER SCHEMA {} RENAME TO {}').format(sql.Identifier(schema), sql.Identifier(previous)))
    connection.execute(sql.SQL('ALTER SCHEMA {} RENAME TO {}').format(sql.Identifier(target), sql.Identifier(schema)))
    _set_search_path(connection, schema)
    connection.execute("SET LOCAL constraint_exclusion TO partition")
    # Integrity routines bind their search_path when created.
    registry.install_foreign_keys(connection)
    _verify_chat_relationships(connection)
    connection.execute("INSERT INTO data_migrations(name) VALUES(%s)", (_MARKER,))
    connection.execute("SET LOCAL row_security TO on")
    security_install(connection, runtime_role, service_role)
    security_verify(connection, runtime_role, service_role)
    connection.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(previous)))
    for table in registry.table_names:
        connection.execute(sql.SQL('ANALYZE {}').format(sql.Identifier(schema,table)))
    return receipts


def main(argv=None):
    import argparse
    from dataclasses import asdict
    import json
    import os
    from pathlib import Path
    import sys

    import psycopg

    # The same command is available with source checkouts and the installed release.
    if __package__ is None:
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema', help='Existing application schema (default: configured search path)')
    parser.add_argument('--runtime-role', required=True)
    parser.add_argument('--service-role', required=True)
    parser.add_argument('--check', action='store_true', help='Exercise the complete migration, then roll it back')
    opts = parser.parse_args(argv)
    dsn = os.environ.get('AVATAR_PG_MIGRATION_URL')
    if not dsn:
        parser.error('AVATAR_PG_MIGRATION_URL must select the migration owner')
    from avatar.runtime.domain_schema import domain_schema_registry
    from avatar.runtime.schema_access import install_target_security, verify_target_security

    try:
        with psycopg.connect(dsn, autocommit=True) as connection:
            with connection.transaction(force_rollback=opts.check):
                schema = opts.schema or connection.execute('SELECT current_schema()').fetchone()[0]
                if not schema or schema in ('pg_catalog','information_schema') or schema.startswith('pg_'):
                    raise CopyError('Select the existing application schema')
                receipts = migrate(connection, schema, domain_schema_registry(),
                                   install_target_security, verify_target_security,
                                   opts.runtime_role, opts.service_role)
    except CopyError as exc:
        parser.exit(1, f'Migration rejected: {exc}\n')
    except psycopg.Error as exc:
        # PostgreSQL detail may quote rejected rows with private data.
        where = '.'.join(filter(None,(exc.diag.table_name, exc.diag.column_name, exc.diag.constraint_name)))
        on_relation = f' on {where}' if where else ''
        parser.exit(1, f'Migration rolled back (PostgreSQL {exc.sqlstate or "connection error"}{on_relation})\n')
    print(json.dumps({'schema_version': 19, 'rolled_back': opts.check,
                      'already_current': not receipts, 'relations': [asdict(row) for row in receipts]}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
