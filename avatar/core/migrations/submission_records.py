"""Consolidate profile reviews while preserving the approval job's foreign key."""

from psycopg import sql

from avatar.core.migrations import submission_record_types as submission
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.identity_record_types import SYSTEM_PARTITION
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _copy_records, _shape_constraint, install_global_text_key
from avatar.core.schema.performance import first_migration


def submission_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (submission.MIGRATION,)).fetchone()
            is not None)


def _install_view(connection, schema):
    columns = submission.COLUMNS
    projection = [f'{field} AS {name}' for field, name in columns.items()]
    projection.insert(1, 'user_id')
    system = projection.copy()
    system[1] = 'NULL::text AS user_id'
    scope = f"record_kind='{submission.TABLE}'"
    connection.execute(f"""CREATE VIEW {submission.TABLE} WITH (security_invoker=true) AS
        SELECT {','.join(projection)} FROM {PARENT} WHERE {scope} AND user_id<>''
        UNION ALL
        SELECT {','.join(system)} FROM {PARENT} WHERE {scope} AND user_id=''""")
    for name, value in submission.DEFAULTS.items():
        connection.execute(f'ALTER VIEW {submission.TABLE} ALTER COLUMN {name} SET DEFAULT {value}')
    inputs = ','.join(f'NEW.{name}' for name in columns.values())
    old_row = f"{scope} AND user_id=coalesce(OLD.user_id,'') AND submission_id=OLD.id"
    # Change only fields touched by the view update so concurrent changes to other columns survive.
    updates = ','.join(f'{field}=CASE WHEN NEW.{name} IS DISTINCT FROM OLD.{name} THEN NEW.{name} ELSE {field} END'
                       for field, name in columns.items())
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_write_profile_submission() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='DELETE' THEN
                DELETE FROM {PARENT} WHERE {old_row};
                IF FOUND THEN RETURN OLD; END IF;
                RETURN NULL;
            END IF;
            IF TG_OP='UPDATE' THEN
                IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='profile submission owner is immutable';
                END IF;
                UPDATE {PARENT} SET {updates} WHERE {old_row};
                IF FOUND THEN RETURN NEW; END IF;
                RETURN NULL;
            END IF;
            INSERT INTO {PARENT}(id,record_kind,user_id,{','.join(columns)})
                VALUES(nextval('avatar_user_record_id_seq'),'{submission.TABLE}',coalesce(NEW.user_id,''),{inputs});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_write_profile_submission() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_write_profile_submission
        INSTEAD OF INSERT OR UPDATE OR DELETE ON {submission.TABLE}
        FOR EACH ROW EXECUTE FUNCTION avatar_write_profile_submission()""")


def migrate_submission_records(connection):
    if not first_migration(connection, submission.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f'LOCK TABLE {PARENT},{submission.TABLE} IN ACCESS EXCLUSIVE MODE')
    fields = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in submission.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True,
                              chat_references=True, session_skills=True, loop_records=True, submission_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {fields},
        ADD COLUMN submission_owner_id text GENERATED ALWAYS AS
            (CASE WHEN record_kind='{submission.TABLE}' THEN nullif(user_id,'') END) STORED
            REFERENCES {IDENTITY_INDEX}(id),
        ADD COLUMN auth_submission_kind text GENERATED ALWAYS AS
            (CASE WHEN auth_submission_id IS NOT NULL THEN '{submission.TABLE}' END) STORED,
        DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    connection.execute(f'ALTER TABLE {PARENT} ADD FOREIGN KEY(submission_reviewer) REFERENCES {IDENTITY_INDEX}(id)')
    connection.execute(f"""ALTER TABLE {SYSTEM_PARTITION} DROP CONSTRAINT avatar_system_record_kinds,
        ADD CONSTRAINT avatar_system_record_kinds CHECK (record_kind IN
            ('audit_events','account_reviews','sessions','platform_entry_tokens','provision_jobs','model_calls',
             '{submission.TABLE}'))""")
    install_global_text_key(connection, schema, submission.TABLE, 'submission_id')
    _copy_records(connection, submission.TABLE, None, tuple(submission.COLUMNS), None,
                  source=sql.SQL("SELECT coalesce(old.user_id,''),{} FROM profile_submissions old"))
    connection.execute(f"""ALTER TABLE {PARENT} DROP CONSTRAINT avatar_user_data_auth_submission_id_fkey,
        ADD FOREIGN KEY (auth_submission_kind,auth_submission_id) REFERENCES {KEY_TABLE}(record_kind,business_key)""")
    connection.execute(f'DROP TABLE {submission.TABLE}')
    _install_view(connection, schema)
    for name, columns, predicate in (
        ('submission_business_id', 'submission_id', f"record_kind='{submission.TABLE}'"),
        ('submission_owner_time', 'user_id,submission_submitted_at', f"record_kind='{submission.TABLE}'"),
        ('profile_review_pending', 'submission_submitted_at,submission_id',
         f"record_kind='{submission.TABLE}' AND submission_status='pending'"),
        ('submission_owner_fk', 'submission_owner_id', 'submission_owner_id IS NOT NULL'),
        ('submission_reviewer_fk', 'submission_reviewer', 'submission_reviewer IS NOT NULL'),
        ('submission_provision_fk', 'auth_submission_kind,auth_submission_id', 'auth_submission_id IS NOT NULL'),
    ):
        connection.execute(f'CREATE INDEX {name} ON {PARENT}({columns}) WHERE {predicate}')
