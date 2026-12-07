"""Protocol request, wire receipt and retention SQL."""
import json
from datetime import datetime, timedelta, timezone

from avatar.contracts.db import ServiceScope, StatementSpec
from avatar.contracts.ports import RunConflict
from avatar.core.db import dump


_DELEGATED_KEY = "user_id,local_aic,peer_aic,group_id,result_id"
PRUNE_PEER_HISTORY = StatementSpec('wire.prune_peer_history', f"""DELETE FROM agent_wire_delegated_results
    WHERE ({_DELEGATED_KEY}) IN (
        SELECT {_DELEGATED_KEY} FROM agent_wire_delegated_results
        WHERE NOT is_latest AND sent_at<%s ORDER BY sent_at,user_id,result_id LIMIT 200 FOR UPDATE SKIP LOCKED
    )""")


def peer_receipt_retention(task_present, wire_retained):
    prune_terminal = StatementSpec('wire.prune_peer_terminal', f"""DELETE FROM agent_wire_delegated_results
        WHERE ({_DELEGATED_KEY}) IN (
            SELECT r.user_id,r.local_aic,r.peer_aic,r.group_id,r.result_id FROM agent_wire_delegated_results r
            WHERE r.is_latest AND r.sent_at<%s AND r.state IN ('completed','canceled','failed','rejected')
              AND NOT {task_present("r.task_id")}
              AND NOT EXISTS (SELECT 1 FROM agent_wire_delegated_results history
                WHERE (history.user_id,history.local_aic,history.peer_aic,history.group_id,history.session_id,history.task_id)
                    =(r.user_id,r.local_aic,r.peer_aic,r.group_id,r.session_id,r.task_id) AND NOT history.is_latest)
            ORDER BY r.sent_at,r.user_id,r.result_id LIMIT %s FOR UPDATE OF r SKIP LOCKED
        )""")
    prune_commands = StatementSpec('wire.prune_peer_commands', f"""WITH expired AS (
            SELECT t.user_id,t.local_aic,t.peer_aic,t.command_id FROM agent_wire_command_times t
            WHERE t.sent_at<%s AND NOT {task_present("t.task_id")}
              AND NOT EXISTS (SELECT 1 FROM agent_wire_delegated_results r WHERE r.is_latest
                AND (r.user_id,r.local_aic,r.peer_aic,r.task_id)=(t.user_id,t.local_aic,t.peer_aic,t.task_id))
              AND NOT EXISTS (SELECT 1 FROM agent_wire_receipts r
                WHERE (r.local_aic,r.peer_aic,r.command_id)=(t.peer_aic,t.local_aic,t.command_id))
              AND NOT EXISTS (SELECT 1 FROM agent_wire_results r
                WHERE (r.local_aic,r.peer_aic,r.command_id)=(t.peer_aic,t.local_aic,t.command_id))
              AND (t.task_id IS NOT NULL OR NOT {wire_retained("t.local_aic", "t.peer_aic", "t.command_id")})
            ORDER BY t.sent_at,t.user_id,t.command_id LIMIT 200 FOR UPDATE OF t SKIP LOCKED)
        DELETE FROM agent_wire_command_times t USING expired e
        WHERE (t.user_id,t.local_aic,t.peer_aic,t.command_id)=(e.user_id,e.local_aic,e.peer_aic,e.command_id)
    """)

    def prune_peer_command_times(database):
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        with database.write(ServiceScope('Retain peer commands referenced by active tasks')) as db:
            # Keep the task existence checks in the same statement as the delete.
            old = db.execute(PRUNE_PEER_HISTORY, (cutoff,))
            db.execute(prune_terminal, (cutoff, 200 - old))
            db.execute(prune_commands, (cutoff,))

    return prune_peer_command_times


_VISITOR_LIMITS = StatementSpec('visitor.access_limits', """SELECT visitor_daily_limit,total_daily_limit
    FROM town_access_limits WHERE user_id=%s""")
_SAVE_VISITOR_LIMITS = StatementSpec('visitor.save_access_limits', """INSERT INTO town_access_limits(
    user_id,visitor_daily_limit,total_daily_limit) VALUES(%s,%s,%s)
    ON CONFLICT(user_id) DO UPDATE SET visitor_daily_limit=excluded.visitor_daily_limit,
    total_daily_limit=excluded.total_daily_limit""")


def visitor_limits(db, owner):
    return db.query_one(_VISITOR_LIMITS, (owner,))


def save_visitor_limits(db, owner, limits):
    db.execute(_SAVE_VISITOR_LIMITS, (owner, limits.visitor_daily_limit, limits.total_daily_limit))


_TASK_COLUMNS = """t.user_id,t.task_number,t.local_aic,t.peer_aic,t.group_id,t.session_id,t.task_id,
    t.command_id,t.document,extract(epoch FROM t.deadline)::double precision AS deadline,
    t.direct_peer,t.direct_skill,t.state,t.sent_at,t.is_guest"""
_TASK_SCOPE = """t.user_id=%s AND t.local_aic=%s AND t.group_id=%s AND t.task_id=%s
    AND (t.session_id=%s OR (t.session_id='' AND t.visitor_session=%s))"""
_FIND_TASK = StatementSpec('aip.task_by_scope', f"""SELECT {_TASK_COLUMNS} FROM avatar_aip_tasks t
    WHERE {_TASK_SCOPE} AND t.peer_aic=%s LIMIT 2""")
_FIND_DIRECT_TASK = StatementSpec('aip.task_by_direct_scope', f"""SELECT {_TASK_COLUMNS} FROM avatar_aip_tasks t
    WHERE {_TASK_SCOPE} AND t.direct_peer=%s LIMIT 2""")
_TASK_BY_NUMBER = StatementSpec('aip.task_by_number', f"""SELECT {_TASK_COLUMNS} FROM avatar_aip_tasks t
    WHERE t.user_id=%s AND t.task_number=%s""")
_DELETE_TASK = StatementSpec('aip.delete_task', 'DELETE FROM avatar_aip_tasks WHERE user_id=%s AND task_number=%s')
_TASK_VALUE_FIELDS = """document=%s,deadline=to_timestamp(%s),state=%s,sent_at=%s,writer_id=%s,
    finished_at=%s,visitor_session=%s"""
_UPDATE_TASK = StatementSpec('aip.update_task', f"""UPDATE avatar_aip_tasks SET {_TASK_VALUE_FIELDS}
    WHERE user_id=%s AND task_number=%s""")
_RESTART_TASK = StatementSpec('aip.restart_task', f"""UPDATE avatar_aip_tasks SET command_id=%s,{_TASK_VALUE_FIELDS}
    WHERE user_id=%s AND task_number=%s""")
_INSERT_TASK = StatementSpec('aip.insert_task', """INSERT INTO avatar_aip_tasks(
    user_id,local_aic,peer_aic,group_id,session_id,task_id,command_id,document,deadline,
    state,sent_at,writer_id,finished_at,visitor_session,is_guest)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),%s,%s,%s,%s,%s,%s) RETURNING task_number""")
_COMMAND_TASK = StatementSpec('aip.task_by_command', """SELECT task_id FROM avatar_aip_task_commands
    WHERE user_id=%s AND local_aic=%s AND peer_aic=%s AND group_id=%s AND session_id=%s AND command_id=%s""")
_ADD_COMMAND = StatementSpec('aip.add_command', """INSERT INTO avatar_aip_task_commands(
    user_id,task_number,local_aic,peer_aic,group_id,session_id,task_id,command_id)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""")
_RECOVER_WORKING = StatementSpec('aip.recover_working', f"""SELECT {_TASK_COLUMNS} FROM avatar_aip_tasks t
    WHERE t.state='working' AND (t.deadline IS NULL OR t.deadline<=to_timestamp(%s))
    AND NOT (t.is_guest AND coalesce(t.sent_at<%s,false)) ORDER BY t.deadline NULLS FIRST,t.task_number
    LIMIT %s FOR UPDATE SKIP LOCKED""")
_EXPIRE_DIRECT = StatementSpec('aip.expire_direct', f"""SELECT {_TASK_COLUMNS} FROM avatar_aip_tasks t
    WHERE t.direct_peer IS NOT NULL AND t.deadline<=to_timestamp(%s) AND t.state IN ('working','awaiting-completion')
    ORDER BY t.deadline,t.task_number LIMIT %s FOR UPDATE SKIP LOCKED""")
_PRUNE_DIRECT = StatementSpec('aip.prune_direct', """WITH expired AS (
    SELECT t.user_id,t.task_number FROM avatar_aip_tasks t
    WHERE t.direct_peer IS NOT NULL AND t.state IN ('completed','canceled','failed','rejected')
      AND t.finished_at<%s AND NOT EXISTS (SELECT 1 FROM avatar_direct_receipts r
        WHERE r.user_id=t.user_id AND r.task_number=t.task_number AND r.outcome IS NOT NULL)
    ORDER BY t.finished_at,t.task_number LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM avatar_aip_tasks t USING expired e WHERE (t.user_id,t.task_number)=(e.user_id,e.task_number)""")
_PRUNE_GUESTS = StatementSpec('aip.prune_guests', """WITH expired AS (
    SELECT t.user_id,t.task_number FROM avatar_aip_tasks t
    WHERE t.is_guest AND t.sent_at<%s AND (t.deadline IS NULL OR t.deadline<=to_timestamp(%s))
      AND NOT EXISTS (SELECT 1 FROM avatar_direct_receipts r WHERE r.user_id=t.user_id
         AND r.task_number=t.task_number AND (r.outcome IS NOT NULL OR NOT r.settled))
    ORDER BY t.sent_at,t.task_number LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM avatar_aip_tasks t USING expired e WHERE (t.user_id,t.task_number)=(e.user_id,e.task_number)""")
_PRUNE_REQUESTS = StatementSpec('visitor.prune_requests', """WITH expired AS (
    SELECT user_id,request_id FROM town_visitor_requests WHERE created_at<%s
    ORDER BY created_at,user_id,request_id LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM town_visitor_requests r USING expired e WHERE (r.user_id,r.request_id)=(e.user_id,e.request_id)""")
_VISITOR_USAGE = StatementSpec('visitor.visitor_usage', """SELECT count(*) FILTER (WHERE visitor_id=%s) AS visitor,
    count(*) AS total FROM town_visitor_requests WHERE user_id=%s AND created_at>=(%s::date::timestamp AT TIME ZONE 'UTC')""")
_ADD_VISIT = StatementSpec('visitor.add_visit', """INSERT INTO town_visitor_requests(
    user_id,visitor_id,created_at) VALUES(%s,%s,%s)""")
_VISITOR_BUSY = StatementSpec('visitor.visitor_busy', """SELECT count(*)>=%s OR coalesce(bool_or(
    coalesce(nullif(session_id,''),visitor_session)=nullif(%s,'')),false) AS busy
    FROM avatar_aip_tasks WHERE user_id=%s AND local_aic=%s AND peer_aic=%s
    AND (state='working' OR writer_id IS NOT NULL) AND deadline>to_timestamp(%s)""")
_DIRECT_RECEIPT = StatementSpec('aip.direct_receipt', """SELECT r.fingerprint,r.document,t.peer_aic
    FROM avatar_direct_receipts r JOIN avatar_aip_tasks t ON (t.user_id,t.task_number)=(r.user_id,r.task_number)
    WHERE r.user_id=%s AND r.local_aic=%s AND r.peer_aic=%s AND r.group_id=%s AND r.command_id=%s""")
_DIRECT_BIND = StatementSpec('aip.bind_direct_task', """UPDATE avatar_aip_tasks SET direct_peer=%s,
    direct_skill=COALESCE(direct_skill,%s),skill_id=COALESCE(skill_id,%s)
    WHERE user_id=%s AND task_number=%s""")
_SAVE_DIRECT_RECEIPT = StatementSpec('aip.save_direct_receipt', """INSERT INTO avatar_direct_receipts(
    user_id,task_number,local_aic,peer_aic,group_id,command_id,fingerprint,document,operation,settled,outcome,expires_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::timestamptz+INTERVAL '30 days')""")
_PENDING_AUDITS = StatementSpec('aip.pending_direct_audits', """SELECT r.user_id,r.peer_aic,r.group_id,r.command_id,
    r.operation,r.outcome,t.session_id,t.task_id FROM avatar_direct_receipts r JOIN avatar_aip_tasks t
    ON (r.user_id,r.task_number)=(t.user_id,t.task_number)
    WHERE r.local_aic=%s AND r.outcome IS NOT NULL AND r.audit_until<=to_timestamp(%s)
    ORDER BY r.user_id,r.task_number,r.command_id LIMIT 200""")
_AUDIT_KEY = "user_id=%s AND local_aic=%s AND peer_aic=%s AND group_id=%s AND command_id=%s AND outcome=%s"
_CLAIM_AUDIT = StatementSpec('aip.claim_direct_audit', f"""UPDATE avatar_direct_receipts SET audit_until=to_timestamp(%s)
    WHERE {_AUDIT_KEY} AND audit_until<=to_timestamp(%s)""")
_ACKNOWLEDGE_AUDIT = StatementSpec('aip.ack_direct_audit', f"""UPDATE avatar_direct_receipts
    SET outcome=NULL,audit_until=to_timestamp(0) WHERE {_AUDIT_KEY} AND audit_until=to_timestamp(%s)""")
_SETTLE_RECEIPT = StatementSpec('aip.settle_direct_receipt', """UPDATE avatar_direct_receipts SET settled=TRUE,outcome=%s
    WHERE user_id=%s AND task_number=%s AND NOT settled""")


def _turn_data(document, deadline):
    state = document['status']['state']
    sent_at = document['sentAt']
    writer = document['id'] if state == 'working' else document.get('_wit', {}).get('writer')
    finished = sent_at if state in ('completed','canceled','failed','rejected') else None
    return dump(document), deadline, state, sent_at, writer, finished, document.get('sessionId')


_RUN_TASK_VISIBLE = StatementSpec('aip.run_task_visible', """
    SELECT 1 FROM avatar_aip_tasks WHERE user_id=%s AND task_number=%s::bigint
""")


class PersonalTaskRepository:
    @staticmethod
    def run_visible(db, owner, task_number):
        return db.query_one(_RUN_TASK_VISIBLE, (owner, task_number)) is not None

    @staticmethod
    def matches(db, owner, scope, *, direct_peer=None):
        aic, caller, group, session, task = scope
        params = (owner, aic, group, task, session, session)
        if direct_peer is not None:
            return db.query_all(_FIND_DIRECT_TASK, (*params, direct_peer))
        return db.query_all(_FIND_TASK, (*params, caller))

    @staticmethod
    def by_number(db, owner, task_number):
        return db.query_one(_TASK_BY_NUMBER, (owner, task_number))

    @staticmethod
    def delete(db, owner, task_number):
        db.execute(_DELETE_TASK, (owner, task_number))

    @staticmethod
    def save(db, owner, task_number, document, deadline=None):
        db.execute(_UPDATE_TASK, (*_turn_data(document, deadline), owner, task_number))

    @staticmethod
    def start(db, owner, scope, command_id, document, deadline, *, task_number=None):
        values = _turn_data(document, deadline)
        if task_number is None:
            return db.query_one(_INSERT_TASK, (owner, *scope, command_id, *values,
                                               '#guest:' in scope[1]))['task_number']
        db.execute(_RESTART_TASK, (command_id, *values, owner, task_number))
        return task_number

    @staticmethod
    def command_task(db, owner, scope, command_id):
        return db.query_one(_COMMAND_TASK, (owner, *scope[:4], command_id))

    @staticmethod
    def add_command(db, owner, task_number, scope, command_id):
        db.execute(_ADD_COMMAND, (owner, task_number, *scope, command_id))

    @staticmethod
    def recoverable(db, timestamp, guest_cutoff, limit):
        return db.query_all(_RECOVER_WORKING, (timestamp, guest_cutoff, limit))

    @staticmethod
    def expiring_direct(db, timestamp, limit):
        return db.query_all(_EXPIRE_DIRECT, (timestamp, limit))

    @staticmethod
    def prune_direct(db, cutoff, limit):
        db.execute(_PRUNE_DIRECT, (cutoff, limit))

    @staticmethod
    def prune_guests(db, cutoff, timestamp, old_requests, limit):
        db.execute(_PRUNE_GUESTS, (cutoff, timestamp, limit))
        db.execute(_PRUNE_REQUESTS, (old_requests, limit))

    @staticmethod
    def direct_receipt(db, owner, aic, peer, group, command_id):
        return db.query_one(_DIRECT_RECEIPT, (owner, aic, peer, group, command_id))

    @staticmethod
    def bind_direct(db, owner, task_number, peer, skill):
        db.execute(_DIRECT_BIND, (peer, skill, skill, owner, task_number))

    @staticmethod
    def add_direct_receipt(db, owner, task_number, aic, peer, group, command_id, fingerprint,
                           document, operation, settled, outcome):
        db.execute(_SAVE_DIRECT_RECEIPT, (owner, task_number, aic, peer, group, command_id, fingerprint,
                                         dump(document), operation, settled, outcome, document['sentAt']))

    @staticmethod
    def pending_audits(db, aic, timestamp):
        return db.query_all(_PENDING_AUDITS, (aic, timestamp))

    @staticmethod
    def claim_audit(db, aic, row, until, timestamp):
        return db.execute(_CLAIM_AUDIT, (until, row['user_id'], aic, row['peer_aic'], row['group_id'],
                                         row['command_id'], row['outcome'], timestamp)) == 1

    @staticmethod
    def acknowledge_audit(db, aic, row, until):
        db.execute(_ACKNOWLEDGE_AUDIT, (row['user_id'], aic, row['peer_aic'], row['group_id'],
                                       row['command_id'], row['outcome'], until))

    @staticmethod
    def settle_receipt(db, owner, task_number, outcome):
        db.execute(_SETTLE_RECEIPT, (outcome, owner, task_number))

    @staticmethod
    def visitor_usage(db, owner, visitor, day):
        return db.query_one(_VISITOR_USAGE, (visitor, owner, day))

    @staticmethod
    def add_visit(db, owner, visitor, timestamp):
        db.execute(_ADD_VISIT, (owner, visitor, timestamp))

    @staticmethod
    def visitor_busy(db, owner, aic, peer, session, limit, timestamp):
        return db.query_one(_VISITOR_BUSY, (limit, session, owner, aic, peer, timestamp))['busy']


class PersonalExecutionAuthority:
    def __init__(self, task_number, owner, writer, run_id, verify_lease):
        self.task_number, self.owner, self.writer, self.run_id = task_number, owner, writer, run_id
        self.verify_lease = verify_lease

    def verify(self, session):
        row = PersonalTaskRepository.by_number(session, self.owner, self.task_number)
        document = json.loads(row['document']) if row else {}
        run = document.get('_agent_resume', {})
        if (not row or document.get('id') != self.writer or row['state'] != 'working'
                or run.get('run_id') != self.run_id or run.get('owner') != self.owner):
            raise RunConflict('当前任务已结束或已被其他执行者接管')
        if lease := run.get('lease'):
            self.verify_lease(session, self.owner, lease)

_PUBLIC_ORIGIN = StatementSpec('protocol.public_origin', 'SELECT avatar_public_url() AS value')


def configured_public_origin(db):
    row = db.query_one(_PUBLIC_ORIGIN)
    return json.loads(row['value']) if row and row['value'] else ''


_WIRE_KEY = "user_id=%s AND local_aic=%s AND peer_aic=%s AND command_id=%s"
_WIRE_COMMAND = StatementSpec('wire.command', f"""SELECT sent_at,task_id,fingerprint FROM agent_wire_command_times
    WHERE {_WIRE_KEY}""")
_ADD_WIRE_COMMAND = StatementSpec('wire.add_command', """INSERT INTO agent_wire_command_times(
    user_id,local_aic,peer_aic,command_id,sent_at,task_id,fingerprint) VALUES(%s,%s,%s,%s,%s,%s,%s)""")
_BIND_COMMAND = StatementSpec('wire.bind_legacy_command', f"""UPDATE agent_wire_command_times SET task_id=%s,fingerprint=%s
    WHERE {_WIRE_KEY}""")
_REVERSE_FINGERPRINT = StatementSpec('wire.reverse_receipt_fingerprint', """SELECT fingerprint
    FROM agent_wire_receipts WHERE local_aic=%s AND peer_aic=%s AND command_id=%s""")
_DELEGATED_SCOPE = "user_id=%s AND local_aic=%s AND peer_aic=%s AND group_id=%s AND session_id=%s AND task_id=%s"
_LATEST_DELEGATED = StatementSpec('wire.latest_delegated', f"""SELECT document FROM agent_wire_delegated_results
    WHERE {_DELEGATED_SCOPE} AND is_latest""")
_DELEGATED_RESULT = StatementSpec('wire.delegated_result', """SELECT document FROM agent_wire_delegated_results
    WHERE user_id=%s AND local_aic=%s AND peer_aic=%s AND group_id=%s AND result_id=%s""")
_REPLACE_DELEGATED = StatementSpec('wire.clear_latest_delegated', f"""UPDATE agent_wire_delegated_results
    SET is_latest=FALSE WHERE {_DELEGATED_SCOPE} AND is_latest""")
_INSERT_DELEGATED = StatementSpec('wire.add_delegated', """INSERT INTO agent_wire_delegated_results(
    user_id,local_aic,peer_aic,group_id,session_id,task_id,result_id,document,is_latest,sent_at,state)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,TRUE,%s,%s)""")
_WIRE_RESULT = StatementSpec('wire.result', f"SELECT * FROM agent_wire_results WHERE {_WIRE_KEY}")
_WIRE_RECEIPT = StatementSpec('wire.receipt', f"SELECT fingerprint,document FROM agent_wire_receipts WHERE {_WIRE_KEY}")
_LATEST_WIRE = StatementSpec('wire.latest_result', """SELECT command_id,state,document FROM agent_wire_results
    WHERE user_id=%s AND local_aic=%s AND peer_aic=%s AND task_id=%s AND session_id=%s
    ORDER BY result_number DESC LIMIT 1""")
_FIRST_WIRE = StatementSpec('wire.first_command', """SELECT command_id FROM agent_wire_results
    WHERE user_id=%s AND local_aic=%s AND peer_aic=%s AND task_id=%s AND session_id=%s
    ORDER BY result_number LIMIT 1""")
_DIRECTIONS = StatementSpec('wire.latest_directions', """SELECT DISTINCT ON (local_aic,peer_aic)
    local_aic,peer_aic,state FROM agent_wire_results WHERE user_id=ANY(%s::text[]) AND task_id=%s
    AND session_id=%s ORDER BY local_aic,peer_aic,result_number DESC""")
_INSERT_WIRE_RESULT = StatementSpec('wire.save_result', """INSERT INTO agent_wire_results(
    user_id,local_aic,peer_aic,command_id,session_id,task_id,state,document) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""")
_INSERT_WIRE_RECEIPT = StatementSpec('wire.save_receipt', """INSERT INTO agent_wire_receipts(
    user_id,local_aic,peer_aic,command_id,fingerprint,document) VALUES(%s,%s,%s,%s,%s,%s)""")
_COMPLETE_WIRE_TURN = StatementSpec('wire.complete_turn', f"""UPDATE agent_wire_results SET state=%s,document=%s
    WHERE {_WIRE_KEY} AND state='working'""")
_SET_WIRE_STATE = StatementSpec('wire.control_result', f"""UPDATE agent_wire_results SET state=%s,document=%s
    WHERE {_WIRE_KEY}""")
_WORKING_WIRE = StatementSpec('wire.working_results', """SELECT * FROM agent_wire_results
    WHERE state='working' FOR UPDATE SKIP LOCKED""")
_WORKING_WIRE_AIC = StatementSpec('wire.working_results_for_aic', """SELECT * FROM agent_wire_results
    WHERE state='working' AND local_aic=%s FOR UPDATE SKIP LOCKED""")
_ENQUEUE_AUDIT = StatementSpec('wire.add_signed_audit', """INSERT INTO agent_wire_audits(
    user_id,local_aic,peer_aic,command_id,task_id,session_id,group_id,operation,outcome) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""")
_UNSTARTED_AUDIT = StatementSpec('wire.is_unstarted', f"""SELECT 1 FROM agent_wire_audits WHERE {_WIRE_KEY}
    AND NOT started AND outcome IS NULL""")
_CLAIM_WIRE_AUDIT = StatementSpec('wire.begin_signed_turn', f"""UPDATE agent_wire_audits SET started=TRUE
    WHERE {_WIRE_KEY} AND NOT started AND NOT intent_pending AND outcome IS NULL""")
_LEGACY_WIRE_AUDIT = StatementSpec('wire.recover_legacy_audit', """INSERT INTO agent_wire_audits(
    user_id,local_aic,peer_aic,command_id,task_id,session_id,operation,intent_pending,started)
    SELECT user_id,local_aic,peer_aic,%s,task_id,session_id,
       CASE WHEN command_id=%s THEN 'start' ELSE 'continue' END,FALSE,TRUE
    FROM agent_wire_results WHERE user_id=%s AND local_aic=%s AND peer_aic=%s AND task_id=%s AND session_id=%s
    ORDER BY result_number LIMIT 1 ON CONFLICT(user_id,local_aic,peer_aic,command_id) DO NOTHING""")
_PENDING_AICS = StatementSpec('wire.pending_audit_entities', """SELECT DISTINCT local_aic FROM agent_wire_audits
    WHERE intent_pending OR outcome IS NOT NULL""")
_PENDING_WIRE_AUDITS = """SELECT * FROM agent_wire_audits WHERE local_aic=%s AND (intent_pending OR outcome IS NOT NULL)"""
_AUDITS_BY_AIC = StatementSpec('wire.pending_audits', _PENDING_WIRE_AUDITS)
_AUDITS_BY_SCOPE = StatementSpec('wire.pending_audits_for_task',
    _PENDING_WIRE_AUDITS + " AND peer_aic=%s AND task_id=%s AND session_id=%s")
_ACK_INTENT = StatementSpec('wire.ack_intent', f"UPDATE agent_wire_audits SET intent_pending=FALSE WHERE {_WIRE_KEY}")
_ACK_OUTCOME = StatementSpec('wire.ack_outcome', f"DELETE FROM agent_wire_audits WHERE {_WIRE_KEY}")
_WIRE_OUTCOME = StatementSpec('wire.record_outcome', f"UPDATE agent_wire_audits SET outcome=%s WHERE {_WIRE_KEY}")


_RUN_WIRE_RESULT = StatementSpec('wire.run_result', """
    SELECT state,document FROM agent_wire_results
    WHERE user_id=%s AND task_id=%s AND session_id=%s AND command_id=%s AND local_aic=%s AND peer_aic=%s
""")
_PAUSE_RUN_WIRE = StatementSpec('wire.pause_run', """
    UPDATE agent_wire_results SET state='awaiting-input',document=%s
    WHERE user_id=%s AND task_id=%s AND session_id=%s AND command_id=%s
      AND local_aic=%s AND peer_aic=%s AND state='working'
""")
_RUN_WIRE_WORKING = StatementSpec('wire.run_working', """
    SELECT 1 FROM agent_wire_results WHERE user_id=%s AND local_aic=%s AND peer_aic=%s
        AND command_id=%s AND task_id=%s AND session_id=%s AND state='working'
""")


class WireRepository:
    @staticmethod
    def run_result(db, key):
        return db.query_one(_RUN_WIRE_RESULT, key)

    @staticmethod
    def pause_run(db, key, result):
        return db.execute(_PAUSE_RUN_WIRE, (dump(result), *key))

    @staticmethod
    def run_working(db, owner, wire_key, task, session):
        return db.query_one(_RUN_WIRE_WORKING, (owner, *wire_key, task, session)) is not None

    @staticmethod
    def command(db, owner, key):
        return db.query_one(_WIRE_COMMAND, (owner, *key))

    @staticmethod
    def add_command(db, owner, key, sent_at, task_id, fingerprint):
        db.execute(_ADD_WIRE_COMMAND, (owner, *key, sent_at, task_id, fingerprint))

    @staticmethod
    def bind_command(db, owner, key, task_id, fingerprint):
        db.execute(_BIND_COMMAND, (task_id, fingerprint, owner, *key))

    @staticmethod
    def reverse_fingerprint(db, key):
        local, peer, command = key
        row = db.query_one(_REVERSE_FINGERPRINT, (peer, local, command))
        return row['fingerprint'] if row else None

    @staticmethod
    def latest_delegated(db, owner, scope):
        return db.query_one(_LATEST_DELEGATED, (owner, *scope))

    @staticmethod
    def delegated_result(db, owner, key):
        return db.query_one(_DELEGATED_RESULT, (owner, *key))

    @staticmethod
    def replace_delegated(db, owner, scope, message, sent_at):
        db.execute(_REPLACE_DELEGATED, (owner, *scope))
        db.execute(_INSERT_DELEGATED, (owner, *scope, message['id'], dump(message), sent_at,
                                      message['status']['state']))

    @staticmethod
    def result(db, owner, key):
        return db.query_one(_WIRE_RESULT, (owner, *key))

    @staticmethod
    def receipt(db, owner, key):
        return db.query_one(_WIRE_RECEIPT, (owner, *key))

    @staticmethod
    def latest(db, owner, scope):
        return db.query_one(_LATEST_WIRE, (owner, *scope))

    @staticmethod
    def first_command(db, owner, scope):
        return db.query_one(_FIRST_WIRE, (owner, *scope))

    @staticmethod
    def control_directions(db, owners, task, session):
        return db.query_all(_DIRECTIONS, (list(owners), task, session))

    @staticmethod
    def add_result(db, owner, key, command, result):
        db.execute(_INSERT_WIRE_RESULT, (owner, *key, command['sessionId'], command['taskId'],
                                        result['status']['state'], dump(result)))

    @staticmethod
    def add_receipt(db, owner, key, digest, result=None):
        db.execute(_INSERT_WIRE_RECEIPT, (owner, *key, digest, dump(result) if result else None))

    @staticmethod
    def change_state(db, owner, key, result, *, working_only=False, outcome=None):
        state = result['status']['state']
        if not db.execute(_COMPLETE_WIRE_TURN if working_only else _SET_WIRE_STATE,
                          (state, dump(result), owner, *key)):
            return False
        if working_only and state != 'working':
            db.execute(_WIRE_OUTCOME, (outcome or state, owner, *key))
        return True

    @staticmethod
    def working(db, aic):
        return db.query_all(_WORKING_WIRE) if aic is None else db.query_all(_WORKING_WIRE_AIC, (aic,))

    @staticmethod
    def enqueue_audit(db, owner, command, context, state):
        db.execute(_ENQUEUE_AUDIT, (owner, context.local_aic, context.peer_aic, command['id'],
            command['taskId'], command['sessionId'], getattr(context, 'group_id', None), command['command'],
            None if state == 'working' else state))

    @staticmethod
    def unstarted_audit(db, owner, key):
        return db.query_one(_UNSTARTED_AUDIT, (owner, *key)) is not None

    @staticmethod
    def claim_audit(db, owner, key):
        return db.execute(_CLAIM_WIRE_AUDIT, (owner, *key)) > 0

    @staticmethod
    def track_legacy_audit(db, row):
        db.execute(_LEGACY_WIRE_AUDIT, (row['command_id'], row['command_id'], row['user_id'],
                                       row['local_aic'], row['peer_aic'], row['task_id'], row['session_id']))

    @staticmethod
    def pending_entities(db):
        return {row['local_aic'] for row in db.query_all(_PENDING_AICS)}

    @staticmethod
    def pending_peer_audits(db, aic, scope):
        return db.query_all(_AUDITS_BY_SCOPE, (aic, *scope[1:])) if scope else db.query_all(_AUDITS_BY_AIC, (aic,))

    @staticmethod
    def acknowledge_peer_audit(db, owner, key, phase):
        db.execute(_ACK_INTENT if phase == 'intent' else _ACK_OUTCOME, (owner, *key))


_LIVE_DELIVERY = StatementSpec('aip.public_delivery', 'SELECT avatar_aip_live_delivery(%s,%s) AS delivery')
_RETAINED_DELIVERY = StatementSpec('aip.retained_delivery', 'SELECT avatar_aip_retained_delivery(%s,%s) AS delivery')


def delivery_capability(db, task_number, token, *, require_active):
    row = db.query_one(_LIVE_DELIVERY if require_active else _RETAINED_DELIVERY, (task_number, token))
    return json.loads(row['delivery']) if row and row['delivery'] else None
