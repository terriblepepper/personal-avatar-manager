"""Partition accounts and authentication records while preserving identity and foreign keys."""

from psycopg import sql

from avatar.core.chat_messages import install_chat_table_functions
from avatar.core.migrations import auth_record_types as auth
from avatar.core.migrations.identity_record_types import SYSTEM_PARTITION
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _shape_constraint
from avatar.core.schema.performance import first_migration


def auth_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (auth.MIGRATION,)).fetchone()
            is not None)


def _install_keys(connection, schema, kinds):
    connection.execute(f"""CREATE TABLE {auth.KEY_SEED} (
        singleton boolean PRIMARY KEY CHECK(singleton), secret uuid NOT NULL DEFAULT gen_random_uuid())""")
    connection.execute(f'INSERT INTO {auth.KEY_SEED}(singleton) VALUES (true)')
    connection.execute(f'REVOKE ALL ON {auth.KEY_SEED} FROM PUBLIC')
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_auth_digest(namespace text, value text) RETURNS text
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
            SELECT encode(sha256(uuid_send(secret) || sha256(convert_to(jsonb_build_array(namespace,value)::text,'UTF8'))),'hex')
            FROM {auth.KEY_SEED}
        $body$
    """).format(schema))
    values = sql.SQL(',').join(
        sql.SQL("({},{},({})::text)").format(sql.Literal(kind), sql.Literal(key), sql.SQL(expression))
        for kind, keys in auth.KEYS.items() for key, expression in keys.items()
    )
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_auth_keys() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            IF TG_OP='UPDATE' THEN
                DELETE FROM {KEY_TABLE} WHERE (user_id,storage_id)=(OLD.user_id,OLD.id)
                    AND record_kind LIKE 'auth:%';
            END IF;
            INSERT INTO {KEY_TABLE}(record_kind,business_key,user_id,storage_id)
            SELECT 'auth:'||key_name,avatar_auth_digest(key_name,key_value),NEW.user_id,NEW.id
            FROM (VALUES {{}}) AS keys(kind,key_name,key_value)
            WHERE kind=NEW.record_kind AND key_value IS NOT NULL ORDER BY key_name;
            RETURN NULL;
        END $body$
    """).format(schema, values))
    connection.execute(f"""CREATE TRIGGER avatar_register_auth_keys AFTER INSERT OR UPDATE ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ({kinds})) EXECUTE FUNCTION avatar_register_auth_keys()""")
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_find_login_account(login_name text, contact text) RETURNS text
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
            SELECT k.user_id FROM (VALUES ('login-name',login_name,0),('login-email',contact,1),
                ('login-phone',contact,1)) AS candidates(kind,value,priority)
            JOIN {KEY_TABLE} k ON k.record_kind='auth:'||kind AND k.business_key=avatar_auth_digest(kind,value)
            ORDER BY priority,k.user_id LIMIT 1
        $body$
    """).format(schema))
    install_admin_check(connection, schema)
    connection.execute("""REVOKE EXECUTE ON FUNCTION avatar_auth_digest(text,text), avatar_register_auth_keys(),
        avatar_find_login_account(text,text), avatar_account_is_admin() FROM PUBLIC""")


def install_admin_check(connection, schema):
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_account_is_admin() RETURNS boolean
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            account text := nullif(current_setting('avatar.user_id',true),'');
            owner_table regclass := avatar_storage_partition(account);
            administrator boolean;
        BEGIN
            IF owner_table IS NULL THEN RETURN false; END IF;
            EXECUTE format($read$
                SELECT EXISTS(SELECT FROM %s WHERE record_kind='users' AND id=-17
                      AND user_id=$1 AND auth_role IN ('admin','super_admin'))
            $read$, owner_table) INTO administrator USING account;
            RETURN administrator;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_account_is_admin() FROM PUBLIC')


def install_session_lookup(connection):
    if first_migration(connection, 'account-session-lookup-v1') and connection.execute("""
        SELECT EXISTS(SELECT FROM avatar_user_data s WHERE s.record_kind='sessions'
          AND NOT EXISTS(SELECT FROM avatar_user_record_keys k WHERE k.record_kind='auth:session-token'
              AND k.business_key=avatar_auth_digest('session-token',s.auth_token)
              AND (k.user_id,k.storage_id)=(s.user_id,s.id)))
    """).fetchone()[0]:
        raise RuntimeError('Existing sessions do not match the restricted token directory')
    install_session_reader(connection)


def install_session_reader(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    install_admin_check(connection, schema)
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_read_session(token_hash text, current_time_epoch double precision, issuer text, include_profile integer)
        RETURNS TABLE(id text,username text,role text,is_root bigint,person_type text,student_id text,teacher_id text,
                      account_status text,account_reason text,email text,phone text,onboarding_stage text,
                      csrf text,access_scope text,auth_method text,subject text,identity_name text,verified_at text,draft text)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE owner text;
                session_id bigint;
                source_table text;
        BEGIN
            SELECT k.user_id,k.storage_id INTO owner,session_id
            FROM avatar_user_record_keys k
            WHERE k.record_kind='auth:session-token'
              AND k.business_key=avatar_auth_digest('session-token',token_hash);
            IF NOT FOUND THEN RETURN; END IF;
            SELECT registered.table_name INTO source_table
            FROM chat_message_tables registered WHERE registered.user_id=owner;
            IF NOT FOUND THEN RETURN; END IF;
            -- Session lookup resolves one owner before opening its physical partition.
            RETURN QUERY EXECUTE format($read$
                SELECT u.user_id,u.auth_username,u.auth_role,u.auth_is_root,u.auth_person_type,
                       u.auth_student_id,u.auth_teacher_id,u.auth_account_status,u.auth_account_reason,u.auth_email,
                       u.auth_phone,u.auth_onboarding_stage,s.auth_csrf,s.auth_access_scope,s.auth_auth_method,
                       i.auth_subject,i.auth_username,i.auth_verified_at,
                       CASE WHEN $4<>0 THEN (
                           SELECT p.profile_draft FROM %1$I.%2$I p
                           WHERE p.user_id=$5 AND p.id=-14 AND p.record_kind='profile_records'
                       ) END
                FROM %1$I.%2$I s JOIN %1$I.%2$I u
                  ON u.user_id=$5 AND u.id=-17 AND u.record_kind='users'
                LEFT JOIN LATERAL (
                    SELECT o.auth_subject,o.auth_username,o.auth_verified_at FROM %1$I.%2$I o
                    WHERE o.user_id=$5 AND u.auth_is_root=0
                      AND (o.record_kind='oidc_identities' OR (o.record_kind='oidc_identity_links' AND o.auth_issuer=$3))
                    ORDER BY (o.record_kind='oidc_identity_links') DESC LIMIT 1
                ) i ON true
                WHERE s.user_id=$5 AND s.id=$6 AND s.record_kind='sessions'
                  AND s.auth_token=$1 AND s.auth_expires>$2
            $read$, current_schema(), source_table)
            USING token_hash,current_time_epoch,issuer,include_profile,owner,session_id;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_read_session(text,double precision,text,integer) FROM PUBLIC')

    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_usernames(accounts text[]) RETURNS TABLE(id text,username text)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            account text;
            owner_table regclass;
        BEGIN
            IF nullif(current_setting('avatar.user_id',true),'') IS NULL
                AND NOT avatar_wire_service_access() THEN RETURN; END IF;
            FOR account IN SELECT DISTINCT unnest(accounts)
            LOOP
                IF account IS NULL OR account='' THEN CONTINUE; END IF;
                owner_table := avatar_storage_partition(account);
                IF owner_table IS NOT NULL THEN
                    RETURN QUERY EXECUTE format($read$
                        SELECT user_id,auth_username FROM %s WHERE user_id=$1 AND id=-17 AND record_kind='users'
                    $read$, owner_table) USING account;
                END IF;
            END LOOP;
        END
        $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_usernames(text[]) FROM PUBLIC')


def _copy_records(connection, table, fields, source, identifier):
    dst = f"SELECT user_id,{','.join(fields)} FROM {PARENT} WHERE record_kind='{table}'"
    storage_id = "nextval('avatar_user_record_id_seq')" if identifier is None else str(identifier)
    connection.execute(f"""INSERT INTO {PARENT}(id,record_kind,user_id,{','.join(fields)})
        SELECT {storage_id},'{table}',source.* FROM ({source}) source""")
    if connection.execute(f"""SELECT (SELECT count(*) FROM {table})<>(SELECT count(*) FROM ({dst}) copied)
        OR EXISTS (({source} EXCEPT ALL {dst}) UNION ALL ({dst} EXCEPT ALL {source}))""").fetchone()[0]:
        raise RuntimeError(f'Authentication record copy did not match {table}')


def _install_view(connection, schema, table):
    output = auth.COLUMNS[table].split()
    storage = {column: auth.field(table, column) for column in output}
    projection = []
    for column in output:
        value = storage[column] or ("nullif(user_id,'')" if table == 'sessions' else 'user_id')
        projection.append(f'{value} AS {column}')
    invoker = 'security_barrier=true' if table == 'users' else 'security_invoker=true'
    connection.execute(f"""CREATE VIEW {table} WITH ({invoker}) AS
        SELECT {','.join(projection)} FROM {PARENT} WHERE record_kind='{table}'""")
    for column, expression in auth.DEFAULTS.get(table, {}).items():
        connection.execute(f'ALTER VIEW {table} ALTER COLUMN {column} SET DEFAULT {expression}')
    fields = {field: column for column, field in storage.items() if field}
    names = auth.RECORDS[table][1].split()
    inputs = ','.join(f'NEW.{fields[field]}' if field != 'auth_bound_user' else 'bound_user' for field in names)
    updates = ','.join(f'{field}=CASE WHEN NEW.{column} IS DISTINCT FROM OLD.{column} THEN NEW.{column} ELSE u.{field} END'
                       for field, column in fields.items())
    first_key = {
        'users': 'u.user_id=OLD.id AND u.id=-17',
        'oidc_identities': '(u.auth_issuer,u.auth_subject)=(OLD.issuer,OLD.subject)',
        'oidc_identity_links': '(u.auth_issuer,u.auth_subject)=(OLD.issuer,OLD.subject)',
        'platform_bindings': '(u.auth_platform,u.auth_account_id)=(OLD.platform,OLD.account_id)',
        'platform_entry_tokens': 'u.auth_token_hash=OLD.token_hash',
        'sessions': 'u.auth_token=OLD.token',
        'provision_jobs': 'u.auth_job_id=OLD.id',
    }[table]
    owner = {
        'users': 'NEW.id',
        'sessions': "coalesce(NEW.user_id,'')",
        'platform_entry_tokens': "coalesce(bound_user,NEW.issued_for_user_id,'')",
        'provision_jobs': "coalesce((SELECT user_id FROM profile_submissions WHERE id=NEW.submission_id),'')",
    }.get(table, 'NEW.user_id')
    if table == 'platform_entry_tokens':
        updates += ',auth_bound_user=bound_user'
        before_owner = """IF TG_OP='UPDATE' THEN
                bound_user := (SELECT auth_bound_user FROM avatar_user_data
                    WHERE record_kind='platform_entry_tokens' AND user_id=old_owner AND id=old_storage_id);
            END IF;"""
    else:
        before_owner = ''
    declarations = 'bound_user text;' if table == 'platform_entry_tokens' else ''
    # The account view grants only three runtime UPDATE columns. Row authority is checked again here.
    account_guard = f"""
        IF EXISTS (SELECT FROM avatar_rls_configuration WHERE runtime_role=session_user)
           AND (TG_OP<>'UPDATE' OR actor IS DISTINCT FROM OLD.id) THEN
            RAISE EXCEPTION USING ERRCODE='42501', MESSAGE='account profile owner mismatch';
        END IF;""" if table == 'users' else ''
    account_prepare = f"""
        IF TG_OP='INSERT' THEN
            INSERT INTO {auth.IDENTITY_INDEX}(id) VALUES (NEW.id);
            PERFORM avatar_ensure_user_chat_table(NEW.id);
        ELSIF NEW.id IS DISTINCT FROM OLD.id THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='account ID is immutable';
        END IF;""" if table == 'users' else ''
    account_delete = "RAISE EXCEPTION 'Use avatar_delete_empty_account to remove an account';" if table == 'users' else ''
    identifier = '-17' if table == 'users' else "nextval('avatar_user_record_id_seq')"
    security = 'SECURITY DEFINER' if table == 'users' else ''
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_write_auth_{table}() RETURNS trigger LANGUAGE plpgsql {security}
        SET search_path TO {{}}, pg_temp AS $body$
        DECLARE old_owner text; old_storage_id bigint; new_owner text;
            actor text := nullif(current_setting('avatar.user_id',true),''); {declarations}
        BEGIN
            IF to_regclass('avatar_rls_configuration') IS NOT NULL THEN
                {account_guard or 'NULL;'}
            END IF;
            IF TG_OP<>'INSERT' THEN
                SELECT u.user_id,u.id INTO old_owner,old_storage_id FROM {PARENT} u
                    WHERE u.record_kind='{table}' AND {first_key};
                IF NOT FOUND THEN RETURN NULL; END IF;
                IF TG_OP='DELETE' THEN
                    {account_delete}
                    DELETE FROM {PARENT} WHERE (user_id,id)=(old_owner,old_storage_id);
                    RETURN OLD;
                END IF;
            END IF;
            {account_prepare}
            {before_owner}
            new_owner := {owner};
            IF TG_OP='UPDATE' AND new_owner=old_owner THEN
                UPDATE {PARENT} u SET {updates} WHERE (u.user_id,u.id)=(old_owner,old_storage_id);
            ELSE
                IF TG_OP='UPDATE' THEN
                    DELETE FROM {PARENT} WHERE (user_id,id)=(old_owner,old_storage_id);
                END IF;
                INSERT INTO {PARENT}(id,user_id,record_kind,{','.join(names)})
                    VALUES({identifier},new_owner,'{table}',{inputs});
            END IF;
            RETURN NEW;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_write_auth_{table}() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_write_auth_{table} INSTEAD OF INSERT OR UPDATE OR DELETE
        ON {table} FOR EACH ROW EXECUTE FUNCTION avatar_write_auth_{table}()""")


def _install_lifecycle_functions(connection, schema):
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_delete_empty_account(owner_id text) RETURNS void LANGUAGE plpgsql
        SECURITY DEFINER SET search_path TO {{}}, pg_temp AS $body$
        BEGIN
            PERFORM 1 FROM {auth.IDENTITY_INDEX} WHERE id=owner_id FOR UPDATE;
            IF NOT FOUND THEN RETURN; END IF;
            DELETE FROM {PARENT} WHERE user_id=owner_id AND record_kind='users' AND id=-17
                AND auth_is_root=0 AND auth_role='user' AND starts_with(auth_username,'kc_');
            IF NOT FOUND THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='only an empty OIDC placeholder may be removed';
            END IF;
            PERFORM avatar_drop_user_chat_table(owner_id);
            DELETE FROM {auth.IDENTITY_INDEX} WHERE id=owner_id;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_delete_empty_account(text) FROM PUBLIC')
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_consume_bound_entry(token_digest text, target_owner text, consumed_at text) RETURNS void
        LANGUAGE plpgsql SET search_path TO {{}}, pg_temp AS $body$
        DECLARE prior record;
        BEGIN
            DELETE FROM {PARENT} token WHERE token.user_id='' AND token.record_kind='platform_entry_tokens'
                AND token.auth_token_hash=token_digest AND token.auth_used_at IS NULL
                AND token.auth_expires>extract(epoch FROM clock_timestamp())
                AND EXISTS (SELECT FROM platform_bindings binding WHERE binding.user_id=target_owner
                    AND (binding.platform,binding.account_id)=(token.auth_platform,token.auth_account_id))
                RETURNING token.auth_token_hash,token.auth_platform,token.auth_account_id,token.auth_expires INTO prior;
            IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='platform entry no longer claimable'; END IF;
            INSERT INTO {PARENT}(id,user_id,record_kind,auth_token_hash,auth_platform,auth_account_id,auth_expires,auth_used_at,auth_bound_user)
                VALUES(nextval('avatar_user_record_id_seq'),target_owner,'platform_entry_tokens',
                       prior.auth_token_hash,prior.auth_platform,prior.auth_account_id,prior.auth_expires,consumed_at,target_owner);
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_consume_bound_entry(text,text,text) FROM PUBLIC')


def migrate_auth_records(connection):
    if not first_migration(connection, auth.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(f"LOCK TABLE {PARENT},profile_submissions,{','.join(auth.COLUMNS)} IN ACCESS EXCLUSIVE MODE")
    for owner, in connection.execute("""SELECT id FROM users WHERE NOT EXISTS
        (SELECT FROM chat_message_tables t WHERE t.user_id=users.id) ORDER BY id""").fetchall():
        connection.execute('SELECT avatar_ensure_user_chat_table(%s)', (owner,))
    columns = ','.join(f'ADD COLUMN {column} {kind}' for column, kind in auth.FIELDS.items())
    kinds = ','.join(f"'{table}'" for table in auth.RECORDS)
    owned_kinds = ','.join(repr(kind) for kind in sorted(auth.PRIVATE_KINDS))
    shape = _shape_constraint(account_records=True, identity_records=True, wire_records=True, auth_records=True)
    connection.execute(f"""ALTER TABLE {PARENT} {columns},
        ADD COLUMN auth_owner_id text GENERATED ALWAYS AS
            (CASE WHEN record_kind IN ({owned_kinds}) THEN nullif(user_id,'') END) STORED REFERENCES users(id),
        ADD FOREIGN KEY(auth_issued_for_user_id) REFERENCES users(id),
        ADD FOREIGN KEY(auth_submission_id) REFERENCES profile_submissions(id),
        DROP CONSTRAINT avatar_user_record_shape, ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})""")
    system_check, = connection.execute(f"""SELECT conname FROM pg_constraint WHERE conrelid='{SYSTEM_PARTITION}'::regclass
        AND contype='c' AND conislocal AND conname<>'avatar_user_record_shape'""").fetchone()
    connection.execute(sql.SQL(f"""ALTER TABLE {SYSTEM_PARTITION} DROP CONSTRAINT {{}},
        ADD CONSTRAINT avatar_system_record_kinds CHECK (record_kind IN
            ('audit_events','account_reviews','sessions','platform_entry_tokens','provision_jobs'))""").format(sql.Identifier(system_check)))
    _install_keys(connection, schema, kinds)
    sources = {
        'users': 'old.id',
        'platform_entry_tokens': "coalesce(old.issued_for_user_id,'')",
        'sessions': "coalesce(old.user_id,'')",
        'provision_jobs': "coalesce(s.user_id,'')",
    }
    for table, (identifier, fields, _, _) in auth.RECORDS.items():
        outputs = [f'old.{column}' for column in auth.COLUMNS[table].split() if auth.field(table, column)]
        if table == 'platform_entry_tokens':
            outputs.append('NULL::text')
        owner = sources.get(table, 'old.user_id')
        join = ' LEFT JOIN profile_submissions s ON s.id=old.submission_id' if table == 'provision_jobs' else ''
        _copy_records(connection, table, fields.split(), f"SELECT {owner},{','.join(outputs)} FROM {table} old{join}", identifier)
    indexes = (
        ("auth_token", 'auth_token', 'sessions'),
        ("auth_sessions_expiry", 'auth_expires', 'sessions'),
        ("auth_entry_expiry", 'auth_expires', 'platform_entry_tokens'),
        ("auth_entry_key", 'auth_token_hash', 'platform_entry_tokens'),
        ("auth_oidc_subject", 'auth_issuer,auth_subject', 'oidc_identities'),
        ("auth_oidc_link_subject", 'auth_issuer,auth_subject', 'oidc_identity_links'),
        ("auth_platform_identifier", 'auth_platform,auth_account_id', 'platform_bindings'),
        ("auth_provision_due", 'auth_status,auth_next_attempt_at', 'provision_jobs'),
        ("auth_provision_submission", 'auth_submission_id', 'provision_jobs'),
    )
    for name, columns, kind in indexes:
        connection.execute(f"CREATE INDEX {name} ON {PARENT}({columns}) WHERE record_kind='{kind}'")
    connection.execute(f"""CREATE UNIQUE INDEX auth_account_limit_key
        ON {PARENT}(user_id,auth_limit_kind,auth_limit_key) WHERE record_kind='{auth.LIMIT_KIND}'""")
    connection.execute(f"""CREATE INDEX auth_account_limit_expiry ON {PARENT}(auth_expires)
        WHERE record_kind='{auth.LIMIT_KIND}'""")
    connection.execute(f'ALTER TABLE users RENAME TO {auth.IDENTITY_INDEX}')
    connection.execute(f'DROP TRIGGER IF EXISTS avatar_dispatch_topology_account ON {auth.IDENTITY_INDEX}')
    install_chat_table_functions(connection, account_relation=auth.IDENTITY_INDEX)
    for table in auth.RECORDS:
        if table != 'users':
            connection.execute(f'DROP TABLE {table}')
        _install_view(connection, schema, table)
    _install_lifecycle_functions(connection, schema)


def finish_account_index(connection):
    if connection.execute(f"""SELECT EXISTS(SELECT FROM pg_attribute WHERE attrelid='{auth.IDENTITY_INDEX}'::regclass
        AND attname='username' AND NOT attisdropped)""").fetchone()[0]:
        columns = ','.join(f'DROP COLUMN {column}' for column in auth.COLUMNS['users'].split()[1:])
        connection.execute(f'ALTER TABLE {auth.IDENTITY_INDEX} {columns}')
