"""PostgreSQL task state, exact command receipts and AMP outcomes for the system AIP."""
import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import logging
import time
from uuid import uuid4

import psycopg
from wit.acps.aip import AipContext
from wit.acps.aip.direct import DirectRpcError

from avatar.core.db import dump, now
from avatar.core.execution import finish_on_cancel, run_blocking
from avatar.core.postgres import Connection, WRITE_LOCK, lock_schema_transaction

log = logging.getLogger(__name__)
KEY = 'local_aic=? AND peer_aic=? AND group_id=? AND session_key=? AND task_id=?'
COMMAND_KEY = 'local_aic=? AND peer_aic=? AND group_id=? AND command_id=?'
TERMINAL = {'failed', 'rejected', 'completed', 'canceled'}


class ManagementTaskError(ValueError):
    """An error with a fixed description safe to return to a protocol peer."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def initialize_system_tasks(db):
    migrated = db.execute("SELECT to_regclass('avatar_system_write_system_management_tasks') IS NOT NULL").fetchone()[0]
    if not migrated:
        db.execute("""CREATE TABLE IF NOT EXISTS system_management_tasks(
            local_aic TEXT NOT NULL, peer_aic TEXT NOT NULL, group_id TEXT NOT NULL,
            session_key TEXT NOT NULL, session_id TEXT NOT NULL, task_id TEXT NOT NULL,
            command_id TEXT NOT NULL, document TEXT NOT NULL, deadline DOUBLE PRECISION,
            PRIMARY KEY(local_aic,peer_aic,group_id,session_key,task_id),
            UNIQUE(local_aic,peer_aic,group_id,session_key,command_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS system_management_continuations(
            local_aic TEXT NOT NULL, peer_aic TEXT NOT NULL, group_id TEXT NOT NULL,
            session_key TEXT NOT NULL, task_id TEXT NOT NULL, command_id TEXT NOT NULL,
            PRIMARY KEY(local_aic,peer_aic,group_id,session_key,command_id),
            FOREIGN KEY(local_aic,peer_aic,group_id,session_key,task_id)
                REFERENCES system_management_tasks ON DELETE CASCADE)""")
        db.execute("ALTER TABLE system_management_tasks ADD COLUMN IF NOT EXISTS finished_at TIMESTAMPTZ")
    # Older WIT imports kept the original command history but omitted its skill lock.
    db.execute("""UPDATE system_management_tasks SET document=jsonb_set(document::jsonb, '{_skill}',
        document::jsonb#>'{commandHistory,0,commandParams,skillId}')::text
        WHERE document::jsonb->'_skill' IS NULL AND document::jsonb#>>'{commandHistory,0,command}'='start'
        AND jsonb_typeof(document::jsonb#>'{commandHistory,0,commandParams,skillId}')='string'""")
    db.execute("""UPDATE system_management_tasks
        SET finished_at=COALESCE((document::jsonb->'status'->>'stateChangedAt')::timestamptz,CURRENT_TIMESTAMP)
        WHERE finished_at IS NULL AND document::jsonb->'status'->>'state' IN ('completed','canceled','failed','rejected')""")
    if migrated:
        return
    db.execute("""CREATE INDEX IF NOT EXISTS system_management_expiry ON system_management_tasks(local_aic,finished_at)
        WHERE finished_at IS NOT NULL""")
    db.execute("""CREATE TABLE IF NOT EXISTS system_management_receipts(
        local_aic TEXT NOT NULL,peer_aic TEXT NOT NULL,group_id TEXT NOT NULL,command_id TEXT NOT NULL,
        session_key TEXT NOT NULL,task_id TEXT NOT NULL,operation TEXT NOT NULL,wire TEXT,response TEXT,
        pending_outcome TEXT,PRIMARY KEY(local_aic,peer_aic,group_id,command_id),
        FOREIGN KEY(local_aic,peer_aic,group_id,session_key,task_id)
        REFERENCES system_management_tasks ON DELETE CASCADE)""")
    db.execute("""CREATE INDEX IF NOT EXISTS system_management_receipt_task
        ON system_management_receipts(local_aic,peer_aic,group_id,session_key,task_id)""")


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


def save(db, key, document, deadline=None, *, active=None):
    finished = document['sentAt'] if document['status']['state'] in TERMINAL else None
    condition = KEY
    values = (dump(document), deadline, finished, *key)
    if active is not None:
        condition += " AND document::jsonb->>'_active'=? AND document::jsonb#>>'{status,state}' IN ('accepted','working')"
        values += (active,)
    return db.execute(f'UPDATE system_management_tasks SET document=?,deadline=?,finished_at=? WHERE {condition}',
                      values).rowcount == 1


class SystemTaskStore:
    def __init__(self, management, aic, audit, authorization):
        self.service, self.database = management, management.database
        self.aic, self.audit, self.authorization = aic, audit, authorization
        self.lock = asyncio.Lock()
        self.workers = {}
        self.owner = self.maintenance = None
        self.closed = False

    def _acquire(self):
        # A second listener must not recover the first listener's live workers.
        pool = getattr(self.database, 'service_pool', None) or self.database.pool
        owner = psycopg.connect(pool.conninfo, autocommit=True)
        try:
            locked = owner.execute("SELECT pg_try_advisory_lock(hashtextextended(current_schema() || %s,0))",
                                   ('/system-management/' + self.aic,)).fetchone()[0]
            if not locked:
                raise RuntimeError('该系统身份的任务管理器已运行')
        except BaseException:
            owner.close()
            raise
        self.owner = owner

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

    @contextmanager
    def _transaction(self, *, write=False):
        # Loss of the session lock must also fence every write by this owner.
        with self.owner.transaction():
            if write:
                lock_schema_transaction(self.owner, WRITE_LOCK)
            yield Connection(self.owner, self.database.metadata, self.database.compile_static)

    def _lookup(self, scope, session, task_id, command_id):
        with self._transaction() as db:
            receipt = db.execute(f'SELECT wire,response FROM system_management_receipts WHERE {COMMAND_KEY}',
                                 (*scope, command_id)).fetchone()
            rows = db.execute("""SELECT session_key, document, deadline FROM system_management_tasks
                WHERE local_aic=? AND peer_aic=? AND group_id=? AND task_id=? AND (session_key=? OR session_id=?)""",
                (*scope, task_id, session, session)).fetchall()
            if len(rows) > 1:
                raise fault(-32602, '请明确指定原任务会话')
            row = rows[0] if rows else None
            legacy = not receipt and db.execute(f"""SELECT 1 FROM system_management_tasks WHERE {COMMAND_KEY}
                UNION ALL SELECT 1 FROM system_management_continuations WHERE {COMMAND_KEY} LIMIT 1""",
                (*scope, command_id, *scope, command_id)).fetchone()
            return receipt, row, legacy

    def _admit(self, key, document, command, previous_active):
        action = command['command']
        state = document['status']['state']
        result = snapshot(document, command)
        deadline = time.time() + 120 if state in ('accepted', 'working') else None
        with self._transaction(write=True) as db:
            if action == 'start':
                db.execute("""INSERT INTO system_management_tasks(local_aic,peer_aic,group_id,session_key,task_id,
                    session_id,command_id,document,deadline) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (*key, document['sessionId'], command['id'], dump(document), deadline))
            else:
                save(db, key, document, deadline)
                if action == 'continue':
                    db.execute("""INSERT INTO system_management_continuations(local_aic,peer_aic,group_id,
                        session_key,task_id,command_id) VALUES(?,?,?,?,?,?)""", (*key, command['id']))
            db.execute("""INSERT INTO system_management_receipts(local_aic,peer_aic,group_id,session_key,
                task_id,command_id,operation,wire,response,pending_outcome) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (*key, command['id'], action, command_wire(command), dump(result), state if state in TERMINAL else None))
            if previous_active:
                db.execute(f"UPDATE system_management_receipts SET pending_outcome='canceled' WHERE {COMMAND_KEY}",
                           (*key[:3], previous_active))
        return result

    def _write_turn(self, key, document, outcome=None):
        state = document['status']['state']
        deadline = time.time() + 300 if state == 'awaiting-completion' else time.time() + 120 if state == 'working' else None
        with self._transaction(write=True) as db:
            if not save(db, key, document, deadline, active=document['_active']):
                return False
            if outcome:
                db.execute(f'UPDATE system_management_receipts SET pending_outcome=? WHERE {COMMAND_KEY}',
                           (outcome, *key[:3], document['_active']))
        return True

    def _pending(self, key=None):
        with self._transaction() as db:
            condition = KEY if key else 'local_aic=?'
            return [dict(row) for row in db.execute(f"""SELECT * FROM system_management_receipts
                WHERE {condition} AND pending_outcome IS NOT NULL ORDER BY command_id""", key or (self.aic,))]

    def _acknowledge(self, row):
        with self._transaction(write=True) as db:
            db.execute(f'UPDATE system_management_receipts SET pending_outcome=NULL WHERE {COMMAND_KEY} AND pending_outcome=?',
                       (row['local_aic'], row['peer_aic'], row['group_id'], row['command_id'], row['pending_outcome']))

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
            rows = db.execute("""SELECT * FROM system_management_tasks WHERE local_aic=? AND finished_at IS NULL
                AND (deadline<=? OR (?=1 AND document::jsonb->'status'->>'state' IN ('accepted','working')))""",
                (self.aic, time.time(), restart)).fetchall()
            for row in rows:
                document = json.loads(row['document'])
                key = tuple(row[col] for col in ('local_aic', 'peer_aic', 'group_id', 'session_key', 'task_id'))
                if key in self.workers:
                    continue
                state = document['status']['state']
                if state in TERMINAL:
                    continue
                if db.execute(f'SELECT 1 FROM system_management_receipts WHERE {KEY} AND pending_outcome IS NOT NULL',
                              key).fetchone():
                    continue
                reason = '平台服务已中断，请重新发起任务' if state in ('accepted', 'working') else '等待 Leader 确认超时'
                set_status(document, 'failed', reason)
                save(db, key, document)
                outcome = 'interrupted' if state in ('accepted', 'working') else 'failed'
                if active := document.get('_active'):
                    db.execute(f'UPDATE system_management_receipts SET pending_outcome=? WHERE {COMMAND_KEY}',
                               (outcome, *key[:3], active))
                else:
                    # Legacy rows retain the start ID only, which could recur in another session.
                    original = {'id': row['command_id'], 'command': 'start', 'taskId': row['task_id'],
                                'sessionId': row['session_id']}
                    db.execute("""INSERT INTO system_management_receipts(local_aic,peer_aic,group_id,session_key,
                        task_id,command_id,operation,wire,pending_outcome) VALUES(?,?,?,?,?,?,'start',?,?)""",
                        (*key, uuid4().hex, command_wire(original), outcome))
            db.execute("""DELETE FROM system_management_tasks t WHERE local_aic=?
                AND finished_at < CURRENT_TIMESTAMP-INTERVAL '30 days'
                AND NOT EXISTS(SELECT 1 FROM system_management_receipts r WHERE r.local_aic=t.local_aic
                    AND r.peer_aic=t.peer_aic AND r.group_id=t.group_id AND r.session_key=t.session_key
                    AND r.task_id=t.task_id AND r.pending_outcome IS NOT NULL)""", (self.aic,))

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
