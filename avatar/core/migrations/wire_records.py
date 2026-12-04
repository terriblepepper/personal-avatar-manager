"""Move peer protocol ledgers into the partitions of their local AIC owners."""

from psycopg import sql

from avatar.core.migrations import wire_record_types as wire
from avatar.core.migrations.user_data import PARENT, _copy_records, _shape_constraint
from avatar.core.schema.performance import first_migration


def wire_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (wire.MIGRATION,)).fetchone()
            is not None)


def _install_owner_lookup(connection, schema):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_wire_owner(identity text) RETURNS text LANGUAGE sql STABLE
        SET search_path TO {}, pg_temp AS $body$
            SELECT CASE WHEN count(*)=1 THEN min(user_id) END FROM (
                SELECT user_id FROM avatar_user_data WHERE record_kind='avatar_records' AND avatar_aic=identity
                UNION
                SELECT user_id FROM avatar_user_data WHERE record_kind='avatar_identity_changes' AND old_aic=identity
                UNION
                SELECT user_id FROM avatar_user_data WHERE record_kind='avatar_identity_changes' AND new_aic=identity
            ) owners
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_wire_owner(text) FROM PUBLIC')
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_wire_service_access() RETURNS boolean LANGUAGE plpgsql STABLE
        SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF session_user=current_user OR to_regclass('avatar_rls_configuration') IS NULL THEN
                RETURN session_user=current_user;
            END IF;
            RETURN EXISTS (SELECT FROM avatar_rls_configuration WHERE service_role=session_user);
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_wire_service_access() FROM PUBLIC')
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_wire_insert_owner(identity text) RETURNS text LANGUAGE plpgsql STABLE
        SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE owner_id text := avatar_wire_owner(identity);
        BEGIN
            IF NOT avatar_wire_service_access() AND (owner_id IS NULL OR
                owner_id IS DISTINCT FROM nullif(current_setting('avatar.user_id',true),'')) THEN
                RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='peer protocol record owner mismatch';
            END IF;
            IF owner_id IS NULL THEN
                RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='peer protocol AIC has no unique local owner';
            END IF;
            RETURN owner_id;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_wire_insert_owner(text) FROM PUBLIC')


def _install_keys(connection, schema, kinds):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_register_wire_keys() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path TO {}, pg_temp AS $body$
        DECLARE latest_key text;
        BEGIN
            IF TG_OP='INSERT' THEN
                IF avatar_wire_owner(NEW.wire_local_aic) IS DISTINCT FROM NEW.user_id THEN
                    RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='peer protocol record owner mismatch';
                END IF;
                INSERT INTO avatar_user_record_keys VALUES (NEW.record_kind,
                    CASE WHEN NEW.record_kind='agent_wire_delegated_results' THEN
                        jsonb_build_array(NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,NEW.wire_result_id)::text
                    ELSE jsonb_build_array(NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_command_id)::text END,
                    NEW.user_id,NEW.id);
                IF NEW.record_kind='agent_wire_results' THEN
                    INSERT INTO avatar_user_record_keys
                        VALUES ('wire-result-number',NEW.wire_result_number::text,NEW.user_id,NEW.id);
                END IF;
            ELSIF (NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_command_id,NEW.wire_result_id,NEW.wire_result_number)
                IS DISTINCT FROM (OLD.wire_local_aic,OLD.wire_peer_aic,OLD.wire_command_id,OLD.wire_result_id,OLD.wire_result_number)
                OR (NEW.record_kind='agent_wire_delegated_results' AND
                    (NEW.wire_group_id,NEW.wire_session_id,NEW.wire_task_id) IS DISTINCT FROM
                    (OLD.wire_group_id,OLD.wire_session_id,OLD.wire_task_id)) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='peer protocol business key is immutable';
            END IF;
            IF NEW.record_kind='agent_wire_delegated_results' AND
                (TG_OP='INSERT' OR NEW.wire_is_latest IS DISTINCT FROM OLD.wire_is_latest) THEN
                latest_key := jsonb_build_array(NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,
                                              NEW.wire_session_id,NEW.wire_task_id)::text;
                IF NEW.wire_is_latest THEN
                    INSERT INTO avatar_user_record_keys VALUES ('wire-delegated-latest',latest_key,NEW.user_id,NEW.id);
                ELSE
                    DELETE FROM avatar_user_record_keys
                        WHERE (record_kind,business_key,user_id,storage_id)=('wire-delegated-latest',latest_key,NEW.user_id,NEW.id);
                END IF;
            END IF;
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_wire_keys() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_register_wire_keys AFTER INSERT OR UPDATE ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ({kinds})) EXECUTE FUNCTION avatar_register_wire_keys()""")


def _install_view(connection, schema, table, columns, defaults):
    aliases = {column: wire.COLUMN_NAMES[column] for column in columns}
    projection = ','.join(f'{column} AS {name}' for column, name in aliases.items())
    connection.execute(f"""CREATE VIEW {table} WITH (security_invoker=true) AS
        SELECT {projection} FROM {PARENT} WHERE record_kind='{table}'""")
    for column, value in defaults.items():
        connection.execute(f'ALTER VIEW {table} ALTER COLUMN {column} SET DEFAULT {value}')
    inputs = ','.join(f'NEW.{name}' for name in aliases.values())
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_{table}() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            INSERT INTO {PARENT}(id,user_id,record_kind,{','.join(columns)})
                VALUES(nextval('avatar_user_record_id_seq'),avatar_wire_insert_owner(NEW.local_aic),'{table}',{inputs});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_insert_{table}() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_insert_{table} INSTEAD OF INSERT ON {table}
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_{table}()""")


def _install_protocol_functions(connection, schema):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_wire_reverse_fingerprint(local_id text,peer_id text,command text)
        RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT r.wire_fingerprint FROM avatar_user_data r
            WHERE r.record_kind='agent_wire_receipts'
                AND (r.wire_local_aic,r.wire_peer_aic,r.wire_command_id)=($2,$1,$3)
                AND EXISTS (SELECT FROM avatar_user_data t WHERE t.record_kind='agent_wire_command_times'
                    AND (t.wire_local_aic,t.wire_peer_aic,t.wire_command_id)=($1,$2,$3) AND t.wire_fingerprint IS NULL
                    AND (t.user_id=nullif(current_setting('avatar.user_id',true),'') OR avatar_wire_service_access()))
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_wire_reverse_fingerprint(text,text,text) FROM PUBLIC')
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_queue_wire_outcome() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {}, pg_temp AS $body$
        BEGIN
            UPDATE avatar_user_data SET wire_outcome=NEW.wire_state
                WHERE record_kind='agent_wire_audits' AND user_id=NEW.user_id
                    AND (wire_local_aic,wire_peer_aic,wire_command_id)=(NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_command_id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('''CREATE TRIGGER queue_wire_outcome AFTER UPDATE OF wire_state ON avatar_user_data
        FOR EACH ROW WHEN (NEW.record_kind='agent_wire_results' AND OLD.wire_state='working' AND NEW.wire_state<>'working')
        EXECUTE FUNCTION avatar_queue_wire_outcome()''')


def migrate_wire_records(connection):
    if not first_migration(connection, wire.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},{','.join(wire.RECORDS)} IN ACCESS EXCLUSIVE MODE")
    columns = ','.join(f'ADD COLUMN {column} {kind}' for column, kind in wire.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns}, DROP CONSTRAINT avatar_user_record_shape,
        ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    _install_owner_lookup(connection, schema)
    kinds = ','.join(f"'{table}'" for table in wire.RECORDS)
    _install_keys(connection, schema, kinds)
    connection.execute("""CREATE INDEX wire_identity_history_old ON avatar_user_data(old_aic)
        WHERE record_kind='avatar_identity_changes'""")
    connection.execute("""CREATE INDEX wire_identity_history_new ON avatar_user_data(new_aic)
        WHERE record_kind='avatar_identity_changes'""")
    connection.execute("""CREATE INDEX wire_commands_by_key ON avatar_user_data(wire_local_aic,wire_peer_aic,wire_command_id)
        WHERE wire_command_id IS NOT NULL""")
    connection.execute("""CREATE INDEX wire_sequences_by_task ON avatar_user_data
        (wire_task_id,wire_session_id,wire_local_aic,wire_peer_aic,wire_result_number DESC)
        WHERE record_kind='agent_wire_results'""")
    connection.execute("""CREATE INDEX wire_command_expiry ON avatar_user_data(wire_sent_at)
        WHERE record_kind='agent_wire_command_times'""")
    connection.execute("""CREATE INDEX wire_delegated_by_scope ON avatar_user_data
        (wire_local_aic,wire_peer_aic,wire_group_id,wire_session_id,wire_task_id)
        WHERE record_kind='agent_wire_delegated_results'""")
    sequence = connection.execute("SELECT pg_get_serial_sequence('agent_wire_results','result_number')").fetchone()[0]
    if not sequence:
        raise RuntimeError('Missing peer protocol result sequence')
    connection.execute('CREATE SEQUENCE avatar_wire_result_number_seq AS bigint')
    connection.execute("""SELECT setval('avatar_wire_result_number_seq',
        greatest(coalesce((SELECT max(result_number) FROM agent_wire_results),0),
                 coalesce(pg_sequence_last_value(%s::regclass),0),1),
        coalesce((SELECT max(result_number)>=1 FROM agent_wire_results),false)
            OR pg_sequence_last_value(%s::regclass) IS NOT NULL)""", (sequence, sequence))
    for table, (identifier, fields, defaults, _) in wire.RECORDS.items():
        if connection.execute(f'SELECT 1 FROM {table} WHERE avatar_wire_owner(local_aic) IS NULL LIMIT 1').fetchone():
            raise RuntimeError(f'{table}: peer protocol AIC has no unique local owner')
        columns = tuple(fields.split())
        _copy_records(connection, table, 'user_id', columns, identifier,
                      source=sql.SQL(f'SELECT avatar_wire_owner(old.local_aic),{{}} FROM {table} old'))
        connection.execute(f'DROP TABLE {table}')
        _install_view(connection, schema, table, columns, defaults)
    _install_protocol_functions(connection, schema)
