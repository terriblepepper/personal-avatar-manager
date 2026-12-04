"""Versioned PostgreSQL row policies and deployment role grants."""
from psycopg import sql

from avatar.core.chat_messages import all_user_tables, table_name_for
from avatar.core.migrations.user_data import PARENT, PEER_METADATA, RECORDS

IDENTITY = "nullif(current_setting('avatar.user_id', true), '')"
OWNER = f'user_id = {IDENTITY}'
PRIVATE = (
    'chat_generation_jobs', 'conversation_diagrams',
)
MATERIAL_READ = {
    'attachments': "visibility='public' AND saved_at IS NOT NULL",
    'material_folders': "visibility='public'",
}
RAG = ('file_rag_documents', 'file_rag_nodes', 'rag_publications',
       'rag_lexical_records')
MIGRATION_ONLY = ('avatar_schema_version', 'data_migrations', 'chat_message_tables', 'avatar_rls_configuration')
CHAT = ('chat_conversations', 'chat_files', 'chat_session_skills',
        'chat_file_usages', 'chat_message_materials')
COLLABORATION = ('agent_peer_sessions', 'agent_dialogues', 'agent_dialogue_messages',
                 'agent_task_files', 'agent_shared_workspaces')
POLICY_TABLES = {*PRIVATE, *MATERIAL_READ, *RAG, *CHAT, *COLLABORATION,
                 'chat_message_tables', 'rag_vector_records', PARENT}
# These domains still rely on application authorization. New tables require an explicit review.
APPLICATION_AUTHORIZED = frozenset("""
    account_reviews active_souls agent_activity_cursors agent_dialogue_controls agent_dialogue_preferences
    agent_intents agent_loop_chunks agent_loop_runs agent_notifications agent_peer_auto_accept agent_pending_inputs
    agent_protocol_controls agent_request_receipts agent_session_members agent_skill_collections agent_skills
    agent_task_members agent_task_memories agent_wire_audits agent_wire_command_times agent_wire_delegated_results
    agent_wire_receipts agent_wire_results attachment_collections audit_events avatar_aip_task_commands
    avatar_aip_tasks avatar_direct_receipts avatar_dispatch_events avatar_entity_ports avatar_identity_changes
    avatar_identity_jobs avatar_records embedding_settings everos_archive_blobs everos_archive_rows everos_queue
    everos_vector_stage everos_vectors identity_migration_previews knowledge_asset_updates knowledge_assets
    knowledge_collections knowledge_folders login_devices login_limits model_artifact_cache model_calls model_settings
    oidc_identities oidc_identity_links oidc_login_states ops_metric_minutes platform_bindings platform_entry_tokens
    platform_model_defaults profile_records profile_submissions protocol_message_versions provision_jobs recovery_limits
    record_dismissals sessions settings soul_builds soul_question_categories soul_questions style_learning_memory
    style_learning_runs style_learning_settings system_management_continuations system_management_receipts
    system_management_tasks town_access_limits town_visitor_requests users
""".split()) - RECORDS.keys()
DML = sql.SQL('SELECT, INSERT, UPDATE, DELETE')


def validate_roles(connection, runtime, service):
    owner, schema = connection.execute('SELECT current_user::text,current_schema()').fetchone()
    if len({owner, runtime, service}) != 3:
        raise ValueError('Migration, runtime and service roles must be distinct')
    roles = connection.execute("""SELECT rolname::text,rolcanlogin,rolsuper OR rolbypassrls OR rolcreaterole
                OR rolcreatedb OR rolreplication FROM pg_roles WHERE rolname::text=ANY(%s)""",
                               ([runtime, service],)).fetchall()
    if len(roles) != 2 or any(not login or privileged for _, login, privileged in roles):
        raise ValueError('RLS requires two unprivileged login roles')
    for login, prohibited in ((runtime, [owner, service]), (service, [owner, runtime])):
        if connection.execute("""SELECT EXISTS(SELECT FROM unnest(%s::name[]) p
                                                 WHERE pg_has_role(%s::name,p,'MEMBER'))""",
                              (prohibited, login)).fetchone()[0]:
            raise ValueError('RLS roles must not inherit one another or the schema owner')
    return owner, schema


def policy(connection, table, runtime, service, write, *, read=None):
    rel = sql.Identifier(*table)
    account = sql.Identifier(runtime)
    system = sql.Identifier(service)
    connection.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(rel))
    for label in ('avatar_account', 'avatar_read', 'avatar_service'):
        connection.execute(sql.SQL('DROP POLICY IF EXISTS {} ON {}').format(sql.Identifier(label), rel))
    connection.execute(sql.SQL('CREATE POLICY avatar_account ON {} TO {} USING ({}) WITH CHECK ({})')
                       .format(rel, account, sql.SQL(write), sql.SQL(write)))
    if read:
        connection.execute(sql.SQL('CREATE POLICY avatar_read ON {} FOR SELECT TO {} USING ({})')
                           .format(rel, account, sql.SQL(read)))
    connection.execute(sql.SQL('CREATE POLICY avatar_service ON {} TO {} USING (true) WITH CHECK (true)')
                       .format(rel, system))


def install_dynamic_policy(connection, schema):
    search_path = sql.Identifier(schema)
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_protect_chat_message_table(table_id text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            roles avatar_rls_configuration%ROWTYPE;
            scope text := 'user_id = nullif(current_setting(''avatar.user_id'', true), '''')';
        BEGIN
            IF table_id !~ '^chat_messages_u_[0-9a-f]{{24}}$'
                OR NOT EXISTS(SELECT FROM chat_message_tables WHERE table_name=table_id) THEN
                RAISE EXCEPTION 'Unregistered chat message table';
            END IF;
            SELECT * INTO STRICT roles FROM avatar_rls_configuration;
            EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_account ON %I.%I', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_service ON %I.%I', current_schema(),table_id);
            EXECUTE format('CREATE POLICY avatar_account ON %I.%I TO %I USING (%s) WITH CHECK (%s)',
                           current_schema(),table_id,roles.runtime_role,scope,scope);
            EXECUTE format('CREATE POLICY avatar_service ON %I.%I TO %I USING (true) WITH CHECK (true)',
                           current_schema(),table_id,roles.service_role);
            EXECUTE format('GRANT SELECT,INSERT,UPDATE,DELETE ON %I.%I,%I.%I TO %I,%I',
                           current_schema(),table_id,current_schema(),'message_view_'||table_id,
                           roles.runtime_role,roles.service_role);
        END $body$
    """).format(search_path))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_protect_chat_message_table(text) FROM PUBLIC')


def install_row_security(connection, runtime, service, *, protect_collaboration=True):
    owner, schema = validate_roles(connection, runtime, service)
    ns = sql.Identifier(schema)
    roles = sql.SQL(',').join(map(sql.Identifier, (runtime, service)))
    connection.execute(sql.SQL('REVOKE CREATE ON SCHEMA {} FROM PUBLIC,{}').format(ns, roles))
    connection.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(ns, roles))
    connection.execute("""CREATE TABLE IF NOT EXISTS avatar_rls_configuration (
        singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
        revision integer NOT NULL CHECK(revision IN (1,2)),
        runtime_role name NOT NULL, service_role name NOT NULL)""")
    connection.execute("""INSERT INTO avatar_rls_configuration(revision,runtime_role,service_role)
                       VALUES(1,%s,%s) ON CONFLICT DO NOTHING""", (runtime, service))
    if connection.execute('SELECT runtime_role::text,service_role::text FROM avatar_rls_configuration').fetchone() != (runtime, service):
        raise ValueError('RLS role changes require an explicit migration')
    tables = connection.execute("""SELECT relname,pg_get_userbyid(relowner)
        FROM pg_class WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('r','p')""").fetchall()
    registered = all_user_tables(connection)
    physical = {name for _, name in registered}
    if any(name != table_name_for(uid) for uid, name in registered) or physical != {
            name for name, _ in tables if name.startswith('chat_messages_u_')}:
        raise ValueError('Chat message registration does not match physical tables')
    unknown = {name for name, _ in tables} - POLICY_TABLES - APPLICATION_AUTHORIZED - set(MIGRATION_ONLY) - physical
    if unknown:
        raise ValueError(f'Tables require an explicit RLS access review: {sorted(unknown)}')
    for name, table_owner in tables:
        if table_owner != owner:
            raise ValueError(f'Migration role does not own {name}')
        table = sql.Identifier(schema, name)
        connection.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(table, roles))
        connection.execute(sql.SQL('REVOKE TRUNCATE, REFERENCES, TRIGGER ON {} FROM PUBLIC').format(table))
        privileges = sql.SQL('SELECT') if name in MIGRATION_ONLY else DML
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(privileges, table, roles))
    model_sources = sql.Identifier(schema, 'avatar_model_sources')
    connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(model_sources, roles))
    for table in RECORDS:
        connection.execute(sql.SQL('GRANT {} ON {} TO {}')
                           .format(DML, sql.Identifier(schema, table), roles))
    connection.execute(sql.SQL('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}').format(ns, roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_ensure_user_chat_table(text) TO {}').format(roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_drop_user_chat_table(text) TO {}').format(sql.Identifier(service)))
    install_dynamic_policy(connection, schema)
    for _, table in registered:
        connection.execute('SELECT avatar_protect_chat_message_table(%s)', (table,))
    counters = ','.join(sql.Literal(name).as_string(connection) for name in PEER_METADATA)
    peer_metadata = f"record_kind IN ({counters})"
    selected_model = ("(record_kind='model_settings' OR (record_kind='model_artifact_cache' AND kind='capabilities')) AND "
                      "user_id=nullif(current_setting('avatar.model_user_id',true),'')")
    policy(connection, (schema, PARENT), runtime, service, OWNER,
           read=f"{IDENTITY} IS NOT NULL AND ({peer_metadata} OR ({selected_model}))")
    for table in (*PRIVATE, 'chat_message_tables'):
        policy(connection, (schema, table), runtime, service, OWNER)
    for table, read in MATERIAL_READ.items():
        policy(connection, (schema, table), runtime, service, OWNER, read=read)
    for table in RAG:
        rel = sql.Identifier(table).as_string(connection)
        read = f'''({rel}.source='profile' AND EXISTS(SELECT FROM attachments f WHERE f.id={rel}.file_id
                AND f.user_id={rel}.user_id AND ({MATERIAL_READ['attachments']})))
            OR ({rel}.source='chat' AND EXISTS(SELECT FROM chat_files f WHERE f.id={rel}.file_id
                AND f.user_id={rel}.user_id AND (f.expires_at IS NULL OR avatar_utc_time(f.expires_at)>CURRENT_TIMESTAMP)))'''
        policy(connection, (schema, table), runtime, service, OWNER, read=read)

    vector_read = """EXISTS (SELECT FROM file_rag_nodes n JOIN file_rag_documents d USING(source,file_id,user_id)
        WHERE (n.user_id,n.collection,n.record_id)=
            (rag_vector_records.user_id,rag_vector_records.collection,rag_vector_records.record_id)
          AND d.active_publication <> '')"""
    policy(connection, (schema, 'rag_vector_records'), runtime, service, OWNER, read=vector_read)
    install_conversation_policies(connection, schema, runtime, service)
    revision = connection.execute('SELECT revision FROM avatar_rls_configuration').fetchone()[0]
    if protect_collaboration or revision == 2:
        install_collaboration_policies(connection, schema, runtime, service)
        connection.execute('UPDATE avatar_rls_configuration SET revision=2')
    verify_row_security(connection, runtime, service)


def install_conversation_policies(connection, schema, runtime, service):
    def apply(table, write, read=None):
        policy(connection, (schema, table), runtime, service, write, read=read)

    # Shared workspaces use explicitly registered, non-hidden collaboration memberships.
    workspace = f"""EXISTS (SELECT FROM agent_shared_workspaces w WHERE w.conversation_id={{}}
        AND ((w.scope='task' AND EXISTS(SELECT FROM agent_task_members m WHERE m.task_id=w.scope_id
                AND m.user_id={IDENTITY} AND m.hidden=0))
          OR (w.scope='session' AND EXISTS(SELECT FROM agent_session_members m WHERE m.session_id=w.scope_id
                AND m.user_id={IDENTITY} AND m.hidden=0))))"""
    apply('chat_conversations', OWNER, workspace.format('chat_conversations.id'))
    chat_file_owner = f"({OWNER} OR {workspace.format('chat_files.conversation_id')})"
    task_file = f"""EXISTS (SELECT FROM agent_task_files l JOIN agent_task_members m ON m.task_id=l.task_id
        WHERE l.file_id=chat_files.id AND m.user_id={IDENTITY} AND m.hidden=0)"""
    apply('chat_files', chat_file_owner, task_file)
    apply('chat_session_skills', f"""EXISTS (SELECT FROM chat_conversations c
        WHERE c.id=chat_session_skills.conversation_id AND c.user_id={IDENTITY})""")
    apply('chat_file_usages', f"""EXISTS (SELECT FROM chat_files f
        WHERE f.id=chat_file_usages.file_id AND f.user_id={IDENTITY})""",
        'EXISTS (SELECT FROM chat_files f WHERE f.id=chat_file_usages.file_id)')
    apply('chat_message_materials', f"""EXISTS (SELECT FROM attachments f
        WHERE f.id=chat_message_materials.attachment_id AND f.user_id={IDENTITY})""")


def install_collaboration_policies(connection, schema, runtime, service):
    participant = f"{IDENTITY} IN (left_user_id,right_user_id)"
    policy(connection, (schema, 'agent_peer_sessions'), runtime, service, participant)
    participant = f"{IDENTITY} IN (user_id,target_user_id)"
    policy(connection, (schema, 'agent_dialogues'), runtime, service, participant)
    # Parent policies constrain which bilateral tasks and sessions may contribute a row.
    for table, key in (('agent_dialogue_messages', 'dialogue_id'), ('agent_task_files', 'task_id')):
        policy(connection, (schema, table), runtime, service,
               f'EXISTS (SELECT FROM agent_dialogues d WHERE d.id={table}.{key})')
    policy(connection, (schema, 'agent_shared_workspaces'), runtime, service, """
        (scope='task' AND EXISTS (SELECT FROM agent_dialogues d WHERE d.id=agent_shared_workspaces.scope_id))
        OR (scope='session' AND EXISTS (SELECT FROM agent_peer_sessions s WHERE s.id=agent_shared_workspaces.scope_id))
    """)
    messages = sql.Identifier(schema, 'agent_dialogue_messages')
    role = sql.Identifier(runtime)
    connection.execute(sql.SQL('REVOKE UPDATE, DELETE ON {} FROM {}').format(messages, role))
    connection.execute(sql.SQL('GRANT UPDATE (speaker_user_id,state,transport_mode) ON {} TO {}')
                       .format(messages, role))


def verify_row_security(connection, runtime, service):
    invalid = connection.execute("""SELECT EXISTS(SELECT FROM pg_roles WHERE rolname IN (%s,%s)
        AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))""",
                                 (runtime, service)).fetchone()[0]
    if invalid:
        raise ValueError('Unexpected privileges on an RLS login role')
    revision = connection.execute('SELECT revision FROM avatar_rls_configuration').fetchone()[0]
    phase = POLICY_TABLES if revision == 2 else POLICY_TABLES - set(COLLABORATION)
    partitions = {table for _, table in all_user_tables(connection)}
    attached = {table for (table,) in connection.execute("""SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid=i.inhrelid WHERE i.inhparent='avatar_user_data'::regclass""")}
    if partitions != attached:
        raise ValueError('User data partitions do not match the account registry')
    expected = phase | partitions
    rows = connection.execute("""SELECT c.relname,c.relrowsecurity,
                count(*) FILTER (WHERE p.polname='avatar_account' AND ARRAY[r.oid]=p.polroles),
                count(*) FILTER (WHERE p.polname='avatar_service' AND ARRAY[s.oid]=p.polroles),
                bool_or(has_table_privilege(r.oid,c.oid,'TRUNCATE') OR has_table_privilege(s.oid,c.oid,'TRUNCATE'))
            FROM pg_class c LEFT JOIN pg_policy p ON p.polrelid=c.oid
            JOIN pg_roles r ON r.rolname=%s JOIN pg_roles s ON s.rolname=%s
            WHERE c.relnamespace=current_schema()::regnamespace AND c.relkind IN ('r','p')
            GROUP BY c.relname,c.relrowsecurity""", (runtime, service)).fetchall()
    present = {name for name, enabled, account, worker, _ in rows if enabled and account == worker == 1}
    missing = expected - present
    unregistered = {name for name, *_ in rows if name.startswith('chat_messages_u_')} - expected
    missing |= unregistered
    if missing or any(truncate for _, _, _, _, truncate in rows):
        raise ValueError(f'Incomplete RLS or unsafe table grants: {sorted(missing)}')
    if any(connection.execute("""SELECT has_schema_privilege(%s,current_schema(),'CREATE')""",
                              (role,)).fetchone()[0] for role in (runtime, service)):
        raise ValueError('RLS login roles must not create schema objects')


def remove_row_security(connection, runtime, service, *, only_collaboration=False):
    _, schema = validate_roles(connection, runtime, service)
    if connection.execute("SELECT to_regclass('avatar_rls_configuration')").fetchone()[0] is None:
        return
    if connection.execute('SELECT runtime_role::text,service_role::text FROM avatar_rls_configuration').fetchone() != (runtime, service):
        raise ValueError('Unexpected RLS role configuration')
    tables = set(COLLABORATION) if only_collaboration else POLICY_TABLES | {
        name for _, name in all_user_tables(connection)}
    for table in tables:
        relation = sql.Identifier(schema, table)
        for label in ('avatar_account', 'avatar_read', 'avatar_service'):
            connection.execute(sql.SQL('DROP POLICY IF EXISTS {} ON {}').format(sql.Identifier(label), relation))
        if not connection.execute("""SELECT EXISTS(SELECT FROM pg_policy WHERE polrelid=%s::regclass)""",
                                  (relation.as_string(connection),)).fetchone()[0]:
            connection.execute(sql.SQL('ALTER TABLE {} DISABLE ROW LEVEL SECURITY').format(relation))
    if only_collaboration:
        connection.execute('UPDATE avatar_rls_configuration SET revision=1')
        connection.execute(sql.SQL('GRANT UPDATE, DELETE ON {} TO {}')
                           .format(sql.Identifier(schema, 'agent_dialogue_messages'), sql.Identifier(runtime)))
        verify_row_security(connection, runtime, service)
        return
    connection.execute('DROP FUNCTION avatar_protect_chat_message_table(text)')
    connection.execute('DROP TABLE avatar_rls_configuration')
    roles = sql.SQL(',').join(map(sql.Identifier, (runtime, service)))
    ns = sql.Identifier(schema)
    connection.execute(sql.SQL('REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}').format(ns, roles))
    connection.execute(sql.SQL('REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM {}').format(ns, roles))
    connection.execute(sql.SQL('REVOKE ALL ON FUNCTION avatar_ensure_user_chat_table(text), avatar_drop_user_chat_table(text) FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE USAGE ON SCHEMA {} FROM {}').format(ns, roles))
