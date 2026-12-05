"""Install the application stores inside the database startup transaction."""
from functools import partial

from avatar.contracts.profile_fields import FIELDS, FIXED_PUBLIC_FIELDS
from avatar.core.migrations.business_records import business_records_migrated
from avatar.core.postgres_schema import install_core_schema
from avatar.core.migrations.key_directory import migrate_key_directory
from avatar.core.migrations.schema_metadata import migrate_schema_metadata
from avatar.core.migrations.system_records import migrate_system_configuration, migrate_system_ledger
from avatar.core.private_access import install_avatar_directory
from avatar.protocols.tasks.store import initialize_system_tasks


def install_schema(connection):
    install_core_schema(connection, install_directory=partial(install_avatar_directory,
        profile_fields=FIELDS, fixed_public_fields=FIXED_PUBLIC_FIELDS))
    initialize_system_tasks(connection)
    if business_records_migrated(connection):
        migrate_system_configuration(connection)
        migrate_system_ledger(connection)
        migrate_schema_metadata(connection)
        migrate_key_directory(connection)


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
