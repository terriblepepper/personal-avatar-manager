"""Preserve model-usage scope and its original business sequence."""

from psycopg import sql

from avatar.core.migrations import usage_record_types as usage
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.identity_record_types import SYSTEM_PARTITION
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _copy_records, _shape_constraint
from avatar.core.schema.performance import first_migration


def usage_records_migrated(connection):
    return connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (usage.MIGRATION,)).fetchone() is not None


def _install_key(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_usage_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF NEW.usage_row_id=OLD.usage_row_id THEN RETURN NULL; END IF;
                DELETE FROM {KEY_TABLE}
                    WHERE (record_kind,business_key,user_id,storage_id)=
                          (OLD.record_kind,OLD.usage_row_id::text,OLD.user_id,OLD.id);
            END IF;
            INSERT INTO {KEY_TABLE} VALUES(NEW.record_kind,NEW.usage_row_id::text,NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_usage_key() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_register_usage_key
        AFTER INSERT OR UPDATE OF usage_row_id ON {PARENT} FOR EACH ROW
        WHEN (NEW.record_kind='{usage.TABLE}') EXECUTE FUNCTION avatar_register_usage_key()""")


def _install_view(connection, schema, sequence):
    fields = usage.LAYOUT.split()
    output = [f'{name} AS {usage.COLUMN_NAMES[name]}' for name in fields]
    output.insert(1, 'user_id')
    system = output.copy()
    system[1] = 'NULL::text AS user_id'
    # Keep account filters on the raw partition key and preserve NULL for system records.
    connection.execute(f"""CREATE VIEW {usage.TABLE} WITH (security_invoker=true) AS
        SELECT {','.join(output)} FROM {PARENT} WHERE record_kind='{usage.TABLE}' AND user_id<>''
        UNION ALL
        SELECT {','.join(system)} FROM {PARENT} WHERE record_kind='{usage.TABLE}' AND user_id=''""")
    connection.execute(sql.SQL("ALTER VIEW model_calls ALTER COLUMN id SET DEFAULT nextval({}::regclass)")
                       .format(sql.Literal(sequence)))
    connection.execute("ALTER VIEW model_calls ALTER COLUMN purpose SET DEFAULT 'answer'")
    inputs = ','.join(f'NEW.{usage.COLUMN_NAMES[name]}' for name in fields)
    updates = ','.join(f'{name}=NEW.{usage.COLUMN_NAMES[name]}' for name in fields)
    scope = f"record_kind='{usage.TABLE}' AND user_id=coalesce(OLD.user_id,'') AND usage_row_id=OLD.id"
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_write_model_call() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='DELETE' THEN
                DELETE FROM {PARENT} WHERE {scope};
                IF FOUND THEN RETURN OLD; END IF;
                RETURN NULL;
            END IF;
            IF TG_OP='UPDATE' THEN
                IF NEW.user_id IS DISTINCT FROM OLD.user_id THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='model usage owner is immutable';
                END IF;
                UPDATE {PARENT} SET {updates} WHERE {scope};
                IF FOUND THEN RETURN NEW; END IF;
                RETURN NULL;
            END IF;
            INSERT INTO {PARENT}(id,record_kind,user_id,{','.join(fields)})
                VALUES(nextval('avatar_user_record_id_seq'),'{usage.TABLE}',coalesce(NEW.user_id,''),{inputs});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_write_model_call() FROM PUBLIC')
    connection.execute("""CREATE TRIGGER avatar_write_model_call INSTEAD OF INSERT OR UPDATE OR DELETE ON model_calls
        FOR EACH ROW EXECUTE FUNCTION avatar_write_model_call()""")


def install_usage_records(connection):
    if usage_records_migrated(connection):
        return
    connection.execute(f"""CREATE TABLE IF NOT EXISTS model_calls (
        id bigserial PRIMARY KEY, user_id text REFERENCES {IDENTITY_INDEX}(id), provider text NOT NULL,
        model text NOT NULL, usage text NOT NULL, created_at text NOT NULL, purpose text NOT NULL DEFAULT 'answer',
        caller_id text, conversation_id text)""")
    if not first_migration(connection, usage.MIGRATION):
        return
    (namespace,) = connection.execute('SELECT current_schema()').fetchone()
    schema = sql.Identifier(namespace)
    sequence = connection.execute("""SELECT n.nspname,c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.oid=pg_get_serial_sequence('model_calls','id')::regclass""").fetchone()
    if sequence is None:
        raise RuntimeError('Model call sequence is missing')
    sequence = sql.Identifier(*sequence)
    connection.execute(f"LOCK TABLE {PARENT},model_calls IN ACCESS EXCLUSIVE MODE")
    columns = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in usage.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True,
                              aip_records=True, everos_records=True, rag_records=True, usage_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN usage_owner_id text GENERATED ALWAYS AS
            (CASE WHEN record_kind='{usage.TABLE}' THEN nullif(user_id,'') END) STORED REFERENCES {IDENTITY_INDEX}(id),
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    connection.execute(f"""ALTER TABLE {SYSTEM_PARTITION} DROP CONSTRAINT avatar_system_record_kinds,
        ADD CONSTRAINT avatar_system_record_kinds CHECK (record_kind IN
            ('audit_events','account_reviews','sessions','platform_entry_tokens','provision_jobs','model_calls'))""")
    _install_key(connection, schema)
    _copy_records(connection, usage.TABLE, None, tuple(usage.LAYOUT.split()), None,
                  source=sql.SQL("SELECT coalesce(old.user_id,''),{} FROM model_calls old"))
    connection.execute(sql.SQL('ALTER SEQUENCE {} OWNED BY NONE').format(sequence))
    connection.execute('DROP TABLE model_calls')
    _install_view(connection, schema, sequence.as_string(connection))
    connection.execute(f"CREATE INDEX model_call_number ON {PARENT}(usage_row_id) WHERE record_kind='model_calls'")
    connection.execute(f"CREATE INDEX model_call_owner_fk ON {PARENT}(usage_owner_id) WHERE usage_owner_id IS NOT NULL")
