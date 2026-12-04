"""补签与分身协议回执一起提交的审计事件，队列仅保存协议标识和状态。"""
import asyncio
import logging
from weakref import WeakValueDictionary

from wit.acps.aip.base import AipContext
from wit_acps_task_runtime import TASK_AUDIT

from avatar.core.execution import run_blocking


class PeerAudit:
    def __init__(self, database):
        self.database = database
        self.locks = WeakValueDictionary()

    @staticmethod
    def enqueue(db, command, context, state):
        db.execute("""INSERT INTO agent_wire_audits(local_aic,peer_aic,command_id,task_id,session_id,
            group_id,operation,outcome) VALUES(?,?,?,?,?,?,?,?)""",
            (context.local_aic, context.peer_aic, command['id'], command['taskId'], command['sessionId'],
             getattr(context, 'group_id', None), command['command'], None if state == 'working' else state))

    @staticmethod
    def unstarted(db, key):
        return db.execute("""SELECT 1 FROM agent_wire_audits WHERE local_aic=? AND peer_aic=? AND command_id=?
            AND NOT started AND outcome IS NULL""", key).fetchone() is not None

    def claim(self, key):
        # Before the first model call, distinguish a signed command from one already attempted.
        with self.database.connect(write=True) as db:
            return db.execute("""UPDATE agent_wire_audits SET started=TRUE WHERE local_aic=? AND peer_aic=? AND command_id=?
                AND NOT started AND NOT intent_pending AND outcome IS NULL""", key).rowcount > 0

    @staticmethod
    def track_existing(db, row):
        # A working receipt created before AMP has no stored operation or signed intent.
        db.execute("""INSERT INTO agent_wire_audits(local_aic,peer_aic,command_id,task_id,session_id,operation,intent_pending,started)
            SELECT ?,?,?,?,?,CASE WHEN command_id=? THEN 'start' ELSE 'continue' END,FALSE,TRUE
            FROM agent_wire_results WHERE local_aic=? AND peer_aic=? AND task_id=? AND session_id=?
            AND NOT EXISTS (SELECT 1 FROM agent_wire_audits a WHERE (a.local_aic,a.peer_aic,a.command_id)=(?,?,?))
            ORDER BY result_number LIMIT 1""",
            (row['local_aic'], row['peer_aic'], row['command_id'], row['task_id'], row['session_id'], row['command_id'],
             row['local_aic'], row['peer_aic'], row['task_id'], row['session_id'],
             row['local_aic'], row['peer_aic'], row['command_id']))

    def pending_entities(self):
        with self.database.connect() as db:
            return {row[0] for row in db.execute('SELECT DISTINCT local_aic FROM agent_wire_audits WHERE intent_pending OR outcome IS NOT NULL')}

    async def retry(self, instances):
        if not instances:
            return
        pending = await run_blocking(self.pending_entities)
        for aic, agent, _, _ in tuple(instances.values()):
            if aic in pending:
                try:
                    await self.flush(aic, agent.context.get(TASK_AUDIT))
                except Exception as error:
                    logging.getLogger(__name__).warning('Peer task audit pending: aic=%s error=%s', aic, type(error).__name__)

    def pending(self, aic, scope):
        with self.database.connect() as db:
            query = 'SELECT * FROM agent_wire_audits WHERE local_aic=? AND (intent_pending OR outcome IS NOT NULL)'
            params = (aic,)
            if scope:
                query += ' AND peer_aic=? AND task_id=? AND session_id=?'
                params += scope[1:]
            return [dict(row) for row in db.execute(query, params)]

    def acknowledge(self, key, phase):
        with self.database.connect(write=True) as db:
            if phase == 'intent':
                db.execute('UPDATE agent_wire_audits SET intent_pending=FALSE WHERE local_aic=? AND peer_aic=? AND command_id=?', key)
            else:
                db.execute('DELETE FROM agent_wire_audits WHERE local_aic=? AND peer_aic=? AND command_id=?', key)

    async def flush(self, aic, audit, scope=None):
        async with self.locks.setdefault(aic, asyncio.Lock()):
            rows = await run_blocking(self.pending, aic, scope)
            for row in rows:
                key = (aic, row['peer_aic'], row['command_id'])
                context = AipContext(local_aic=aic, peer_aic=row['peer_aic'], group_id=row['group_id'])
                command = dict(id=row['command_id'], taskId=row['task_id'], sessionId=row['session_id'], command=row['operation'])
                if row['intent_pending']:
                    await audit(command, context, 'intent')
                    await run_blocking(self.acknowledge, key, 'intent')
                if row['outcome'] is not None:
                    await audit(command, context, 'outcome', row['outcome'])
                    await run_blocking(self.acknowledge, key, 'outcome')
