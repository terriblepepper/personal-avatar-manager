"""PostgreSQL admission, command receipts and signed outcomes for personal mTLS."""
import asyncio
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import time
from weakref import WeakValueDictionary
from uuid import uuid4

from wit.acps.aip import AipContext
from wit_acps_task_runtime.store import encode

from avatar.core.database_access import account_database_access
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.protocols.repository import PersonalTaskRepository
from avatar.core.db import dump
from avatar.core.execution import blocking_context, finish_on_cancel, run_blocking
from avatar.protocols.tasks.guest_maintenance import expired_guest
from avatar.protocols.tasks import personal_turns as turns
from avatar.protocols.tasks.store import ManagementTaskError


TERMINAL = ('completed', 'canceled', 'failed', 'rejected')
log = logging.getLogger('uvicorn.error.' + __name__)


class PersonalDirect:
    def __init__(self, tasks):
        self.tasks = tasks
        self.locks = WeakValueDictionary()
        self.audit_locks = WeakValueDictionary()
        self.workers = {}
        self.admissions = {}
        self.stopping = set()

    def inspect(self, db, owner, command, scope, peer, fingerprint):
        aic, caller, group, session, task = scope
        rows = PersonalTaskRepository.matches(db, owner, scope, direct_peer=peer)
        if len(rows) > 1:
            raise ManagementTaskError(-32602, '请提供原任务会话标识')
        row = rows[0] if rows else None
        if row and row['peer_aic'] != caller:
            raise ManagementTaskError(-32009, '当前访客无权访问此任务')
        if not row:
            row = self.tasks.task_row(db, scope, owner)
        if row and expired_guest(row):
            raise ManagementTaskError(-32001, '访客任务已过期，请使用新任务')
        receipt = PersonalTaskRepository.direct_receipt(db, owner, aic, peer, group, command['id'])
        if receipt:
            if receipt['peer_aic'] != caller:
                raise ManagementTaskError(-32009, '当前访客无权访问此命令')
            if receipt['fingerprint'] != fingerprint:
                raise ManagementTaskError(-32602, '同一命令 ID 的内容不能改变')
        return row, json.loads(receipt['document']) if receipt else None

    def preflight(self, owner, command, scope, peer, fingerprint):
        with self.tasks.database.read(AccountScope(owner)) as db:
            row, receipt = self.inspect(db, owner, command, scope, peer, fingerprint)
            op = command['command']
            if receipt is None:
                if op == 'start':
                    days = 1 if '#guest:' in scope[1] else 30
                    if datetime.fromisoformat(command['sentAt']) < datetime.now(UTC) - timedelta(days=days):
                        raise ManagementTaskError(-32001, '任务请求已过期，请使用新任务')
                    if row:
                        raise ManagementTaskError(-32002, '任务已存在')
                elif not row:
                    raise ManagementTaskError(-32001, '当前调用者和会话中没有该任务')
            return (row['direct_skill'] if row else None), receipt

    async def execute_command(self, command, context, owner, target, principal, authorize, audit):
        if context.local_aic in self.stopping:
            raise ManagementTaskError(-32000, '分身端点正在停止')
        incoming = asyncio.Event()
        self.admissions[incoming] = context.local_aic
        try:
            if target['user_id'] != owner:
                raise ManagementTaskError(-32009, '当前账户无权执行此分身任务')
            # TLS and the principal identify the caller; admitted work belongs to the target owner.
            with account_database_access(owner):
                result = await self.admitted(command, context, owner, target, principal, authorize, audit)
            op = command['command']
            if op in ('get', 'cancel', 'complete'):
                trace = log.debug if op == 'get' else log.info
                trace('Personal AIP op=%s taskId=%.128r sessionId=%.128r peer=%.128r state=%s resultId=%.128r',
                      op, result['taskId'], result['sessionId'], context.peer_aic, result['status']['state'], result['id'])
            return result
        finally:
            self.admissions.pop(incoming, None)
            incoming.set()

    async def admitted(self, command, context, owner, target, principal, authorize, audit):
        if command.get('groupId') != context.group_id:
            raise ManagementTaskError(-32009, '任务群组与认证上下文不一致')
        scope = self.tasks.scope(command, context, principal, context.local_aic)
        fingerprint = hashlib.sha256(encode(command).encode()).hexdigest()
        key = (scope[0], context.peer_aic, scope[2])
        # Replays across different sessions share the authenticated Leader's command namespace.
        async with self.locks.setdefault(key, asyncio.Lock()):
            skill, receipt = await run_blocking(self.preflight, owner, command, scope, context.peer_aic, fingerprint)
            effective = command
            if command['command'] != 'start':
                params = command.get('commandParams') or {}
                if params.get('skillId') is not None and params['skillId'] != skill:
                    raise ManagementTaskError(-32009, '任务中途不能更换技能')
                if skill:
                    effective = {**command, 'commandParams':{**params, 'skillId':skill}}
            await authorize(effective, context)
            if receipt is not None:
                await self.flush(scope[0], audit)
                return receipt
            if command['command'] == 'get':
                action, scope, payload = await run_blocking(self.tasks._admit, command, context, owner, scope[0],
                    target, principal, principal is not None, scope, 'get', scope[3])
                result = self.tasks._after_commit(action, scope, payload, context, principal)
                if action == 'start':
                    job, progress, snapshot, _ = result
                    self.track(job, scope[0], audit)
                    result = progress.view(snapshot)
                await self.flush(scope[0], audit)
                return result
            if command['command'] in ('start', 'continue'):
                skills = self.tasks.approved_skills(target, {})
                self.tasks.question(command.get('dataItems'), skills)
            return await finish_on_cancel(self.mutate(command, context, owner, target, principal, scope, fingerprint, audit))

    async def mutate(self, command, context, owner, target, principal, scope, fingerprint, audit):
        # Match the account write lock without making concurrent admissions wait in worker threads.
        async with self.locks.setdefault(owner, asyncio.Lock()):
            async with blocking_context(self.admit(command, context, owner, target, principal, scope, fingerprint)) as result:
                action, scope, payload, receipt = result
                if action is not None:
                    await audit(command, context, 'intent', None)
        if action == 'start':
            job, *_ = self.tasks._after_commit(action, scope, payload, context, principal)
            self.track(job, scope[0], audit)
        elif action == 'cancel':
            self.tasks._after_commit(action, scope, payload, context, principal)
        await self.flush(scope[0], audit)
        return receipt

    def track(self, job, aic, audit):
        self.workers[job] = aic
        job.add_done_callback(self.workers.pop)
        # Sign the durable outcome after the business transaction, even without a subsequent poll.
        async def settled():
            try:
                await asyncio.shield(job)
            finally:
                await self.flush(aic, audit)
        watcher = asyncio.create_task(settled())
        self.workers[watcher] = aic
        watcher.add_done_callback(self.workers.pop)

    @contextmanager
    def admit(self, command, context, owner, target, principal, scope, fingerprint):
        op = command['command']
        cleanup = ExitStack()
        with self.tasks.database.write(AccountScope(owner)) as db:
            row, receipt = self.inspect(db, owner, command, scope, context.peer_aic, fingerprint)
            if receipt is not None:
                yield None, scope, None, receipt
                return
            if op == 'start' and row:
                raise ManagementTaskError(-32002, '任务已存在')
            if op != 'start' and not row:
                raise ManagementTaskError(-32001, '当前调用者和会话中没有该任务')
            if row:
                state = json.loads(row['document'])['status']['state']
                if (op == 'complete' and state != 'awaiting-completion'
                        or op == 'cancel' and state in TERMINAL
                        or op == 'continue' and state not in ('awaiting-input','awaiting-completion')):
                    raise ManagementTaskError(-32004, '当前任务状态不允许此操作')
            accepted_at = turns.now() if op == 'start' else None
            action, scope, payload = self.tasks.admit_in(db, cleanup, command, context, owner, scope[0],
                target, principal, principal is not None, scope, op, scope[3], receipt_accepted_at=accepted_at)
            if action == 'start':
                rowid, working, _, _ = payload
                receipt = {**working, 'id':uuid4().hex}
                if accepted_at is not None:
                    receipt.update(sentAt=accepted_at, status={'state':'accepted', 'stateChangedAt':accepted_at})
            else:
                rowid = row['task_number']
                receipt = payload[1] if action == 'cancel' else payload
            skill = (command.get('commandParams') or {}).get('skillId')
            PersonalTaskRepository.bind_direct(db, owner, rowid, context.peer_aic, skill)
            state = receipt['status']['state']
            PersonalTaskRepository.add_direct_receipt(db, owner, rowid, scope[0], context.peer_aic, scope[2],
                                                      command['id'], fingerprint, receipt, op, action != 'start',
                                                      None if action == 'start' else state)
            # A failed signature rolls back the task, receipt and any visitor charge.
            yield action, scope, payload, receipt
        cleanup.close()

    def pending(self, aic):
        with self.tasks.database.read(ServiceScope('Read pending direct task audit receipts')) as db:
            return PersonalTaskRepository.pending_audits(db, aic, time.time())

    def claim_audit(self, aic, row, until):
        with self.tasks.database.write(ServiceScope('Claim a direct task audit receipt')) as db:
            return PersonalTaskRepository.claim_audit(db, aic, row, until, time.time())

    def acknowledge(self, aic, row, until):
        with self.tasks.database.write(ServiceScope('Acknowledge a signed direct audit')) as db:
            PersonalTaskRepository.acknowledge_audit(db, aic, row, until)

    async def flush(self, aic, audit):
        async with self.audit_locks.setdefault(aic, asyncio.Lock()):
            try:
                for row in await run_blocking(self.pending, aic):
                    until = time.time() + 60
                    if not await run_blocking(self.claim_audit, aic, row, until):
                        continue
                    context = AipContext(aic,row['peer_aic'],row['group_id'] or None)
                    command = {'id':row['command_id'], 'command':row['operation'], 'senderId':row['peer_aic'],
                               'taskId':row['task_id'], 'sessionId':row['session_id']}
                    await audit(command,context,'outcome',row['outcome'])
                    await run_blocking(self.acknowledge, aic, row, until)
            except Exception as exc:
                log.warning('个人任务结果审计待重试（%s）', type(exc).__name__)

    async def stop(self, aic):
        self.stopping.add(aic)
        admissions = [job for job, local in tuple(self.admissions.items()) if local == aic]
        await asyncio.gather(*(admitted.wait() for admitted in admissions))
        jobs = [job for job, local in tuple(self.workers.items()) if local == aic]
        for job in jobs:
            if job in self.tasks.running:
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


def prune_direct(database, execution, batch_size=100):
    cutoff = (datetime.now(UTC)-timedelta(days=30)).isoformat()
    with database.write(ServiceScope('Expire and prune direct tasks')) as db:
        for row in PersonalTaskRepository.expiring_direct(db, time.time(), batch_size):
            document = json.loads(row['document'])
            if row['state'] == 'working':
                turns.interrupt_in(execution, db,row,document)
            else:
                turns.close_in(execution, db,row,document,'failed',reason='confirmation_timeout')
        PersonalTaskRepository.prune_direct(db, cutoff, batch_size)
