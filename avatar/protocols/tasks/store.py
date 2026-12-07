"""PostgreSQL task state, exact command receipts and AMP outcomes for the system AIP."""
import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
import time
from uuid import uuid4

from wit.acps.aip import AipContext
from wit.acps.aip.direct import DirectRpcError

from avatar.core.db import dump, now
from avatar.core.execution import finish_on_cancel, run_blocking

log = logging.getLogger(__name__)
TERMINAL = {'failed', 'rejected', 'completed', 'canceled'}


class ManagementTaskError(ValueError):
    """An error with a fixed description safe to return to a protocol peer."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def fault(code, message):
    return DirectRpcError({'code': code, 'message': message})


def command_wire(command):
    return json.dumps(command, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def set_status(document, state, message=None):
    stamp = now()
    status = {'state': state, 'stateChangedAt': stamp}
    if message:
        status['dataItems'] = [{'type': 'text', 'text': message}]
    document.update(id=uuid4().hex, sentAt=stamp, status=status)
    document.setdefault('statusHistory', []).append(status)


def snapshot(document, command):
    options = command.get('commandParams') or {}
    omit = {'statusHistory', 'commandHistory'}
    if options.get('includeStatusHistory'):
        omit.remove('statusHistory')
    if options.get('includeCommandHistory'):
        omit.remove('commandHistory')
    return {k: v for k, v in document.items() if not k.startswith('_') and k not in omit}


def set_answer(document, prompt, data):
    text = data['text']
    if data.get('links'):
        text += '\n' + '\n'.join(f'{label}：{url}' for label, url in data['links'].items())
    document['products'] = [{'id': uuid4().hex, 'dataItems': [
        {'type': 'text', 'text': text}, {'type': 'data', 'data': data}]}]
    question = prompt if isinstance(prompt, str) else prompt.query or prompt.skillId
    document['_history'] = (document.get('_history', []) + [
        {'role': 'user', 'content': question}, {'role': 'assistant', 'content': data['text'][:1500]},
    ])[-6:]
    set_status(document, 'awaiting-completion')


class SystemTaskStore:
    def __init__(self, management, aic, audit, authorization, *, repository):
        self.service, self.repository = management, repository
        self.aic, self.audit, self.authorization = aic, audit, authorization
        self.lock = asyncio.Lock()
        self.workers = {}
        self.owner = self.maintenance = None
        self.closed = False

    def _acquire(self):
        self.owner = self.repository.acquire()

    async def open(self):
        try:
            await run_blocking(self._acquire)
            await self.maintain(restart=True)
            self.maintenance = asyncio.create_task(self._maintain_loop(), name='system-task-maintenance')
        except BaseException:
            if self.owner is not None:
                await run_blocking(self.owner.close)
                self.owner = None
            raise

    async def _maintain_loop(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.maintain()
            except Exception as error:
                log.warning('系统任务维护待重试（%s）', type(error).__name__)

    def _transaction(self, *, write=False):
        return self.repository.transaction(self.owner, write=write)

    def _lookup(self, scope, session, task_id, command_id):
        with self._transaction() as db:
            receipt, rows, legacy = self.repository.lookup(db, scope, session, task_id, command_id)
        if len(rows) > 1:
            raise fault(-32602, '请明确指定原任务会话')
        return receipt, rows[0] if rows else None, legacy

    def _admit(self, key, document, command, previous_active):
        action = command['command']
        state = document['status']['state']
        result = snapshot(document, command)
        deadline = time.time() + 120 if state in ('accepted', 'working') else None
        with self._transaction(write=True) as db:
            if action == 'start':
                self.repository.insert_task(db, key, document, command['id'], deadline)
            else:
                self.repository.save_task(db, key, document, deadline)
                if action == 'continue':
                    self.repository.add_continuation(db, key, command['id'])
            self.repository.add_receipt(db, key, command['id'], action, command_wire(command), dump(result),
                                        state if state in TERMINAL else None)
            if previous_active:
                self.repository.set_outcome(db, 'canceled', key[:3], previous_active)
        return result

    def _write_turn(self, key, document, outcome=None):
        state = document['status']['state']
        deadline = time.time() + 300 if state == 'awaiting-completion' else time.time() + 120 if state == 'working' else None
        with self._transaction(write=True) as db:
            if not self.repository.save_task(db, key, document, deadline, active=document['_active']):
                return False
            if outcome:
                self.repository.set_outcome(db, outcome, key[:3], document['_active'])
        return True

    def _pending(self, key=None):
        with self._transaction() as db:
            return self.repository.pending(db, key)

    def _acknowledge(self, row):
        with self._transaction(write=True) as db:
            self.repository.acknowledge(db, row)

    async def _flush(self, key=None):
        for row in await run_blocking(self._pending, key):
            context = AipContext(row['local_aic'], row['peer_aic'], row['group_id'] or None)
            command = json.loads(row['wire']) if row['wire'] else {
                'id': row['command_id'], 'taskId': row['task_id'], 'command': row['operation']}
            await self.audit(command, context, 'outcome', row['pending_outcome'])
            await run_blocking(self._acknowledge, row)

    async def execute(self, command, context):
        async with self.lock:
            if self.closed:
                raise fault(-32000, '系统管理服务正在关闭')
            try:
                return await finish_on_cancel(self._execute(command, context))
            except DirectRpcError:
                await self.audit(command, context, 'rejected', 'rejected')
                raise

    async def _execute(self, command, context):
        action = command.get('command')
        if context.local_aic != self.aic or command.get('senderId') != context.peer_aic or command.get('groupId') != context.group_id:
            raise fault(-32009, '任务身份或组与已认证连接不一致')
        if action not in ('start', 'continue', 'get', 'complete', 'cancel') or not command.get('taskId'):
            raise fault(-32602, '仅支持带 taskId 的 start/continue/get/complete/cancel')
        scope = (self.aic, context.peer_aic, context.group_id or '')
        session = command.get('sessionId') or ''
        receipt, row, legacy = await run_blocking(self._lookup, scope, session, command['taskId'], command['id'])
        document = json.loads(row['document']) if row else None
        key = (*scope, row['session_key'] if row else session, command['taskId'])
        if receipt and (receipt['wire'] != command_wire(command) or not receipt['response']):
            raise fault(-32602, '命令 ID 已用于其他载荷')
        effective = command
        if document and action != 'start':
            original = document.get('_skill')
            if '_skill' not in document:
                first = next(iter(document.get('commandHistory', ())), {})
                if first.get('command') == 'start':
                    original = (first.get('commandParams') or {}).get('skillId')
            supplied = (command.get('commandParams') or {}).get('skillId')
            if supplied is not None and supplied != original:
                raise fault(-32009, '不可修改原任务技能')
            if original:
                effective = {**command, 'commandParams': {**(command.get('commandParams') or {}), 'skillId': original}}
        await self.authorization(effective, context)
        if receipt:
            await self._flush(key)
            return json.loads(receipt['response'])
        if legacy:
            raise fault(-32602, '旧命令没有可核验的原始载荷，请用新命令 ID 查询或继续')
        if document:
            await self._flush(key)
            if row['deadline'] is not None and row['deadline'] <= time.time() and key not in self.workers:
                await run_blocking(self._recover, False)
                await self._flush(key)
                _, row, _ = await run_blocking(self._lookup, scope, session, command['taskId'], command['id'])
                document = json.loads(row['document']) if row else None
        if action == 'get':
            if not document:
                raise fault(-32001, '当前调用者和会话中没有该任务')
            return snapshot(document, command)
        if action == 'start':
            if document:
                raise fault(-32002, '任务已存在')
            if datetime.fromisoformat(command['sentAt']) < datetime.now(UTC) - timedelta(days=30):
                raise fault(-32001, '任务请求已过期，请使用新任务')
            document = {'type': 'task-result', 'senderRole': 'partner', 'senderId': self.aic, 'mentions': [context.peer_aic],
                        'taskId': command['taskId'], 'sessionId': session or uuid4().hex, 'products': [],
                        '_skill': (command.get('commandParams') or {}).get('skillId')}
            if context.group_id:
                document['groupId'] = context.group_id
            state = 'accepted'
        else:
            if not document:
                raise fault(-32001, '当前调用者和会话中没有该任务')
            current = document['status']['state']
            if action == 'continue' and current == 'awaiting-completion':
                try:
                    self.service.prompt(command.get('dataItems'))
                except ValueError as error:
                    raise fault(-32602, str(error)) from None
                state = 'working'
            elif action == 'complete' and current == 'awaiting-completion':
                state = 'completed'
            elif action == 'cancel' and current not in TERMINAL:
                state = 'canceled'
            else:
                raise fault(-32004, '当前任务状态不允许该操作')
        if action in ('start', 'continue') and len(self.workers) >= 8:
            raise fault(-32000, '系统任务并发已满')
        await self.audit(command, context, 'intent')
        stopped = document.get('_active') if action == 'cancel' and current in ('accepted', 'working') else None
        document.setdefault('commandHistory', []).append(command)
        set_status(document, state)
        if state in ('accepted', 'working'):
            document['_active'] = command['id']
        result = await run_blocking(self._admit, key, document, command, stopped)
        if state in ('accepted', 'working'):
            worker = asyncio.create_task(self._run(key, document, command), name='system-aip-management-turn')
            self.workers[key] = worker
            worker.add_done_callback(lambda done: self._release(key, done))
        else:
            if stopped and (active := self.workers.get(key)) is not None:
                active.cancel()
            await self._flush(key)
        return result

    def _release(self, key, worker):
        if self.workers.get(key) is worker:
            self.workers.pop(key)

    async def _run(self, key, document, command):
        try:
            if document['status']['state'] == 'accepted':
                async with self.lock:
                    set_status(document, 'working')
                    if not await run_blocking(self._write_turn, key, document):
                        return
            try:
                prompt = self.service.prompt(command.get('dataItems'))
            except ValueError as error:
                set_status(document, 'rejected', str(error))
            else:
                try:
                    async with asyncio.timeout(120):
                        config = await run_blocking(self.service.model)
                        if config:
                            data = await self.service.answer(prompt, config, document.get('_history', []))
                        else:
                            data = await run_blocking(self.service.execute, self.service.rule(prompt))
                    set_answer(document, prompt, data)
                except Exception as error:
                    log.warning('系统管理任务执行失败（%s）', type(error).__name__)
                    set_status(document, 'failed', '本轮未能生成回复，请重新发起任务')
            async with self.lock:
                if await run_blocking(self._write_turn, key, document, document['status']['state']):
                    await self._flush(key)
        except Exception as error:
            log.error('系统任务持久化或审计待核验（%s）', type(error).__name__)

    def _recover(self, restart):
        with self._transaction(write=True) as db:
            rows = self.repository.recoverable(db, time.time(), restart)
            for row in rows:
                document = json.loads(row['document'])
                key = tuple(row[col] for col in ('local_aic', 'peer_aic', 'group_id', 'session_key', 'task_id'))
                if key in self.workers:
                    continue
                state = document['status']['state']
                if state in TERMINAL:
                    continue
                if self.repository.has_unacknowledged(db, key):
                    continue
                reason = '平台服务已中断，请重新发起任务' if state in ('accepted', 'working') else '等待 Leader 确认超时'
                set_status(document, 'failed', reason)
                self.repository.save_task(db, key, document)
                outcome = 'interrupted' if state in ('accepted', 'working') else 'failed'
                if active := document.get('_active'):
                    self.repository.set_outcome(db, outcome, key[:3], active)
                else:
                    # Legacy rows retain the start ID only, which could recur in another session.
                    original = {'id': row['command_id'], 'command': 'start', 'taskId': row['task_id'],
                                'sessionId': row['session_id']}
                    self.repository.add_receipt(db, key, uuid4().hex, 'start', command_wire(original), None, outcome)
            self.repository.prune(db)

    async def maintain(self, *, restart=False):
        async with self.lock:
            await run_blocking(self._recover, restart)
            await self._flush()

    async def close(self):
        self.closed = True
        if self.maintenance:
            self.maintenance.cancel()
            await asyncio.gather(self.maintenance, return_exceptions=True)
        if self.owner is None:
            return
        try:
            async with self.lock:
                workers = list(self.workers.values())
                for task in workers:
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self.workers.clear()
            try:
                await self.maintain(restart=True)
            except Exception as error:
                log.warning('系统中断回执待下次启动重试（%s）', type(error).__name__)
        finally:
            await run_blocking(self.owner.close)
            self.owner = None
