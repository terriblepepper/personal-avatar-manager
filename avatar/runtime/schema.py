"""Install and verify the native PostgreSQL schema for the application."""
from avatar.runtime.domain_schema import domain_schema_registry, install_domain_schema


def install_schema(connection):
    from avatar.runtime.schema_access import install_native_projections

    install_domain_schema(connection)
    install_native_projections(connection)


def has_existing_account(connection):
    from avatar.accounts.repository import has_root_account

    return has_root_account(connection)


def verify_schema(connection, runtime_role, service_role):
    from avatar.runtime.schema_access import verify_target_security

    domain_schema_registry().verify(connection)
    verify_target_security(connection, runtime_role, service_role)


def main():
    import argparse
    import os

    import psycopg

    from avatar.core.postgres import SCHEMA_LOCK, WRITE_LOCK, lock_schema_transaction

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-role', required=True)
    parser.add_argument('--service-role', required=True)
    args = parser.parse_args()

    from avatar.runtime.schema_access import install_target_security

    dsn = os.environ.get('AVATAR_PG_MIGRATION_URL')
    if not dsn:
        parser.error('AVATAR_PG_MIGRATION_URL must select the schema owner')
    with psycopg.connect(dsn) as connection:
        lock_schema_transaction(connection, SCHEMA_LOCK)
        lock_schema_transaction(connection, WRITE_LOCK)
        install_domain_schema(connection)
        install_target_security(connection, args.runtime_role, args.service_role)
        verify_schema(connection, args.runtime_role, args.service_role)


if __name__ == '__main__':
    main()
