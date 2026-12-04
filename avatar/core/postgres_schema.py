"""Install the PostgreSQL domains and upgrade existing data in one locked transaction."""
from avatar.core.chat_messages import install_chat_table_functions
from avatar.core.migrations.user_data import install_user_data_parent, migrate_user_data
from avatar.core.postgres_helpers import STATEMENTS as HELPERS, install_file_search_key
from avatar.core.postgres_schema_runs import STATEMENTS as RUNS
from avatar.core.schema import accounts, assets, chat, collaboration, protocol
from avatar.core.schema.performance import install_business_keys, install_indexes
from avatar.core.schema.upgrades import upgrade


def install_core_schema(connection):
    install_business_keys(connection)
    for domain in (accounts, assets, chat, protocol, collaboration):
        for statement in domain.STATEMENTS:
            connection.execute(statement)
    for statement in (*HELPERS, *RUNS):
        connection.execute(statement)
    install_user_data_parent(connection)
    install_chat_table_functions(connection)
    install_file_search_key(connection)
    upgrade(connection)
    migrate_user_data(connection)
    install_indexes(connection)
