"""Consolidate personal AIP records with a protected cascading task key."""

from psycopg import sql

from avatar.core.migrations import aip_record_types as aip
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _copy_records, _shape_constraint
from avatar.core.schema.performance import first_migration


def aip_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (aip.MIGRATION,)).fetchone()
            is not None)


def _install_child_keys(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_aip_child_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            INSERT INTO {KEY_TABLE} VALUES(NEW.record_kind,
                CASE WHEN NEW.record_kind='{aip.COMMANDS}' THEN jsonb_build_array(
                    NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,NEW.wire_session_id,NEW.wire_command_id)::text
                ELSE jsonb_build_array(NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,NEW.wire_command_id)::text END,
                NEW.user_id,NEW.id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute("REVOKE EXECUTE ON FUNCTION avatar_register_aip_child_key() FROM PUBLIC")
    connection.execute(f"""CREATE TRIGGER avatar_register_aip_child_key AFTER INSERT ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ('{aip.COMMANDS}','{aip.RECEIPTS}'))
        EXECUTE FUNCTION avatar_register_aip_child_key()""")


def _install_triggers(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_validate_aip_record() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF (NEW.aip_number,NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,NEW.wire_session_id,NEW.wire_task_id)
                   IS DISTINCT FROM (OLD.aip_number,OLD.wire_local_aic,OLD.wire_peer_aic,OLD.wire_group_id,OLD.wire_session_id,OLD.wire_task_id)
                   OR (NEW.record_kind<>'{aip.TASKS}' AND NEW.wire_command_id IS DISTINCT FROM OLD.wire_command_id) THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='AIP record scope is immutable';
                END IF;
                IF NEW.record_kind='{aip.TASKS}' AND (NEW.wire_command_id,NEW.aip_direct_peer)
                   IS DISTINCT FROM (OLD.wire_command_id,OLD.aip_direct_peer) THEN
                    UPDATE {aip.REGISTRY} SET command_id=NEW.wire_command_id,direct_peer=NEW.aip_direct_peer
                        WHERE task_number=OLD.aip_number;
                END IF;
            ELSIF NEW.record_kind='{aip.TASKS}' THEN
                IF avatar_wire_owner(NEW.wire_local_aic) IS DISTINCT FROM NEW.user_id THEN
                    RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='AIP task owner mismatch';
                END IF;
                INSERT INTO {aip.REGISTRY}(task_number,user_id,local_aic,peer_aic,group_id,session_id,task_id,command_id,direct_peer)
                    VALUES(NEW.aip_number,NEW.user_id,NEW.wire_local_aic,NEW.wire_peer_aic,NEW.wire_group_id,
                           NEW.wire_session_id,NEW.wire_task_id,NEW.wire_command_id,NEW.aip_direct_peer);
            ELSIF NOT EXISTS (SELECT FROM {aip.REGISTRY} k
                WHERE (k.task_number,k.user_id,k.local_aic,k.group_id)=
                    (NEW.aip_number,NEW.user_id,NEW.wire_local_aic,NEW.wire_group_id)
                    AND (NEW.record_kind='{aip.RECEIPTS}' OR (k.peer_aic,k.session_id,k.task_id)=
                        (NEW.wire_peer_aic,NEW.wire_session_id,NEW.wire_task_id))) THEN
                RAISE EXCEPTION USING ERRCODE='23503', MESSAGE='AIP record task scope mismatch';
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_delete_aip_task_key() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            DELETE FROM {aip.REGISTRY} WHERE (task_number,user_id)=(OLD.aip_number,OLD.user_id);
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute("""REVOKE EXECUTE ON FUNCTION avatar_validate_aip_record(), avatar_delete_aip_task_key() FROM PUBLIC""")
    kinds = ','.join(repr(kind) for kind in aip.RECORDS)
    connection.execute(f"""CREATE TRIGGER avatar_validate_aip_record BEFORE INSERT OR UPDATE ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ({kinds})) EXECUTE FUNCTION avatar_validate_aip_record()""")
    connection.execute(f"""CREATE TRIGGER avatar_delete_aip_task_key AFTER DELETE ON {PARENT}
        FOR EACH ROW WHEN (OLD.record_kind='{aip.TASKS}') EXECUTE FUNCTION avatar_delete_aip_task_key()""")


def _install_view(connection, schema, table, fields, defaults):
    projected = tuple(field for field in fields if table != aip.COMMANDS or field != 'aip_number')
    projection = ','.join(f'{field} AS {aip.COLUMN_NAMES[field]}' for field in projected)
    connection.execute(f"""CREATE VIEW {table} WITH (security_invoker=true) AS
        SELECT {projection} FROM {PARENT} WHERE record_kind='{table}'""")
    for column, default in defaults.items():
        connection.execute(sql.SQL('ALTER VIEW {} ALTER COLUMN {} SET DEFAULT {}').format(
            sql.Identifier(table), sql.Identifier(column), sql.SQL(default)))
    number = 'NEW.task_number'
    if table == aip.COMMANDS:
        number = f"""(SELECT aip_number FROM {PARENT} WHERE record_kind='{aip.TASKS}' AND user_id=owner_id
            AND (wire_local_aic,wire_peer_aic,wire_group_id,wire_session_id,wire_task_id)=
                (NEW.local_aic,NEW.peer_aic,NEW.group_id,NEW.session_id,NEW.task_id))"""
    inputs = ','.join(number if field == 'aip_number' else 'NEW.' + aip.COLUMN_NAMES[field] for field in fields)
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_insert_{table}() RETURNS trigger LANGUAGE plpgsql
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE owner_id text := avatar_wire_insert_owner(NEW.local_aic);
        BEGIN
            INSERT INTO {PARENT}(id,user_id,record_kind,{','.join(fields)})
                VALUES(nextval('avatar_user_record_id_seq'),owner_id,'{table}',{inputs});
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_insert_{table}() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_insert_{table} INSTEAD OF INSERT ON {table}
        FOR EACH ROW EXECUTE FUNCTION avatar_insert_{table}()""")


def _install_download_projection(connection, schema):
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_aip_delivery(number bigint, token text, require_active boolean) RETURNS text
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT delivery::text
            FROM avatar_user_data t
            CROSS JOIN LATERAL (SELECT t.wire_document::jsonb AS doc) payload
            CROSS JOIN LATERAL jsonb_array_elements(coalesce(doc->'_file_deliveries',jsonb_build_array())) AS d(delivery)
            WHERE t.record_kind='avatar_aip_tasks' AND t.aip_number=number
                AND delivery->>'token'=token AND delivery->>'owner'=t.user_id
                AND (strpos(t.wire_peer_aic,'#guest:')=0
                    OR t.aip_deadline>extract(epoch FROM statement_timestamp())
                    OR coalesce(doc->>'sentAt','')=''
                    OR avatar_utc_time(doc->>'sentAt')>=statement_timestamp()-interval '24 hours')
                AND (CASE WHEN doc ? '_wit' OR doc->'status'->>'state'='awaiting-completion' THEN t.aip_deadline
                          WHEN doc->'status'->>'state' IN ('working','awaiting-input')
                              THEN (doc->'_agent_resume'->>'work_until')::double precision END)
                    > extract(epoch FROM statement_timestamp())
                AND ((NOT require_active AND avatar_wire_service_access()) OR EXISTS (
                    SELECT FROM avatar_records a JOIN users u ON u.id=a.user_id
                    WHERE a.user_id=t.user_id AND a.aic=t.wire_local_aic AND a.identity_status='active'
                      AND u.account_status='active'))
            LIMIT 1
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_aip_delivery(bigint,text,boolean) FROM PUBLIC')


def _install_indexes(connection):
    indexes = (
        ('personal_aip_number', 'aip_number', aip.TASKS, '', True),
        ('personal_aip_scope', 'wire_local_aic,wire_peer_aic,wire_group_id,wire_session_id,wire_task_id', aip.TASKS, '', True),
        ('personal_aip_direct', 'wire_local_aic,aip_direct_peer,wire_group_id,wire_session_id,wire_task_id', aip.TASKS,
         'AND aip_direct_peer IS NOT NULL', True),
        ('personal_aip_command', 'wire_local_aic,wire_peer_aic,wire_group_id,wire_session_id,wire_command_id',
         aip.COMMANDS, '', True),
        ('personal_aip_receipt', 'wire_local_aic,wire_peer_aic,wire_group_id,wire_command_id', aip.RECEIPTS, '', True),
        ('personal_aip_receipt_task', 'aip_number', aip.RECEIPTS, '', False),
        ('personal_aip_receipt_audit', 'wire_local_aic,aip_number', aip.RECEIPTS, 'AND wire_outcome IS NOT NULL', False),
        ('aip_active_deadline', 'aip_deadline', aip.TASKS, "AND wire_document::jsonb->'status'->>'state'='working'", False),
        ('personal_aip_direct_deadline', 'aip_deadline', aip.TASKS,
         "AND aip_direct_peer IS NOT NULL AND wire_document::jsonb->'status'->>'state' IN ('working','awaiting-completion')", False),
        ('personal_aip_terminal_expiry', "(wire_document::jsonb->>'sentAt')", aip.TASKS,
         "AND aip_direct_peer IS NOT NULL AND wire_document::jsonb->'status'->>'state' IN ('completed','canceled','failed','rejected')", False),
        ('aip_guest_sent', "(wire_document::jsonb->>'sentAt')", aip.TASKS,
         "AND strpos(wire_peer_aic,'#guest:')>0", False),
    )
    for name, fields, kind, condition, unique in indexes:
        columns = f'{fields},user_id' if unique else fields
        connection.execute(f"""CREATE {'UNIQUE' if unique else ''} INDEX {name} ON {PARENT}({columns})
            WHERE record_kind='{kind}' {condition}""")
    connection.execute(f"""CREATE INDEX personal_aip_task_fk ON {PARENT}(aip_number,user_id) WHERE aip_number IS NOT NULL""")


def migrate_aip_records(connection):
    if not first_migration(connection, aip.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},agent_loop_runs,{','.join(aip.RECORDS)} IN ACCESS EXCLUSIVE MODE")
    connection.execute(f"ALTER TABLE {aip.TASKS} ADD COLUMN user_id text")
    connection.execute(f"UPDATE {aip.TASKS} SET user_id=avatar_wire_owner(local_aic)")
    if connection.execute(f'SELECT 1 FROM {aip.TASKS} WHERE user_id IS NULL LIMIT 1').fetchone():
        raise RuntimeError('Personal AIP tasks require a unique current or historic local owner')
    if connection.execute(f"""SELECT 1 FROM {aip.RECEIPTS} r JOIN {aip.TASKS} t USING(task_number)
        WHERE (r.local_aic,r.group_id) IS DISTINCT FROM (t.local_aic,t.group_id) LIMIT 1""").fetchone():
        raise RuntimeError('Personal AIP receipt does not match its task scope')
    connection.execute(f"""ALTER TABLE {aip.TASKS} ALTER COLUMN user_id SET NOT NULL,
        ADD FOREIGN KEY (user_id) REFERENCES {IDENTITY_INDEX}(id), ADD UNIQUE(task_number,user_id)""")
    connection.execute(f"""ALTER TABLE agent_loop_runs DROP CONSTRAINT agent_loop_runs_protocol_id_fkey,
        ADD CONSTRAINT agent_loop_runs_protocol_scope FOREIGN KEY(protocol_id,owner)
        REFERENCES {aip.TASKS}(task_number,user_id) ON DELETE CASCADE""")
    columns = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in aip.FIELDS.items())
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True,
                              auth_records=True, aip_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD FOREIGN KEY(aip_number,user_id) REFERENCES {aip.TASKS}(task_number,user_id) ON DELETE CASCADE,
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    _install_child_keys(connection, schema)
    for table, (identifier, layout, _, _) in aip.RECORDS.items():
        fields = tuple(layout.split())
        if table == aip.TASKS:
            source = sql.SQL(f'SELECT old.user_id,{{}} FROM {table} old')
        elif table == aip.COMMANDS:
            source = sql.SQL(f"""SELECT old.user_id,{{}} FROM (
                SELECT c.*,t.user_id,t.task_number FROM {table} c JOIN {aip.TASKS} t
                USING(local_aic,peer_aic,group_id,session_id,task_id)) old""")
        else:
            source = sql.SQL(f'SELECT t.user_id,{{}} FROM {table} old JOIN {aip.TASKS} t USING(task_number)')
        _copy_records(connection, table, 'user_id', fields, identifier, source=source)
    connection.execute(f'DROP TABLE {aip.COMMANDS},{aip.RECEIPTS}')
    connection.execute(f'ALTER TABLE {aip.TASKS} RENAME TO {aip.REGISTRY}')
    connection.execute(f'ALTER TABLE {aip.REGISTRY} DROP COLUMN document, DROP COLUMN deadline, DROP COLUMN direct_skill')
    connection.execute(f'REVOKE ALL ON {aip.REGISTRY} FROM PUBLIC')
    sequence = connection.execute("SELECT pg_get_serial_sequence(%s,'task_number')", (aip.REGISTRY,)).fetchone()[0]
    if not sequence:
        raise RuntimeError('Personal AIP task sequence is missing')
    _install_indexes(connection)
    _install_triggers(connection, schema)
    for table, (_, layout, defaults, _) in aip.RECORDS.items():
        if table == aip.TASKS:
            defaults = {'task_number': sql.SQL('nextval({})').format(sql.Literal(sequence)).as_string(connection)}
        _install_view(connection, schema, table, layout.split(), defaults)
    _install_download_projection(connection, schema)
