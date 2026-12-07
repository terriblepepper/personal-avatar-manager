"""补签与分身协议回执一起提交的审计事件，队列仅保存协议标识和状态。"""
import asyncio
import logging
from weakref import WeakValueDictionary

from wit.acps.aip.base import AipContext
from wit_acps_task_runtime import TASK_AUDIT

from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.execution import run_blocking
from avatar.protocols.repository import WireRepository


class PeerAudit:
    def __init__(self, database):
        self.database = database
        self.locks = WeakValueDictionary()

    enqueue = staticmethod(WireRepository.enqueue_audit)
    unstarted = staticmethod(WireRepository.unstarted_audit)
    track_existing = staticmethod(WireRepository.track_legacy_audit)

    def claim(self, owner, key):
        # Before the first model call, distinguish a signed command from one already attempted.
        with self.database.write(AccountScope(owner)) as db:
            return WireRepository.claim_audit(db, owner, key)

    def pending_entities(self):
        with self.database.read(ServiceScope('Find identities with pending signed task audits')) as db:
            return WireRepository.pending_entities(db)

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
        with self.database.read(ServiceScope('Read pending signed peer task audits')) as db:
            return WireRepository.pending_peer_audits(db, aic, scope)

    def acknowledge(self, owner, key, phase):
        with self.database.write(ServiceScope('Acknowledge a sent peer task audit')) as db:
            WireRepository.acknowledge_peer_audit(db, owner, key, phase)

    async def flush(self, aic, audit, scope=None):
        async with self.locks.setdefault(aic, asyncio.Lock()):
            rows = await run_blocking(self.pending, aic, scope)
            for row in rows:
                key = (aic, row['peer_aic'], row['command_id'])
                context = AipContext(local_aic=aic, peer_aic=row['peer_aic'], group_id=row['group_id'])
                command = dict(id=row['command_id'], taskId=row['task_id'], sessionId=row['session_id'], command=row['operation'])
                if row['intent_pending']:
                    await audit(command, context, 'intent')
                    await run_blocking(self.acknowledge, row['user_id'], key, 'intent')
                if row['outcome'] is not None:
                    await audit(command, context, 'outcome', row['outcome'])
                    await run_blocking(self.acknowledge, row['user_id'], key, 'outcome')
