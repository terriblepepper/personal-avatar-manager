"""Install the PostgreSQL domains and upgrade existing data in one locked transaction."""
from avatar.core.migrations.activity_records import install_activity_locations
from avatar.core.migrations.aip_record_types import REGISTRY as AIP_REGISTRY
from avatar.core.migrations.aip_records import aip_records_migrated, migrate_aip_records
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.auth_records import (auth_records_migrated, finish_account_index,
                                                 install_session_lookup, migrate_auth_records)
from avatar.core.chat_messages import install_chat_table_functions
from avatar.core.migrations.business_record_types import legacy_ddl
from avatar.core.migrations.business_records import business_records_migrated, migrate_business_records
from avatar.core.migrations.chat_references import chat_references_migrated, migrate_chat_references
from avatar.core.migrations.chat_registry import migrate_chat_registry
from avatar.core.migrations.diagram_records import diagrams_migrated, migrate_diagrams
from avatar.core.migrations.everos_records import everos_records_migrated, install_everos_records
from avatar.core.migrations.identity_records import identity_records_migrated, migrate_identity_records
from avatar.core.migrations.loop_records import loop_records_migrated, migrate_loop_records
from avatar.core.migrations.user_data import (account_records_migrated, install_port_lookup,
                                             install_user_data_parent, migrate_account_records,
                                             migrate_private_records, migrate_user_data, private_records_migrated)
from avatar.core.migrations.prelogin_records import migrate_prelogin_records
from avatar.core.migrations.rag_records import install_rag_records, rag_records_migrated
from avatar.core.migrations.system_records import PUBLIC as SYSTEM_CONFIGURATION, system_relation_ddl
from avatar.core.migrations.session_skill_records import migrate_session_skills, session_skills_migrated
from avatar.core.migrations.soul_build_records import migrate_soul_build_records, soul_builds_migrated
from avatar.core.migrations.submission_records import migrate_submission_records, submission_records_migrated
from avatar.core.migrations.usage_records import install_usage_records, usage_records_migrated
from avatar.core.migrations.wire_records import migrate_wire_records, wire_records_migrated
from avatar.core.dispatch_schema import install_dispatch
from avatar.core.postgres_helpers import (STATEMENTS as HELPERS, install_embedding_status,
                                         install_file_search_key, install_profile_overview)
from avatar.core.private_access import install_shared_sources
from avatar.core.postgres_schema_runs import STATEMENTS as RUNS
from avatar.core.row_security import install_row_security
from avatar.core.schema import accounts, assets, chat, collaboration, protocol
from avatar.core.schema.performance import install_business_keys, install_indexes
from avatar.core.schema.upgrades import upgrade


def install_core_schema(connection, *, install_directory=None):
    install_business_keys(connection)
    migrated = private_records_migrated(connection)
    accounts_migrated = account_records_migrated(connection)
    identities_migrated = identity_records_migrated(connection)
    auth_migrated = auth_records_migrated(connection)
    aip_migrated = aip_records_migrated(connection)
    refs_migrated = chat_references_migrated(connection)
    if not auth_migrated:
        for statement in accounts.AUTH_LEGACY:
            connection.execute(statement)
    if not wire_records_migrated(connection):
        for statement in protocol.WIRE_RECORDS_LEGACY:
            connection.execute(statement)
    if not aip_migrated:
        for statement in protocol.AIP_LEGACY:
            connection.execute(statement)
    submissions_migrated = submission_records_migrated(connection)
    builds_migrated = soul_builds_migrated(connection)
    diagrams_installed = diagrams_migrated(connection)
    business_installed = business_records_migrated(connection)
    system_configuration = connection.execute(
        "SELECT to_regclass('avatar_system_write_platform_model_defaults') IS NOT NULL"
    ).fetchone()[0]
    for domain in (accounts, assets, chat, protocol, collaboration):
        statements = domain.STATEMENTS
        if domain is accounts and not submissions_migrated:
            statements += accounts.SUBMISSIONS_LEGACY
        if domain is assets and not builds_migrated:
            statements += assets.SOUL_BUILDS_LEGACY
        if domain is chat and not diagrams_installed:
            statements += chat.DIAGRAMS_LEGACY
        for statement in statements:
            if ((business_installed and legacy_ddl(statement))
                    or (system_configuration and system_relation_ddl(statement,SYSTEM_CONFIGURATION))):
                continue
            connection.execute(statement.replace('REFERENCES users(id)', f'REFERENCES {IDENTITY_INDEX}(id)')
                               if auth_migrated else statement)
        if domain is accounts and not auth_migrated:
            for statement in accounts.PROVISION_LEGACY:
                connection.execute(statement)
        if not migrated:
            for statement in getattr(domain, 'PRIVATE_LEGACY', ()):
                connection.execute(statement)
        if not accounts_migrated:
            for statement in getattr(domain, 'ACCOUNT_RECORDS_LEGACY', ()):
                connection.execute(statement)
        if not identities_migrated:
            for statement in getattr(domain, 'IDENTITY_RECORDS_LEGACY', ()):
                connection.execute(statement)
    if not refs_migrated:
        for statement in chat.CHAT_FILE_USAGE_LEGACY:
            connection.execute(statement)
    if not session_skills_migrated(connection):
        for statement in chat.CHAT_SESSION_SKILLS_LEGACY:
            connection.execute(statement)
    legacy_runs = () if loop_records_migrated(connection) else RUNS
    for statement in (*HELPERS, *legacy_runs):
        if auth_migrated:
            statement = statement.replace('REFERENCES users(id)', f'REFERENCES {IDENTITY_INDEX}(id)')
        if aip_migrated:
            statement = statement.replace('REFERENCES avatar_aip_tasks(task_number)',
                                          f'REFERENCES {AIP_REGISTRY}(task_number)')
        connection.execute(statement)
    install_user_data_parent(connection, soul_builds=builds_migrated, business_records=business_installed)
    install_chat_table_functions(connection, account_relation=IDENTITY_INDEX if auth_migrated else "users")
    install_file_search_key(connection)
    upgrade(connection, private_records=migrated, account_records=accounts_migrated,
            auth_migrated=auth_migrated, refs_migrated=refs_migrated, submissions_migrated=submissions_migrated,
            diagrams_migrated=diagrams_installed, business_records=business_installed)
    migrate_user_data(connection)
    install_indexes(connection)
    migrate_private_records(connection)
    migrate_account_records(connection)
    migrate_identity_records(connection)
    migrate_wire_records(connection)
    migrate_auth_records(connection)
    if auth_records_migrated(connection):
        migrate_aip_records(connection)
    if aip_records_migrated(connection):
        install_everos_records(connection)
    if everos_records_migrated(connection):
        install_rag_records(connection)
    if rag_records_migrated(connection):
        install_usage_records(connection)
    if usage_records_migrated(connection):
        migrate_chat_references(connection)
    if chat_references_migrated(connection):
        migrate_session_skills(connection)
    if session_skills_migrated(connection):
        migrate_loop_records(connection)
    if loop_records_migrated(connection):
        migrate_submission_records(connection)
    if submission_records_migrated(connection):
        migrate_soul_build_records(connection)
    if soul_builds_migrated(connection):
        migrate_diagrams(connection)
    if diagrams_migrated(connection):
        migrate_business_records(connection)
    if business_records_migrated(connection):
        install_session_lookup(connection)
        install_activity_locations(connection)
        migrate_chat_registry(connection)
        migrate_prelogin_records(connection)
        install_embedding_status(connection)
        install_profile_overview(connection)
    install_dispatch(connection, account_records=account_records_migrated(connection),
                     identity_records=identity_records_migrated(connection), auth_records=auth_records_migrated(connection),
                     submission_records=submission_records_migrated(connection),
                     soul_build_records=soul_builds_migrated(connection), business_records=business_records_migrated(connection))
    install_port_lookup(connection)
    install_shared_sources(connection, soul_build_records=soul_builds_migrated(connection))
    if install_directory and identity_records_migrated(connection):
        install_directory(connection)
    if auth_records_migrated(connection):
        if (not auth_migrated or not business_installed) and connection.execute("SELECT to_regclass('avatar_rls_configuration')").fetchone()[0]:
            runtime, service, revision = connection.execute(
                'SELECT runtime_role::text,service_role::text,revision FROM avatar_rls_configuration').fetchone()
            install_row_security(connection, runtime, service, protect_collaboration=revision == 2)
        finish_account_index(connection)
