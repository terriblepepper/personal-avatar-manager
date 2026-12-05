"""Locate audit events by business key and track which transactions a cursor has seen."""

from psycopg import sql

from avatar.core.schema.performance import first_migration


ACTIVITY_LOCATIONS = 'avatar_audit_locations(text,boolean,pg_snapshot)'
ACTIVITY_READ = 'avatar_audit_event_rows(text,boolean,pg_snapshot)'
REVIEW_VISIBLE = 'avatar_review_request_visible(text,text,text)'
INBOX_HIDDEN = 'avatar_inbox_hidden_tasks(text)'
INBOX_TASK_STATE = 'avatar_inbox_task_state(text,text)'
OWN_EVENT_KEYS = 'avatar_own_event_keys(text)'
ACTIVITY_CURSOR = 'avatar_activity_cursor(text)'
INBOX_FUNCTIONS = ACTIVITY_LOCATIONS, ACTIVITY_READ, REVIEW_VISIBLE, INBOX_HIDDEN, INBOX_TASK_STATE, OWN_EVENT_KEYS, ACTIVITY_CURSOR


def install_activity_locations(connection):
    if not first_migration(connection, 'audit-activity-snapshots-v1'):
        install_activity_access(connection)
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute("""
        ALTER TABLE avatar_user_record_keys ADD COLUMN audit_xid xid8,
            ADD COLUMN audit_actor text,
            ADD CHECK (record_kind='audit_events' OR (audit_xid IS NULL AND audit_actor IS NULL));
        UPDATE avatar_user_record_keys k SET audit_xid=pg_current_xact_id(),audit_actor=u.audit_actor_id
        FROM avatar_user_data u WHERE k.record_kind='audit_events'
            AND (k.user_id,k.storage_id)=(u.user_id,u.id);
        CREATE INDEX avatar_audit_transactions ON avatar_user_record_keys(audit_xid)
            WHERE record_kind='audit_events';
        ALTER TABLE avatar_user_data ADD COLUMN activity_snapshot pg_snapshot
            CHECK (activity_snapshot IS NULL OR record_kind='agent_activity_cursors');
        CREATE OR REPLACE VIEW agent_activity_cursors WITH (security_invoker=true) AS
            SELECT user_id,last_event,admin,id,record_kind,activity_snapshot FROM avatar_user_data
            WHERE record_kind='agent_activity_cursors' AND id=-12 WITH LOCAL CHECK OPTION
    """)
    connection.execute(sql.SQL("""
        CREATE FUNCTION avatar_track_audit_transaction() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            UPDATE avatar_user_record_keys SET audit_xid=pg_current_xact_id(),audit_actor=NEW.audit_actor_id
            WHERE record_kind='audit_events' AND business_key=NEW.identity_event_id::text
              AND (user_id,storage_id)=(NEW.user_id,NEW.id);
            IF NOT FOUND THEN RAISE EXCEPTION 'Missing audit event key'; END IF;
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute("""
        CREATE TRIGGER avatar_track_audit_transaction AFTER INSERT OR UPDATE OF identity_event_id,audit_actor_id
            ON avatar_user_data FOR EACH ROW WHEN (NEW.record_kind='audit_events')
            EXECUTE FUNCTION avatar_track_audit_transaction()
    """)
    install_activity_access(connection)


def install_activity_access(connection):
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_activity_cursor(account text)
        RETURNS TABLE(is_admin boolean, cursor_admin bigint, activity_snapshot pg_snapshot)
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE owner_table regclass;
        BEGIN
            IF account='' OR (account IS DISTINCT FROM nullif(current_setting('avatar.user_id',true),'')
                              AND NOT pg_has_role(session_user,current_user,'USAGE')
                              AND NOT avatar_wire_service_access()) THEN
                RAISE insufficient_privilege USING MESSAGE='Inbox owner mismatch';
            END IF;
            owner_table := avatar_storage_partition(account);
            IF owner_table IS NULL THEN
                RETURN QUERY SELECT false,NULL::bigint,NULL::pg_snapshot;
                RETURN;
            END IF;
            RETURN QUERY EXECUTE format($read$
                SELECT EXISTS(SELECT FROM %1$s
                    WHERE user_id=$1 AND id=-17 AND record_kind='users' AND auth_role IN ('admin','super_admin')),
                    c.admin,c.activity_snapshot
                FROM (VALUES(1)) anchor
                LEFT JOIN %1$s c ON c.user_id=$1 AND c.id=-12 AND c.record_kind='agent_activity_cursors'
            $read$, owner_table) USING account;
        END
        $body$;
        CREATE OR REPLACE FUNCTION avatar_audit_locations(account text, include_actor boolean, previous pg_snapshot)
        RETURNS TABLE(owner_id text, storage_id bigint)
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE owner_access boolean := pg_has_role(session_user,current_user,'USAGE');
                actor_access boolean := include_actor AND avatar_account_is_admin();
                pending_owner text;
                owner_table regclass;
        BEGIN
            IF NOT owner_access AND to_regclass('avatar_rls_configuration') IS NOT NULL THEN
                SELECT EXISTS(SELECT FROM avatar_rls_configuration WHERE service_role=session_user) INTO owner_access;
            END IF;
            IF NOT owner_access AND account IS DISTINCT FROM nullif(current_setting('avatar.user_id',true),'') THEN
                RETURN;
            END IF;
            RETURN QUERY SELECT k.user_id,k.storage_id FROM avatar_user_record_keys k
            WHERE k.record_kind='audit_events'
              AND (k.user_id=account OR (actor_access AND k.audit_actor=account) OR (owner_access AND include_actor))
              AND (previous IS NULL OR (k.audit_xid>=pg_snapshot_xmin(previous)
                   AND NOT pg_visible_in_snapshot(k.audit_xid,previous)));

            IF actor_access AND NOT owner_access THEN
                FOR pending_owner IN
                    SELECT user_id FROM profile_submissions WHERE status='pending'
                    UNION SELECT user_id FROM soul_builds WHERE status='pending'
                LOOP
                    owner_table := avatar_storage_partition(pending_owner);
                    IF owner_table IS NOT NULL AND pending_owner<>account THEN
                        RETURN QUERY EXECUTE format($pending$
                            SELECT k.user_id,k.storage_id FROM %s e
                            JOIN avatar_user_record_keys k ON (k.user_id,k.storage_id)=(e.user_id,e.id)
                            WHERE e.user_id=$1 AND e.record_kind='audit_events' AND k.record_kind='audit_events'
                              AND k.audit_actor IS DISTINCT FROM $2
                              AND e.action IN ('提交创建审核','提交更新审核','soul 构建完成，等待审核')
                              AND ($3 IS NULL OR (k.audit_xid>=pg_snapshot_xmin($3)
                                   AND NOT pg_visible_in_snapshot(k.audit_xid,$3)))
                              AND avatar_review_request_visible(e.user_id,e.action,e.audit_detail)
                        $pending$, owner_table) USING pending_owner,account,previous;
                    END IF;
                END LOOP;
            END IF;
        END $body$
    """).format(schema,schema))
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_audit_event_rows(account text, include_actor boolean, previous pg_snapshot)
        RETURNS SETOF audit_events
        LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            location record;
            owner_table regclass;
        BEGIN
            FOR location IN
                SELECT owner_id,array_agg(storage_id) AS ids
                FROM avatar_audit_locations(account,include_actor,previous) GROUP BY owner_id
            LOOP
                owner_table := avatar_storage_partition(location.owner_id);
                IF owner_table IS NOT NULL THEN
                    RETURN QUERY EXECUTE format($read$
                        SELECT identity_event_id,nullif(user_id,''),actor,action,audit_detail,created_at,audit_actor_id
                        FROM %s WHERE user_id=$1 AND id=ANY($2) AND record_kind='audit_events'
                    $read$, owner_table) USING location.owner_id,location.ids;
                END IF;
            END LOOP;
        END
        $body$
    """).format(schema))
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_own_event_keys(account text) RETURNS SETOF text
        LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
            SELECT 'event:'||business_key FROM avatar_user_record_keys
            WHERE record_kind='audit_events' AND user_id=account
              AND (account=nullif(current_setting('avatar.user_id',true),'')
                   OR pg_has_role(session_user,current_user,'USAGE'))
        $body$;
        CREATE OR REPLACE FUNCTION avatar_review_request_visible(owner text, event_action text, detail text)
        RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            IF owner IS DISTINCT FROM nullif(current_setting('avatar.user_id',true),'')
               AND NOT avatar_account_is_admin() AND NOT avatar_wire_service_access()
               AND NOT pg_has_role(session_user,current_user,'USAGE') THEN
                RETURN false;
            END IF;
            IF event_action='soul 构建完成，等待审核' THEN
                RETURN EXISTS(SELECT FROM soul_builds b WHERE b.user_id=owner AND b.id=detail AND b.status='pending');
            ELSIF event_action IN ('提交创建审核','提交更新审核') THEN
                RETURN EXISTS(SELECT FROM profile_submissions s WHERE s.user_id=owner AND s.status='pending'
                    AND detail='资料修改于 '||s.last_modified_at);
            END IF;
            RETURN false;
        END $body$
    """).format(schema,schema))
    connection.execute(sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_inbox_hidden_tasks(account text) RETURNS SETOF text
        LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        DECLARE
            actor text := nullif(current_setting('avatar.user_id',true),'');
            worker boolean := avatar_wire_service_access();
            notice_table regclass;
            dialog_table regclass;
            location record;
        BEGIN
            IF account IS DISTINCT FROM actor AND NOT worker THEN RETURN; END IF;
            notice_table := avatar_storage_partition(account);
            IF notice_table IS NULL THEN RETURN; END IF;
            FOR location IN EXECUTE format($locate$
                SELECT k.user_id,array_agg(DISTINCT k.storage_id) AS ids
                FROM %s n JOIN avatar_user_record_keys k
                  ON k.record_kind='agent_dialogues' AND k.business_key=n.notice_task_id
                WHERE n.user_id=$1 AND n.record_kind='agent_notifications'
                  AND n.notice_kind IN ('message','paused') AND n.deleted_at IS NULL
                GROUP BY k.user_id
            $locate$, notice_table) USING account
            LOOP
                dialog_table := avatar_storage_partition(location.user_id);
                IF dialog_table IS NOT NULL THEN
                    RETURN QUERY EXECUTE format($read$
                        SELECT pdialog_id FROM %s WHERE user_id=$1 AND id=ANY($2)
                          AND record_kind='agent_dialogues' AND pdialog_delivery_mode<>'message'
                          AND ($3 IN (user_id,pdialog_target_user_id) OR $4)
                    $read$, dialog_table) USING location.user_id,location.ids,actor,worker;
                END IF;
            END LOOP;
        END
        $body$;
        CREATE OR REPLACE FUNCTION avatar_inbox_task_state(notice_task text, notice_owner text)
        RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO {}, pg_temp AS $body$
        BEGIN
            RETURN (SELECT
                CASE WHEN d.pdialog_rejected=1 THEN 'rejected' WHEN d.pdialog_accepted=1 THEN 'accepted'
                     WHEN d.pdialog_status='awaiting_acceptance' THEN 'pending' END
                FROM avatar_user_record_keys k JOIN avatar_user_data d ON d.user_id=k.user_id AND d.id=k.storage_id
                JOIN avatar_user_data m ON m.record_kind='agent_task_members' AND m.ptmem_task_id=d.pdialog_id
                   AND m.user_id=notice_owner AND m.ptmem_hidden=0
                WHERE k.record_kind='agent_dialogues' AND k.business_key=notice_task
                  AND d.record_kind='agent_dialogues' AND d.pdialog_target_user_id=notice_owner
                  AND d.pdialog_delivery_mode<>'message'
                  AND (nullif(current_setting('avatar.user_id',true),'') IN (d.user_id,d.pdialog_target_user_id)
                       OR avatar_wire_service_access()));
        END $body$
    """).format(schema,schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_track_audit_transaction(), '
                       + ', '.join(INBOX_FUNCTIONS) + ' FROM PUBLIC')
    if first_migration(connection, 'audit-pending-review-visibility-v1'):
        connection.execute("UPDATE agent_activity_cursors SET activity_snapshot=NULL WHERE admin=1 AND activity_snapshot IS NOT NULL")
