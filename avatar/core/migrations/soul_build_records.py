"""Preserve build identities, ownership and active-build references in user data."""

from psycopg import sql

from avatar.core.migrations import soul_build_types as builds
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import PARENT, _copy_records, _install_views, _shape_constraint, install_global_text_key
from avatar.core.schema.performance import first_migration


def soul_builds_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (builds.MIGRATION,)).fetchone()
            is not None)


def migrate_soul_build_records(connection):
    if not first_migration(connection, builds.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f'LOCK TABLE {PARENT},{builds.TABLE} IN ACCESS EXCLUSIVE MODE')
    fields = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in builds.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True,
                              chat_references=True, session_skills=True, loop_records=True, submission_records=True,
                              soul_build_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {fields},
        ADD COLUMN build_owner_id text GENERATED ALWAYS AS
            (CASE WHEN record_kind='{builds.TABLE}' THEN user_id END) STORED REFERENCES {IDENTITY_INDEX}(id),
        DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    connection.execute(f'ALTER TABLE {PARENT} ADD FOREIGN KEY(build_reviewer) REFERENCES {IDENTITY_INDEX}(id)')
    install_global_text_key(connection, schema, builds.TABLE, 'build_id')
    _copy_records(connection, builds.TABLE, 'user_id', tuple(builds.COLUMNS), None)
    connection.execute(f"""ALTER TABLE {PARENT} ADD UNIQUE (user_id,build_id),
        DROP CONSTRAINT avatar_user_data_user_id_soul_build_id_fkey,
        ADD FOREIGN KEY(user_id,soul_build_id) REFERENCES {PARENT}(user_id,build_id)""")
    connection.execute('DROP VIEW IF EXISTS avatar_approved_soul_styles')
    connection.execute(f'DROP TABLE {builds.TABLE}')
    _install_views(connection, builds.RECORDS)
    for name, columns, predicate in (
        ('soul_build_number', 'build_id', f"record_kind='{builds.TABLE}'"),
        ('soul_builds_queue', 'build_status,build_created_at', f"record_kind='{builds.TABLE}'"),
        ('soul_builds_owner', 'user_id,build_created_at', f"record_kind='{builds.TABLE}'"),
        ('soul_build_owner_fk', 'build_owner_id', 'build_owner_id IS NOT NULL'),
        ('soul_build_reviewer_fk', 'build_reviewer', 'build_reviewer IS NOT NULL'),
        ('soul_active_build_fk', 'user_id,soul_build_id', 'soul_build_id IS NOT NULL'),
    ):
        connection.execute(f'CREATE INDEX {name} ON {PARENT}({columns}) WHERE {predicate}')
