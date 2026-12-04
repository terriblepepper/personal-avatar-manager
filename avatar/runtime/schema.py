"""Install the application stores inside the database startup transaction."""
from avatar.contracts.profile_fields import FIELDS, FIXED_PUBLIC_FIELDS
from avatar.core.migrations.identity_records import identity_records_migrated
from avatar.core.postgres_schema import install_core_schema
from avatar.core.private_access import install_avatar_directory
from avatar.knowledge.everos_storage import ensure_schema
from avatar.protocols.tasks.store import initialize_system_tasks
from avatar.rag.stores.postgres import install_vector_schema


def install_schema(connection):
    install_core_schema(connection)
    if identity_records_migrated(connection):
        install_avatar_directory(connection, FIELDS, FIXED_PUBLIC_FIELDS)
    initialize_system_tasks(connection)
    install_vector_schema(connection)
    ensure_schema(connection)


def main():
    import argparse
    import os

    import psycopg
    from avatar.core.postgres import SCHEMA_LOCK, WRITE_LOCK, lock_schema_transaction
    from avatar.core.row_security import install_row_security, remove_row_security

    parser = argparse.ArgumentParser(description='Migrate PostgreSQL and install application row security')
    parser.add_argument('--runtime-role', required=True)
    parser.add_argument('--service-role', required=True)
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('--phase', choices=('private', 'collaboration', 'all'), default='all')
    args = parser.parse_args()
    with psycopg.connect(os.environ['AVATAR_PG_MIGRATION_URL']) as connection:
        lock_schema_transaction(connection, SCHEMA_LOCK)
        lock_schema_transaction(connection, WRITE_LOCK)
        if args.rollback:
            remove_row_security(connection, args.runtime_role, args.service_role,
                                only_collaboration=args.phase == "collaboration")
        else:
            install_schema(connection)
            install_row_security(connection, args.runtime_role, args.service_role,
                                 protect_collaboration=args.phase != "private")


if __name__ == '__main__':
    main()
