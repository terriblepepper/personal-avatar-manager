"""Commit signals for existing PostgreSQL ledgers."""
import re

from avatar.core.migrations import business_record_types as business

from psycopg import sql


# The channel carries only opaque routing keys. Query APIs still check ownership.
TRIGGERS = (
    ('chat', 'chat_generation_jobs', 'INSERT OR UPDATE OF state', """
        IF TG_OP = 'INSERT' OR OLD.state IS DISTINCT FROM NEW.state THEN
            PERFORM avatar_emit('work', 'chat');
        END IF;
        PERFORM avatar_emit('generation', NEW.user_id, NEW.request_id);
    """),
    ('peer', 'agent_dialogues', 'INSERT OR UPDATE', """
        IF TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM NEW.status THEN
            PERFORM avatar_emit('work', 'peer');
        END IF;
        PERFORM avatar_emit('dialogue', NEW.user_id);
        PERFORM avatar_emit('dialogue', NEW.target_user_id);
    """),
    ('peer_members', 'agent_session_members', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('dialogue', CASE WHEN TG_OP='DELETE' THEN OLD.user_id ELSE NEW.user_id END);
    """),
    ('task_members', 'agent_task_members', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('dialogue', CASE WHEN TG_OP='DELETE' THEN OLD.user_id ELSE NEW.user_id END);
    """),
    ('controls', 'agent_protocol_controls', 'INSERT OR UPDATE OF status,next_attempt', """
        IF NEW.status='queued' THEN PERFORM avatar_emit('work', 'controls'); END IF;
    """),
    ('index', 'file_rag_documents', 'INSERT OR UPDATE OF status,next_attempt_at,generation', """
        IF NEW.status='queued' THEN
            PERFORM avatar_emit('work', 'index');
        END IF;
    """),
    ('soul', 'soul_builds', 'INSERT OR UPDATE OF status OR DELETE', """
        IF TG_OP <> 'DELETE' AND NEW.status='queued' THEN PERFORM avatar_emit('work', 'soul'); END IF;
        IF (TG_OP <> 'DELETE' AND NEW.status='pending') OR (TG_OP <> 'INSERT' AND OLD.status='pending') THEN
            PERFORM avatar_emit('reviews');
        END IF;
    """),
    ('provision', 'provision_jobs', 'INSERT OR UPDATE OF status,next_attempt_at,registration_phase', """
        IF NEW.status IN ('queued','waiting') THEN PERFORM avatar_emit('work', 'provision'); END IF;
        PERFORM avatar_emit('overview', (SELECT user_id FROM profile_submissions WHERE id=NEW.submission_id));
    """),
    ('overview_profile', 'profile_records', 'INSERT OR UPDATE OF status,reason,draft', """
        PERFORM avatar_emit('overview', NEW.user_id);
    """),
    ('overview_avatar', 'avatar_records', 'INSERT OR UPDATE OF aic,profile,identity_status OR DELETE', """
        PERFORM avatar_emit('overview', CASE WHEN TG_OP='DELETE' THEN OLD.user_id ELSE NEW.user_id END);
    """),
    ('topology_avatar', 'avatar_records', 'INSERT OR UPDATE OF aic,identity_status OR DELETE', """
        IF TG_OP != 'UPDATE' OR OLD.aic IS DISTINCT FROM NEW.aic
                OR OLD.identity_status IS DISTINCT FROM NEW.identity_status THEN
            PERFORM avatar_emit('work', 'topology');
        END IF;
    """),
    ('topology_account', 'users', 'UPDATE OF account_status', """
        IF OLD.account_status IS DISTINCT FROM NEW.account_status THEN
            PERFORM avatar_emit('work', 'topology');
        END IF;
    """),
    ('topology_port', 'avatar_entity_ports', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('work', 'topology');
    """),
    ('topology_oidc', 'oidc_identities', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('work', 'topology');
    """),
    ('topology_link', 'oidc_identity_links', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('work', 'topology');
    """),
    ('identity', 'avatar_identity_jobs', 'INSERT OR UPDATE OF status,next_attempt_at', """
        IF NEW.status IN ('queued','waiting') THEN
            PERFORM avatar_emit('work', 'identity');
        ELSE
            PERFORM avatar_emit('work', 'provision');
        END IF;
    """),
    ('inbox', 'agent_notifications', 'INSERT OR UPDATE OF read_at,deleted_at OR DELETE', """
        IF TG_OP = 'INSERT' AND NEW.kind='activity' THEN RETURN NULL; END IF;
        PERFORM avatar_emit('inbox', CASE WHEN TG_OP='DELETE' THEN OLD.user_id ELSE NEW.user_id END);
    """),
    ('audit', 'audit_events', 'INSERT', """
        PERFORM avatar_emit('inbox', NEW.user_id);
        IF NEW.actor_id IS DISTINCT FROM NEW.user_id THEN PERFORM avatar_emit('inbox', NEW.actor_id); END IF;
    """),
    ('reviews', 'profile_submissions', 'INSERT OR UPDATE OF status OR DELETE', """
        IF (TG_OP <> 'DELETE' AND NEW.status='pending') OR (TG_OP <> 'INSERT' AND OLD.status='pending') THEN
            PERFORM avatar_emit('reviews');
        END IF;
    """),
)


def install_dispatch(connection, *, account_records, identity_records, auth_records=False, submission_records=False, soul_build_records=False, business_records=False):
    connection.execute('''CREATE TABLE IF NOT EXISTS avatar_dispatch_events (
        id BIGSERIAL PRIMARY KEY, payload TEXT NOT NULL)''')
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_emit(VARIADIC keys text[]) RETURNS void
        LANGUAGE plpgsql SET search_path TO {}, pg_temp AS $$
        DECLARE
            mode text := current_setting('avatar.dispatch_enabled', true);
        BEGIN
            IF mode = 'detect' THEN
                -- Probe once per external write transaction. If no relay owns the schema,
                -- hold a shared lock so its first scan follows this transaction's commit.
                mode := CASE WHEN pg_try_advisory_xact_lock_shared(
                    hashtextextended('avatar.dispatch:' || current_schema(), 0))
                    THEN 'off' ELSE 'on' END;
                PERFORM set_config('avatar.dispatch_enabled', mode, true);
            END IF;
            IF mode = 'on' THEN
                INSERT INTO avatar_dispatch_events(payload) VALUES (array_to_json(keys)::text);
                PERFORM pg_notify('avatar_dispatch_' || md5(current_schema()::text), '');
            END IF;
        END
        $$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_emit(text[]) FROM PUBLIC')
    for key, table, operation, body in TRIGGERS:
        if key == 'overview_profile':
            table, operation = 'avatar_user_data', 'INSERT OR UPDATE OF profile_status,profile_reason,profile_draft'
            body = "IF NEW.record_kind <> 'profile_records' THEN RETURN NULL; END IF;" + body
        elif key == 'inbox':
            table = 'avatar_user_data'
            body = """IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END)
                           <> 'agent_notifications' THEN RETURN NULL; END IF;""" + body.replace('NEW.kind','NEW.notice_kind')
        elif account_records and key in ('topology_port', 'identity'):
            kind, table = table, 'avatar_user_data'
            if key == 'identity':
                operation = operation.replace('status','identity_job_status')
                body = body.replace('NEW.status','NEW.identity_job_status')
            body = ("IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END) "
                    f"<> '{kind}' THEN RETURN NULL; END IF;") + body
        if identity_records and key in ('controls','overview_avatar','topology_avatar','audit'):
            kind, table = table, 'avatar_user_data'
            if key == 'controls':
                operation = operation.replace('status,next_attempt','control_status,control_next_attempt')
                body = body.replace('NEW.status','NEW.control_status')
            elif key == 'audit':
                body = body.replace('NEW.actor_id','NEW.audit_actor_id').replace("NEW.user_id","nullif(NEW.user_id,'')")
            else:
                for column in ('identity_status','aic','profile'):
                    operation = operation.replace(column, f'avatar_{column}')
                    body = body.replace(f'OLD.{column}', f'OLD.avatar_{column}').replace(f'NEW.{column}',f'NEW.avatar_{column}')
            body = ("IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END) "
                    f"<> '{kind}' THEN RETURN NULL; END IF;") + body
        if auth_records and key in ('provision','topology_account','topology_oidc','topology_link'):
            kind, table = table, 'avatar_user_data'
            for field in ('account_status','next_attempt_at','registration_phase','status','submission_id'):
                operation = re.sub(rf'\b{field}\b', f'auth_{field}', operation)
                body = body.replace(f'OLD.{field}', f'OLD.auth_{field}').replace(f'NEW.{field}', f'NEW.auth_{field}')
            body = ("IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END) "
                    f"<> '{kind}' THEN RETURN NULL; END IF;") + body
        if submission_records and key == 'reviews':
            table = 'avatar_user_data'
            operation = operation.replace('status','submission_status')
            body = """IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END)
                           <> 'profile_submissions' THEN RETURN NULL; END IF;
                       IF TG_OP='UPDATE' AND NEW.submission_status IS NOT DISTINCT FROM OLD.submission_status
                       THEN RETURN NULL; END IF;""" + body.replace('.status','.submission_status')
        if soul_build_records and key == 'soul':
            table = 'avatar_user_data'
            operation = operation.replace('status','build_status')
            body = """IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END)
                           <> 'soul_builds' THEN RETURN NULL; END IF;""" + body.replace('.status','.build_status')
        when = ''
        if business_records and table in business.TABLES:
            kind, table = table, 'avatar_user_data'
            operation = re.sub(r'(UPDATE OF )([a-z_, ]+)',lambda match: match[1]+','.join(
                business.column(kind,field.strip()) for field in match[2].split(',')),operation)
            body = re.sub(r'\b(NEW|OLD)\.(\w+)',lambda match:
                          f'{match[1]}.{business.column(kind,match[2])}',body)
            if 'INSERT' not in operation or 'DELETE' not in operation:
                target = 'OLD' if 'DELETE' in operation else 'NEW'
                when = f"WHEN ({target}.record_kind='{kind}') "
            body = ("IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END) "
                    f"<> '{kind}' THEN RETURN NULL; END IF;") + body
        name = sql.Identifier(f'avatar_dispatch_{key}')
        connection.execute(sql.SQL("""
            CREATE OR REPLACE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql
            SECURITY DEFINER SET search_path TO {}, pg_temp AS $$
            BEGIN
                {}
                RETURN NULL;
            END
            $$
        """).format(name, schema, sql.SQL(body)))
        connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION {}() FROM PUBLIC').format(name))
        connection.execute(sql.SQL("""
            CREATE OR REPLACE TRIGGER {} AFTER {} ON {}
            FOR EACH ROW {}EXECUTE FUNCTION {}()
        """).format(name, sql.SQL(operation), sql.Identifier(table), sql.SQL(when), name))
