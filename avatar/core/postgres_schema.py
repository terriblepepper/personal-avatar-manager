"""Install the PostgreSQL domains and upgrade existing data in one locked transaction."""
from avatar.core.chat_messages import install_chat_table_functions
from avatar.core.migrations.identity_records import identity_records_migrated, migrate_identity_records
from avatar.core.migrations.user_data import (account_records_migrated, install_port_lookup,
                                             install_user_data_parent, migrate_account_records,
                                             migrate_private_records, migrate_user_data, private_records_migrated)
from avatar.core.migrations.wire_records import migrate_wire_records, wire_records_migrated
from avatar.core.dispatch_schema import install_dispatch
from avatar.core.postgres_helpers import STATEMENTS as HELPERS, install_file_search_key
from avatar.core.private_access import install_shared_sources
from avatar.core.postgres_schema_runs import STATEMENTS as RUNS
from avatar.core.schema import accounts, assets, chat, collaboration, protocol
from avatar.core.schema.performance import install_business_keys, install_indexes
from avatar.core.schema.upgrades import upgrade


def install_core_schema(connection):
    install_business_keys(connection)
    migrated = private_records_migrated(connection)
    accounts_migrated = account_records_migrated(connection)
    identities_migrated = identity_records_migrated(connection)
    if not wire_records_migrated(connection):
        for statement in protocol.WIRE_RECORDS_LEGACY:
            connection.execute(statement)
    for domain in (accounts, assets, chat, protocol, collaboration):
        for statement in domain.STATEMENTS:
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
    for statement in (*HELPERS, *RUNS):
        connection.execute(statement)
    install_user_data_parent(connection)
    install_chat_table_functions(connection)
    install_file_search_key(connection)
    upgrade(connection, private_records=migrated, account_records=accounts_migrated)
    migrate_user_data(connection)
    install_indexes(connection)
    migrate_private_records(connection)
    migrate_account_records(connection)
    migrate_identity_records(connection)
    migrate_wire_records(connection)
    install_dispatch(connection, account_records=account_records_migrated(connection),
                     identity_records=identity_records_migrated(connection))
    install_port_lookup(connection)
    install_shared_sources(connection)
