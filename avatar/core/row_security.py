"""Versioned PostgreSQL row policies and deployment role grants."""
from psycopg import sql

from avatar.core.business_access import MESSAGE_WRITE, business_policy, install_business_access, remove_business_access
from avatar.core.migrations import business_record_types as business
from avatar.core.migrations.business_records import business_records_migrated
from avatar.core.chat_messages import all_user_tables, table_name_for
from avatar.core.migrations import aip_record_types as aip
from avatar.core.migrations.aip_records import aip_records_migrated
from avatar.core.migrations import auth_record_types as auth
from avatar.core.migrations import chat_reference_types as refs
from avatar.core.migrations.chat_references import chat_references_migrated
from avatar.core.migrations.diagram_record_types import TABLE as DIAGRAMS
from avatar.core.migrations.diagram_records import diagrams_migrated
from avatar.core.migrations import everos_record_types as everos
from avatar.core.migrations.everos_records import everos_records_migrated
from avatar.core.migrations import rag_record_types as rag
from avatar.core.migrations.rag_records import rag_records_migrated
from avatar.core.migrations import session_skill_types as skills
from avatar.core.migrations.session_skill_records import session_skills_migrated
from avatar.core.migrations import loop_record_types as loop
from avatar.core.migrations.loop_records import loop_records_migrated
from avatar.core.migrations.soul_build_records import soul_builds_migrated
from avatar.core.migrations.soul_build_types import TABLE as SOUL_BUILDS
from avatar.core.migrations.submission_record_types import TABLE as SUBMISSIONS
from avatar.core.migrations.submission_records import submission_records_migrated
from avatar.core.migrations import usage_record_types as usage
from avatar.core.migrations.usage_records import usage_records_migrated
from avatar.core.migrations import account_record_types as account, identity_record_types as identity, wire_record_types as wire
from avatar.core.migrations.activity_records import INBOX_FUNCTIONS
from avatar.core.migrations.schema_metadata import (METADATA, READ_ONLY as METADATA_READ_ONLY,
    RECOVERY_STAMP, create_rls_configuration_view, drop_rls_configuration_view)
from avatar.core.migrations.system_records import LEDGER as SYSTEM_LEDGER, PUBLIC as SYSTEM_CONFIGURATION, WRITE_PREFIX
from avatar.core.migrations.auth_records import auth_records_migrated
from avatar.core.migrations.identity_records import identity_records_migrated
from avatar.core.migrations.user_data import (KEY_TABLE, PARENT, PEER_METADATA, RECORDS,
                                             account_records_migrated, private_records_migrated)
from avatar.core.migrations.wire_records import wire_records_migrated
from avatar.core.private_access import IDENTITY, OWNER

PRIVATE = (
    'chat_generation_jobs',
    'profile_records', 'agent_notifications', 'agent_intents', 'agent_task_memories',
    'style_learning_runs', 'style_learning_settings', 'login_devices',
    'agent_skills', 'knowledge_assets',
)
MATERIAL_READ = {
    'attachments': "visibility='public' AND saved_at IS NOT NULL",
}
RAG = ('file_rag_documents', 'file_rag_nodes', 'rag_publications')
MIGRATION_ONLY = ('avatar_schema_version', 'data_migrations', 'chat_message_tables', 'avatar_rls_configuration')
CHAT = ('chat_conversations', 'chat_files')
COLLABORATION = ('agent_peer_sessions', 'agent_dialogues', 'agent_dialogue_messages',
                 'agent_task_files', 'agent_shared_workspaces')
POLICY_TABLES = {*(set(PRIVATE) - RECORDS.keys()), *MATERIAL_READ, *RAG, *CHAT, *COLLABORATION,
                 'agent_session_members', 'agent_task_members', PARENT, identity.SYSTEM_PARTITION} | ({'town_visitor_requests'} - RECORDS.keys())
# These domains still rely on application authorization. New tables require an explicit review.
APPLICATION_AUTHORIZED = frozenset("""
    account_reviews active_souls agent_activity_cursors agent_dialogue_controls agent_dialogue_preferences
    agent_intents agent_notifications agent_peer_auto_accept agent_pending_inputs
    agent_protocol_controls agent_request_receipts agent_session_members agent_skill_collections agent_skills
    agent_task_members agent_task_memories attachment_collections audit_events avatar_aip_task_commands
    avatar_aip_tasks avatar_direct_receipts avatar_dispatch_events avatar_entity_ports avatar_identity_changes
    avatar_identity_jobs avatar_records embedding_settings everos_archive_blobs everos_archive_rows everos_queue
    everos_vector_stage everos_vectors identity_migration_previews knowledge_asset_updates knowledge_assets
    knowledge_collections knowledge_folders login_devices login_limits model_artifact_cache model_settings
    oidc_identities oidc_identity_links oidc_login_states ops_metric_minutes platform_bindings platform_entry_tokens
    platform_model_defaults profile_records profile_submissions protocol_message_versions provision_jobs recovery_limits
    record_dismissals sessions settings soul_builds soul_question_categories soul_questions style_learning_memory
    style_learning_runs style_learning_settings system_management_continuations system_management_receipts
    system_management_tasks town_access_limits town_visitor_requests users
""".split()) - set(auth.PRELOGIN) - RECORDS.keys() - account.RECORDS.keys() - identity.RECORDS.keys() - auth.RECORDS.keys() - aip.RECORDS.keys() - everos.RECORDS.keys() - POLICY_TABLES
DML = sql.SQL('SELECT, INSERT, UPDATE, DELETE')
RUNTIME_READ_ONLY = frozenset(('settings', 'platform_model_defaults', 'soul_question_categories', 'soul_questions'))
SERVICE_TABLES = frozenset(('avatar_dispatch_events', 'system_management_tasks',
                            'system_management_receipts', 'system_management_continuations',
                            'ops_metric_minutes', 'protocol_message_versions'))
POLICY_NAMES = ('avatar_account', 'avatar_read', 'avatar_service', 'avatar_insert',
                'avatar_input_update', 'avatar_input_delete', 'avatar_session_delete', 'avatar_peer_message_update')
ACCOUNT_RECORD_VIEWS = set(account.RECORDS) | {account.WRITE_VIEW_PREFIX + name for name in account.RECORDS}
IDENTITY_RECORD_VIEWS = set(identity.RECORDS) | {
    account.WRITE_VIEW_PREFIX + name for name in ('avatar_records','agent_protocol_controls')}
RESTRICTED_CATALOG = {KEY_TABLE, auth.IDENTITY_INDEX, auth.KEY_SEED, aip.REGISTRY, METADATA}
AUTH_READ = auth.RECORDS.keys() - {'users', 'platform_entry_tokens'}
AUTH_READ_RULE = f"{OWNER} AND record_kind IN ({','.join(repr(kind) for kind in sorted(AUTH_READ))})"
SESSION_DELETE_RULE = f"{OWNER} AND record_kind='sessions'"
PORT_LOOKUP = sql.SQL('avatar_available_entity_port(bigint,bigint)')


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
    for label in POLICY_NAMES:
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
            scope text := $scope$user_id = nullif(current_setting('avatar.user_id',true),'')
                AND record_kind NOT IN ({})
                AND (record_kind<>'agent_notifications' OR admin_only=0 OR (SELECT avatar_account_is_admin()))$scope$;
        BEGIN
            IF table_id !~ '^chat_messages_u_[0-9a-f]{{24}}$'
                OR NOT EXISTS(SELECT FROM chat_message_tables WHERE table_name=table_id) THEN
                RAISE EXCEPTION 'Unregistered chat message table';
            END IF;
            SELECT * INTO STRICT roles FROM avatar_rls_configuration;
            EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_account ON %I.%I', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_service ON %I.%I', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_read ON %I.%I', current_schema(),table_id);
            EXECUTE format('DROP POLICY IF EXISTS avatar_session_delete ON %I.%I', current_schema(),table_id);
            EXECUTE format('CREATE POLICY avatar_read ON %I.%I FOR SELECT TO %I USING (%s)',
                           current_schema(),table_id,roles.runtime_role,{});
            EXECUTE format('CREATE POLICY avatar_session_delete ON %I.%I FOR DELETE TO %I USING (%s)',
                           current_schema(),table_id,roles.runtime_role,{});
            EXECUTE format('CREATE POLICY avatar_account ON %I.%I TO %I USING (%s) WITH CHECK (%s)',
                           current_schema(),table_id,roles.runtime_role,scope,scope);
            EXECUTE format('CREATE POLICY avatar_service ON %I.%I TO %I USING (true) WITH CHECK (true)',
                           current_schema(),table_id,roles.service_role);
            EXECUTE format('GRANT SELECT,INSERT,UPDATE,DELETE ON %I.%I,%I.%I TO %I,%I',
                           current_schema(),table_id,current_schema(),'message_view_'||table_id,
                           roles.runtime_role,roles.service_role);
        END $body$
    """).format(search_path, sql.SQL(",").join(map(sql.Literal, account.RECORDS.keys() | identity.RECORDS.keys() | auth.PRIVATE_KINDS | business.TABLES.keys())),
                sql.Literal(AUTH_READ_RULE), sql.Literal(SESSION_DELETE_RULE)))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_protect_chat_message_table(text) FROM PUBLIC')


def install_row_security(connection, runtime, service, *, protect_collaboration=True):
    owner, schema = validate_roles(connection, runtime, service)
    ns = sql.Identifier(schema)
    roles = sql.SQL(',').join(map(sql.Identifier, (runtime, service)))
    connection.execute(sql.SQL('REVOKE CREATE ON SCHEMA {} FROM PUBLIC,{}').format(ns, roles))
    connection.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(ns, roles))
    metadata_migrated = connection.execute('SELECT to_regclass(%s)', (METADATA,)).fetchone()[0] is not None
    if metadata_migrated:
        create_rls_configuration_view(connection)
        for name in METADATA_READ_ONLY:
            relation = sql.Identifier(schema, name)
            if name == 'avatar_rls_configuration':
                connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(relation, roles))
            else:
                connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC,{}').format(relation, sql.Identifier(runtime)))
                connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(relation, sql.Identifier(service)))
        connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION ' + RECOVERY_STAMP + ' TO {}').format(sql.Identifier(service)))
    else:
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
    unknown = {name for name, _ in tables} - POLICY_TABLES - APPLICATION_AUTHORIZED - set(MIGRATION_ONLY) - RESTRICTED_CATALOG - physical
    if unknown:
        raise ValueError(f'Tables require an explicit RLS access review: {sorted(unknown)}')
    for name, table_owner in tables:
        if table_owner != owner:
            raise ValueError(f'Migration role does not own {name}')
        table = sql.Identifier(schema, name)
        connection.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(table, roles))
        connection.execute(sql.SQL('REVOKE TRUNCATE, REFERENCES, TRIGGER ON {} FROM PUBLIC').format(table))
        if name in RESTRICTED_CATALOG:
            connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC').format(table))
            continue
        if name == identity.SYSTEM_PARTITION:
            connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC').format(table))
            policy(connection, (schema, name), runtime, service, 'false')
            connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(DML, table, sql.Identifier(service)))
            continue
        if name in RUNTIME_READ_ONLY | SERVICE_TABLES:
            connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC').format(table))
            connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(DML, table, sql.Identifier(service)))
            if name in RUNTIME_READ_ONLY:
                connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(table, sql.Identifier(runtime)))
            continue
        privileges = sql.SQL('SELECT') if name in MIGRATION_ONLY else DML
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(privileges, table, roles))
    for name in (*auth.PRELOGIN, *('avatar_system_write_' + name for name in auth.PRELOGIN)):
        view = sql.Identifier(schema, name)
        connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC,{}').format(view, sql.Identifier(runtime)))
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(DML, view, sql.Identifier(service)))
    for name in SYSTEM_LEDGER.keys() | SYSTEM_CONFIGURATION.keys():
        write = WRITE_PREFIX + name
        if connection.execute('SELECT to_regclass(%s)', (write,)).fetchone()[0] is None:
            continue
        view, write_view = sql.Identifier(schema,name), sql.Identifier(schema,write)
        connection.execute(sql.SQL('REVOKE ALL ON {},{} FROM PUBLIC,{}').format(view,write_view,sql.Identifier(runtime)))
        connection.execute(sql.SQL('GRANT {} ON {},{} TO {}').format(DML,view,write_view,sql.Identifier(service)))
        if name in SYSTEM_CONFIGURATION:
            connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(view,sql.Identifier(runtime)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_chat_registry_visible(text) TO {}').format(roles))
    for view in ('avatar_model_sources','avatar_approved_soul_styles','avatar_directory','chat_message_tables'):
        connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(sql.Identifier(schema, view), roles))
    acs = sql.Identifier(schema, 'avatar_published_acs')
    connection.execute(sql.SQL('REVOKE ALL ON {} FROM {}').format(acs, sql.Identifier(runtime)))
    connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(acs, sql.Identifier(service)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_embedding_configured(text), avatar_own_profile_overview(text) TO {}').format(roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_peer_metadata_allowed(text,boolean) TO {}').format(roles))
    for table in RECORDS.keys() | ACCOUNT_RECORD_VIEWS | IDENTITY_RECORD_VIEWS | wire.RECORDS.keys() | aip.RECORDS.keys() | everos.RECORDS.keys() | everos.WRITE_VIEWS | rag.RECORDS.keys() | rag.WRITE_VIEWS | usage.RECORDS.keys() | refs.RECORDS.keys() | refs.WRITE_VIEWS | {skills.TABLE, skills.WRITE_VIEW} | loop.RECORDS.keys() | loop.WRITE_VIEWS | business.VIEWS | {SUBMISSIONS, SOUL_BUILDS, DIAGRAMS, account.WRITE_VIEW_PREFIX + SOUL_BUILDS, account.WRITE_VIEW_PREFIX + DIAGRAMS}:
        relation = sql.Identifier(schema, table)
        account_roles = roles
        if table in ('identity_migration_previews', account.WRITE_VIEW_PREFIX + 'identity_migration_previews'):
            connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC,{}')
                               .format(relation, sql.Identifier(runtime)))
            account_roles = sql.Identifier(service)
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(DML, relation, account_roles))
        if table in IDENTITY_RECORD_VIEWS and table != 'avatar_records' and table != account.WRITE_VIEW_PREFIX + 'avatar_records':
            restricted = sql.SQL('UPDATE, DELETE') if table in ('audit_events','agent_protocol_controls') else sql.SQL('INSERT, UPDATE, DELETE')
            connection.execute(sql.SQL('REVOKE {} ON {} FROM {}').format(restricted,relation,sql.Identifier(runtime)))
    for name in auth.RECORDS:
        relation = sql.Identifier(schema, name)
        connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC,{}').format(relation, sql.Identifier(runtime)))
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(DML, relation, sql.Identifier(service)))
        if name in AUTH_READ:
            access = sql.SQL('SELECT, DELETE') if name == 'sessions' else sql.SQL('SELECT')
            connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(access, relation, sql.Identifier(runtime)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_find_login_account(text,text), avatar_read_session(text,double precision,text,integer),'
                               'avatar_consume_bound_entry(text,text,text), avatar_delete_empty_account(text) TO {}').format(sql.Identifier(service)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_aip_delivery(bigint,text,boolean) TO {}').format(roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_account_is_admin(), avatar_usernames(text[]), '
                               + ', '.join(INBOX_FUNCTIONS) + ' TO {}').format(roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION {} TO {}').format(PORT_LOOKUP, roles))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_wire_insert_owner(text),'
                               'avatar_wire_reverse_fingerprint(text,text,text), avatar_everos_owner(text) TO {}').format(roles))
    connection.execute(sql.SQL('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}').format(ns, roles))
    connection.execute(sql.SQL('REVOKE ALL ON SEQUENCE {} FROM {}')
                       .format(sql.Identifier(schema,'avatar_dispatch_events_id_seq'),sql.Identifier(runtime)))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION avatar_ensure_user_chat_table(text) FROM {}')
                       .format(sql.Identifier(runtime)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_ensure_user_chat_table(text) TO {}')
                       .format(sql.Identifier(service)))
    connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION avatar_drop_user_chat_table(text) TO {}').format(sql.Identifier(service)))
    install_dynamic_policy(connection, schema)
    for _, table in registered:
        connection.execute('SELECT avatar_protect_chat_message_table(%s)', (table,))
    counters = ','.join(sql.Literal(name).as_string(connection) for name in PEER_METADATA)
    peer_metadata = (f"record_kind IN ({counters}) AND "
                     "avatar_peer_metadata_allowed(user_id,record_kind='agent_dialogue_preferences')")
    selected_model = ("(record_kind='model_settings' OR (record_kind='model_artifact_cache' AND kind='capabilities')) AND "
                      "user_id=nullif(current_setting('avatar.model_user_id',true),'') "
                      "AND avatar_peer_metadata_allowed(user_id)")
    admin = "(SELECT avatar_account_is_admin())"
    parent_owner = f"{OWNER} AND (record_kind<>'agent_notifications' OR admin_only=0 OR {admin})"
    def task_participant(field, state='NULL'):
        return f"avatar_business_participant('task',{field},user_id,{state})"

    control_read = f"record_kind='agent_protocol_controls' AND {task_participant('control_task_id')}"
    control_insert = ("record_kind='agent_protocol_controls' AND " + task_participant('control_task_id', "'ended'") +
                      " AND action IN ('cancel','complete') AND control_status='queued' AND control_next_attempt=0 AND error=''")
    audit_insert = f"record_kind='audit_events' AND {OWNER} AND (audit_actor_id IS NULL OR audit_actor_id={IDENTITY})"
    pending_input = f"record_kind='agent_pending_inputs' AND {task_participant('input_task_id')}"
    own_identity_records = f"({OWNER} AND record_kind IN ('avatar_identity_changes','avatar_identity_jobs'))"
    other_read = f"""({peer_metadata}) OR ({selected_model}) OR {own_identity_records}
        OR (record_kind='material_folders' AND visibility='public')
        OR (record_kind='agent_peer_auto_accept' AND peer_user_id={IDENTITY})
        OR ({pending_input}) OR ({control_read})
        OR (record_kind='account_reviews' AND {OWNER})
        OR (record_kind='audit_events' AND ({OWNER} OR ({admin} AND audit_actor_id={IDENTITY})))"""
    parent_owner += """ AND record_kind NOT IN
        ('identity_migration_previews','avatar_identity_changes','avatar_identity_jobs','agent_pending_inputs',
         'account_reviews','audit_events','agent_protocol_controls')"""
    auth_kinds = ','.join(repr(kind) for kind in sorted(auth.PRIVATE_KINDS))
    parent_owner += f" AND record_kind NOT IN ({auth_kinds})"
    other_read += f" OR ({AUTH_READ_RULE})"
    install_business_access(connection, schema, roles)
    other_read += f" OR (record_kind='{refs.FILES}' AND avatar_chat_usage_visible(chat_ref_file_id))"
    parent_owner += f" AND (record_kind NOT IN ('agent_request_receipts','agent_dialogue_controls') OR {task_participant('receipt_task_id')})"
    write, read = business_policy(parent_owner, f"{IDENTITY} IS NOT NULL AND ({other_read})")
    policy(connection, (schema, PARENT), runtime, service, write, read=read)
    parent = sql.Identifier(schema, PARENT)
    role = sql.Identifier(runtime)
    connection.execute(sql.SQL('CREATE POLICY avatar_session_delete ON {} FOR DELETE TO {} USING ({})')
                       .format(parent, role, sql.SQL(SESSION_DELETE_RULE)))
    connection.execute(sql.SQL("""CREATE POLICY avatar_input_update ON {} FOR UPDATE TO {}
        USING ({}) WITH CHECK ({})""").format(parent, role, sql.SQL(pending_input), sql.SQL(pending_input)))
    connection.execute(sql.SQL("""CREATE POLICY avatar_input_delete ON {} FOR DELETE TO {}
        USING ({})""").format(parent, role, sql.SQL(pending_input)))
    participants = ("notice_session_id IS NOT NULL AND "
                    "avatar_business_participant('task',notice_task_id,user_id,NULL,notice_session_id)")
    connection.execute(sql.SQL("""CREATE POLICY avatar_peer_message_update ON {} FOR UPDATE TO {}
        USING ({}) WITH CHECK ({})""").format(parent, role, sql.SQL(MESSAGE_WRITE), sql.SQL(MESSAGE_WRITE)))
    connection.execute(sql.SQL('CREATE POLICY avatar_insert ON {} FOR INSERT TO {} WITH CHECK ({})').format(
        sql.Identifier(schema, PARENT), sql.Identifier(runtime),
        sql.SQL(f"(record_kind='agent_notifications' AND admin_only=0 AND {participants}) "
                f"OR ({pending_input} AND {OWNER}) OR ({audit_insert}) OR ({control_insert}) "
                f"OR (record_kind='{usage.TABLE}' AND usage_caller_id={IDENTITY}) OR ({MESSAGE_WRITE})")))
    for table in sorted(set(PRIVATE) - RECORDS.keys() - business.TABLES.keys()):
        rule = OWNER
        if table == 'agent_notifications':
            rule += ' AND (admin_only=0 OR (SELECT avatar_account_is_admin()))'
        policy(connection, (schema, table), runtime, service, rule)
    if 'town_visitor_requests' not in RECORDS:
        policy(connection, (schema, 'town_visitor_requests'), runtime, service, f'owner_id={IDENTITY}')
    users = sql.Identifier(schema, 'users')
    role = sql.Identifier(runtime)
    connection.execute(sql.SQL('REVOKE SELECT, INSERT, UPDATE, DELETE ON {} FROM {}').format(users, role))
    connection.execute(sql.SQL('GRANT SELECT(id,username,role,created_at,is_root,person_type,account_status,onboarding_stage)'
                               ', UPDATE(onboarding_stage,student_id,person_type) ON {} TO {}').format(users, role))
    connection.execute('DROP FUNCTION IF EXISTS avatar_rag_lexical_visible(text,text,text),'
                       'avatar_rag_vector_visible(text,text,text)')
    messages = sql.Identifier(schema, 'agent_dialogue_messages')
    connection.execute(sql.SQL('REVOKE UPDATE, DELETE ON {} FROM {}').format(messages, role))
    connection.execute(sql.SQL('GRANT UPDATE (speaker_user_id,state,transport_mode) ON {} TO {}').format(messages, role))
    if protect_collaboration:
        connection.execute('UPDATE avatar_rls_configuration SET revision=2')
    verify_row_security(connection, runtime, service)


def verify_row_security(connection, runtime, service):
    denied = (('INSERT,UPDATE,DELETE', sorted(RUNTIME_READ_ONLY)),
              ('SELECT,INSERT,UPDATE,DELETE', sorted(SERVICE_TABLES | set(auth.PRELOGIN))))
    if connection.execute('SELECT to_regclass(%s)', (METADATA,)).fetchone()[0] is not None:
        denied += (('SELECT', [name for name in METADATA_READ_ONLY if name!='avatar_rls_configuration']),)
    for privileges, names in denied:
        if connection.execute('SELECT EXISTS (SELECT FROM unnest(%s::text[]) AS name '
                              'WHERE has_table_privilege(%s,name,%s))', (names,runtime,privileges)).fetchone()[0]:
            raise ValueError('Unexpected runtime privileges on a system table')
    if connection.execute("SELECT has_function_privilege(%s,'avatar_emit(text[])','EXECUTE')", (runtime,)).fetchone()[0]:
        raise ValueError('Unexpected runtime access to the dispatch emitter')
    if connection.execute("""
        SELECT EXISTS(SELECT FROM pg_class c JOIN pg_roles r ON r.rolname IN (%s,%s)
          WHERE c.relnamespace=current_schema()::regnamespace AND c.relname=ANY(%s)
            AND has_table_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,DELETE'))
    """, (runtime, service, sorted(RESTRICTED_CATALOG))).fetchone()[0]:
        raise ValueError('Database login roles cannot access protected directory or key material')
    if connection.execute("""SELECT EXISTS(SELECT FROM pg_proc p
        WHERE p.pronamespace=current_schema()::regnamespace AND p.prosecdef AND
          (NOT EXISTS(SELECT FROM unnest(p.proconfig) cfg WHERE starts_with(cfg,'search_path='))
           OR EXISTS(SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                     WHERE a.grantee=0 AND a.privilege_type='EXECUTE')))""").fetchone()[0]:
        raise ValueError('Unsafe SECURITY DEFINER function privileges or search path')
    invalid = connection.execute("""SELECT EXISTS(SELECT FROM pg_roles WHERE rolname IN (%s,%s)
        AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication))""",
                                 (runtime, service)).fetchone()[0]
    if invalid:
        raise ValueError('Unexpected privileges on an RLS login role')
    phase = POLICY_TABLES - business.TABLES.keys()
    partitions = {table for _, table in all_user_tables(connection)}
    attached = {table for (table,) in connection.execute("""SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid=i.inhrelid WHERE i.inhparent='avatar_user_data'::regclass""")}
    if partitions | {identity.SYSTEM_PARTITION} != attached:
        raise ValueError('User data partitions do not match the account registry')
    if not private_records_migrated(connection):
        raise ValueError('Private account record migration is required')
    if not account_records_migrated(connection):
        raise ValueError('Account record migration is required')
    if not identity_records_migrated(connection):
        raise ValueError('Identity record migration is required')
    if not wire_records_migrated(connection):
        raise ValueError('Peer protocol record migration is required')
    if not auth_records_migrated(connection):
        raise ValueError('Authentication record migration is required')
    if connection.execute('''SELECT relkind FROM pg_class WHERE oid='users'::regclass
        AND 'security_barrier=true'=ANY(reloptions)''').fetchone() != ('v',):
        raise ValueError('Account metadata view is missing or unsafe')
    if connection.execute("""SELECT relkind FROM pg_class WHERE oid='chat_message_tables'::regclass
        AND 'security_barrier=true'=ANY(reloptions)""").fetchone() != ('v',):
        raise ValueError('Chat partition registry view is missing or unsafe')
    if not aip_records_migrated(connection):
        raise ValueError('Personal AIP record migration is required')
    if not everos_records_migrated(connection):
        raise ValueError('EverOS record migration is required')
    if not rag_records_migrated(connection):
        raise ValueError('RAG search record migration is required')
    if not usage_records_migrated(connection):
        raise ValueError('Model usage record migration is required')
    if not chat_references_migrated(connection):
        raise ValueError('Chat reference migration is required')
    if not session_skills_migrated(connection):
        raise ValueError('Session skill record migration is required')
    if not loop_records_migrated(connection):
        raise ValueError('Loop checkpoint migration is required')
    if not submission_records_migrated(connection):
        raise ValueError('Profile submission migration is required')
    if not soul_builds_migrated(connection):
        raise ValueError('Soul build record migration is required')
    if not diagrams_migrated(connection):
        raise ValueError('Conversation diagram migration is required')
    if not business_records_migrated(connection):
        raise ValueError('Business record migration is required')
    expected_views = business.VIEWS | {SUBMISSIONS, SOUL_BUILDS, DIAGRAMS, account.WRITE_VIEW_PREFIX + SOUL_BUILDS, account.WRITE_VIEW_PREFIX + DIAGRAMS} | loop.RECORDS.keys() | loop.WRITE_VIEWS | {skills.TABLE, skills.WRITE_VIEW} | refs.RECORDS.keys() | refs.WRITE_VIEWS | usage.RECORDS.keys() | rag.RECORDS.keys() | rag.WRITE_VIEWS | everos.RECORDS.keys() | everos.WRITE_VIEWS | aip.RECORDS.keys() | ACCOUNT_RECORD_VIEWS | IDENTITY_RECORD_VIEWS | wire.RECORDS.keys() | (auth.RECORDS.keys() - {'users'})
    views = {name for (name,) in connection.execute('''SELECT relname FROM pg_class
        WHERE relnamespace=current_schema()::regnamespace AND relkind='v'
          AND 'security_invoker=true'=ANY(reloptions) AND relname=ANY(%s)''', (list(expected_views),))}
    if views != expected_views:
        raise ValueError('Account record views are missing or unsafe')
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
    migrated = business_records_migrated(connection)
    if only_collaboration and migrated:
        raise ValueError('Restore the previous layout to roll back collaboration RLS independently')
    tables = set(COLLABORATION) if only_collaboration else (POLICY_TABLES - (business.TABLES.keys() if migrated else set())) | {
        name for _, name in all_user_tables(connection)}
    for table in tables:
        relation = sql.Identifier(schema, table)
        for label in POLICY_NAMES:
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
    if migrated:
        remove_business_access(connection)
    if connection.execute('SELECT to_regclass(%s)', (METADATA,)).fetchone()[0] is not None:
        drop_rls_configuration_view(connection)
        connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION ' + RECOVERY_STAMP + ' FROM {}').format(sql.Identifier(service)))
    else:
        connection.execute('DROP TABLE avatar_rls_configuration')
    roles = sql.SQL(',').join(map(sql.Identifier, (runtime, service)))
    ns = sql.Identifier(schema)
    connection.execute(sql.SQL('REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM {}').format(ns, roles))
    connection.execute(sql.SQL('REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM {}').format(ns, roles))
    connection.execute(sql.SQL('REVOKE ALL ON FUNCTION avatar_ensure_user_chat_table(text), avatar_drop_user_chat_table(text) FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION {} FROM {}').format(PORT_LOOKUP, roles))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION avatar_chat_registry_visible(text),'
                               'avatar_embedding_configured(text), avatar_own_profile_overview(text), avatar_usernames(text[]) FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION avatar_find_login_account(text,text), avatar_read_session(text,double precision,text,integer),'
                               'avatar_consume_bound_entry(text,text,text), avatar_delete_empty_account(text), avatar_account_is_admin() FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION '
                               + ', '.join(INBOX_FUNCTIONS)
                               + ' FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION avatar_aip_delivery(bigint,text,boolean),'
                               'avatar_peer_metadata_allowed(text,boolean), avatar_wire_insert_owner(text),'
                               'avatar_wire_reverse_fingerprint(text,text,text), avatar_everos_owner(text) FROM {}').format(roles))
    connection.execute(sql.SQL('REVOKE USAGE ON SCHEMA {} FROM {}').format(ns, roles))
