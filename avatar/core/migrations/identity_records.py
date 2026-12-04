"""Consolidate identity, review, audit and task control ledgers."""

from psycopg import sql

from avatar.core.migrations import identity_record_types as identity
from avatar.core.migrations.user_data import PARENT, _copy_records, _install_views, _shape_constraint
from avatar.core.schema.performance import first_migration


def identity_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (identity.MIGRATION,)).fetchone()
            is not None)


def _install_keys(connection, schema):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_register_identity_record_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE new_key text; old_key text;
        BEGIN
            new_key := CASE WHEN NEW.record_kind='avatar_records' THEN NEW.avatar_aic ELSE NEW.identity_event_id::text END;
            IF TG_OP='UPDATE' THEN
                old_key := CASE WHEN OLD.record_kind='avatar_records' THEN OLD.avatar_aic ELSE OLD.identity_event_id::text END;
                IF new_key=old_key THEN RETURN NULL; END IF;
                DELETE FROM avatar_user_record_keys
                    WHERE record_kind=NEW.record_kind AND business_key=old_key AND user_id=OLD.user_id AND storage_id=OLD.id;
            END IF;
            INSERT INTO avatar_user_record_keys VALUES(NEW.record_kind,new_key,NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_identity_record_key() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_register_identity_record_key
        AFTER INSERT OR UPDATE OF avatar_aic,identity_event_id ON {PARENT} FOR EACH ROW
        WHEN (NEW.record_kind IN ('avatar_records','audit_events','account_reviews'))
        EXECUTE FUNCTION avatar_register_identity_record_key()""")


def _install_event_view(connection, schema, table):
    fields = identity.RECORDS[table][1].split()
    names = identity.COLUMN_NAMES | {'profile_reason': 'reason'}
    output = {field: names.get(field, field) for field in fields}
    projection = [f'{field} AS {name}' for field, name in output.items()]
    projection.insert(1, 'user_id')
    system_projection = projection.copy()
    system_projection[1] = 'NULL::text AS user_id'
    connection.execute(f"""CREATE VIEW {table} WITH (security_invoker=true) AS
        SELECT {', '.join(projection)} FROM {PARENT} WHERE record_kind='{table}' AND user_id<>''
        UNION ALL
        SELECT {', '.join(system_projection)} FROM {PARENT} WHERE record_kind='{table}' AND user_id=''""")
    connection.execute(f"ALTER VIEW {table} ALTER COLUMN id SET DEFAULT nextval('{table}_id_seq')")
    scope = f"record_kind='{table}' AND user_id=coalesce(OLD.user_id,'') AND identity_event_id=OLD.id"
    updates = ','.join(f'{field}=NEW.{name}' for field, name in output.items())
    inputs = ','.join(f'NEW.{name}' for name in output.values())
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_write_{table}() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='DELETE' THEN
                DELETE FROM {PARENT} WHERE {scope};
                IF FOUND THEN RETURN OLD; END IF;
                RETURN NULL;
            END IF;
            IF TG_OP='UPDATE' THEN
                IF NEW.user_id IS NOT DISTINCT FROM OLD.user_id THEN
                    UPDATE {PARENT} SET {updates} WHERE {scope};
                    IF FOUND THEN RETURN NEW; END IF;
                    RETURN NULL;
                END IF;
                DELETE FROM {PARENT} WHERE {scope};
                IF NOT FOUND THEN RETURN NULL; END IF;
            END IF;
            INSERT INTO {PARENT}(id,record_kind,user_id,{','.join(fields)})
                VALUES(nextval('avatar_user_record_id_seq'),'{table}',coalesce(NEW.user_id,''),{inputs});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(f"REVOKE EXECUTE ON FUNCTION avatar_write_{table}() FROM PUBLIC")
    connection.execute(f"""CREATE TRIGGER avatar_write_{table} INSTEAD OF INSERT OR UPDATE OR DELETE
        ON {table} FOR EACH ROW EXECUTE FUNCTION avatar_write_{table}()""")


def _install_protocol_controls(connection, schema):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_insert_protocol_control() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {}, pg_temp AS $body$
        DECLARE task_owner text;
        BEGIN
            SELECT user_id INTO STRICT task_owner FROM agent_dialogues WHERE id=NEW.task_id;
            INSERT INTO avatar_user_data(id,user_id,record_kind,control_task_id,action,control_status,control_next_attempt,error)
                VALUES(nextval('avatar_user_record_id_seq'),task_owner,'agent_protocol_controls',NEW.task_id,NEW.action,
                       NEW.status,NEW.next_attempt,NEW.error)
                ON CONFLICT(user_id,control_task_id) WHERE control_task_id IS NOT NULL DO NOTHING;
            IF FOUND THEN RETURN NEW; END IF;
            RETURN NULL;
        EXCEPTION WHEN no_data_found THEN
            RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='protocol control task unavailable';
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_insert_protocol_control() FROM PUBLIC')
    connection.execute("""CREATE TRIGGER avatar_insert_protocol_control INSTEAD OF INSERT ON agent_protocol_controls
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_protocol_control()""")
    for column,value in identity.RECORDS['agent_protocol_controls'][2].items():
        connection.execute(f'ALTER VIEW agent_protocol_controls ALTER COLUMN {column} SET DEFAULT {value}')


def migrate_identity_records(connection):
    if not first_migration(connection, identity.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute('LOCK TABLE avatar_user_data,avatar_records,account_reviews,audit_events,agent_protocol_controls IN ACCESS EXCLUSIVE MODE')
    connection.execute("ALTER TABLE users ADD CONSTRAINT avatar_user_id_not_empty CHECK (id<>'')")
    connection.execute('ALTER TABLE agent_dialogues ADD UNIQUE(user_id,id)')
    columns = ','.join(f'ADD COLUMN {column} {kind}' for column,kind in identity.FIELDS.items())
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN identity_record_owner text GENERATED ALWAYS AS (CASE WHEN record_kind IN
            ('avatar_records','audit_events','account_reviews','agent_protocol_controls') THEN nullif(user_id,'') END) STORED REFERENCES users(id),
        ADD FOREIGN KEY(reviewer_id) REFERENCES users(id),
        ADD FOREIGN KEY(audit_actor_id) REFERENCES users(id) ON DELETE SET NULL,
        ADD FOREIGN KEY(user_id,control_task_id) REFERENCES agent_dialogues(user_id,id) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({_shape_constraint(account_records=True, identity_records=True)})""")
    connection.execute(f"""CREATE TABLE {identity.SYSTEM_PARTITION} PARTITION OF {PARENT}
        (CHECK (record_kind IN ('audit_events','account_reviews'))) FOR VALUES IN ('')""")
    _install_keys(connection, schema)
    connection.execute(f"""CREATE UNIQUE INDEX identity_control_task ON {PARENT}(user_id,control_task_id)
        WHERE control_task_id IS NOT NULL""")
    connection.execute(f"""CREATE INDEX identity_controls_due ON {PARENT}(control_next_attempt)
        WHERE control_status='queued'""")
    connection.execute(f"""CREATE INDEX identity_public_aic ON {PARENT}(avatar_aic)
        WHERE avatar_aic IS NOT NULL""")
    connection.execute(f"""CREATE INDEX identity_audit_actor ON {PARENT}(audit_actor_id,identity_event_id)
        WHERE audit_actor_id IS NOT NULL""")
    connection.execute(f"""CREATE INDEX identity_events_by_id ON {PARENT}(identity_event_id DESC)
        WHERE identity_event_id IS NOT NULL""")
    connection.execute('ALTER SEQUENCE account_reviews_id_seq OWNED BY NONE')
    connection.execute('ALTER SEQUENCE audit_events_id_seq OWNED BY NONE')
    sources = {
        table: sql.SQL(f"SELECT coalesce(old.user_id,''),{{}} FROM {table} old")
        for table in ('account_reviews','audit_events')
    }
    sources['agent_protocol_controls'] = sql.SQL(
        'SELECT d.user_id,{} FROM agent_protocol_controls old JOIN agent_dialogues d ON d.id=old.task_id')
    for table, (identifier, fields, _, _) in identity.RECORDS.items():
        _copy_records(connection, table, 'user_id', tuple(fields.split()), identifier, source=sources.get(table))
    for table in identity.RECORDS:
        connection.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(table)))
    _install_views(connection, {name: identity.RECORDS[name] for name in ('avatar_records','agent_protocol_controls')})
    for table in ('audit_events','account_reviews'):
        _install_event_view(connection,schema,table)
    _install_protocol_controls(connection,schema)
