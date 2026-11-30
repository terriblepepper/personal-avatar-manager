"""Persist management receipts and run optional model turns outside database transactions."""
import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from weakref import WeakValueDictionary

from avatar.core.db import dump, now
from avatar.core.execution import finish_on_cancel, run_blocking

log = logging.getLogger(__name__)
WORK_TIMEOUT = 120
CONFIRM_TIMEOUT = 300
KEY = 'local_aic=? AND peer_aic=? AND group_id=? AND session_key=? AND task_id=?'


class ManagementTaskError(ValueError):
    """An error with a fixed description safe to return to a protocol peer."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def initialize_system_tasks(db):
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


def wire(document):
    return {key: value for key, value in document.items() if key != '_history'}


def set_status(document, state, message=None):
    stamp = now()
    document.update(id=uuid.uuid4().hex, sentAt=stamp, status={'state': state, 'stateChangedAt': stamp})
    if message:
        document['status']['dataItems'] = [{'type': 'text', 'text': message}]


def set_answer(document, prompt, data):
    text = data['text']
    if data.get('links'):
        text += '\n' + '\n'.join(f'{label}：{url}' for label, url in data['links'].items())
    document['products'] = [{'id': uuid.uuid4().hex, 'dataItems': [
        {'type': 'text', 'text': text}, {'type': 'data', 'data': data}]}]
    # Retain a small, scoped context and no provider configuration or credentials.
    question = prompt if isinstance(prompt, str) else prompt.query or prompt.skillId
    document['_history'] = (document.get('_history', []) + [
        {'role': 'user', 'content': question}, {'role': 'assistant', 'content': data['text'][:1500]},
    ])[-6:]
    set_status(document, 'awaiting-completion')


def command_owners(db, scope, session_key, session_id, command_id):
    return db.execute('''SELECT t.task_id,t.session_key,t.command_id FROM system_management_tasks AS t
        WHERE t.local_aic=? AND t.peer_aic=? AND t.group_id=? AND (t.session_key=? OR t.session_id=?)
        AND (t.command_id=? OR EXISTS (SELECT 1 FROM system_management_continuations AS c
            WHERE c.local_aic=t.local_aic AND c.peer_aic=t.peer_aic AND c.group_id=t.group_id
            AND c.session_key=t.session_key AND c.task_id=t.task_id AND c.command_id=?))''',
        (*scope, session_key, session_id, command_id, command_id)).fetchall()


@dataclass
class PendingTurn:
    key: tuple
    document: dict
    prompt: object
    config: dict
    deadline: float


class SystemTaskStore:
    """Isolate tasks by the authenticated local entity, peer, group and session."""

    def __init__(self, database):
        self.database = database
        self.workers = {}
        self.admissions = set()
        self.locks = WeakValueDictionary()
        self.limit = asyncio.Semaphore(8)
        self.closing = False

    def initialize(self):
        with self.database.connect(write=True) as db:
            initialize_system_tasks(db)

    def handle(self, command, context, management):
        """Process deterministic replies synchronously for local callers."""
        result, _, _ = self._transition(command, context, management, allow_model=False)
        return result

    async def dispatch(self, command, context, management):
        # Drain the admission transaction and attach its worker even on peer disconnect.
        return await finish_on_cancel(self._dispatch(command, context, management))

    async def _dispatch(self, command, context, management):
        admission = asyncio.current_task()
        self.admissions.add(admission)
        key = (context.local_aic, context.peer_aic, context.group_id or '', command.get('taskId'))
        lock = self.locks.setdefault(key, asyncio.Lock())
        try:
            # An assigned session ID and an omitted session ID can address the same task.
            async with lock:
                if self.closing:
                    raise ManagementTaskError(-32009, '系统管理服务正在关闭')
                result, pending, stopped = await run_blocking(self._transition, command, context, management)
                if stopped and (active := self.workers.get(stopped)) is not None:
                    active[0].cancel()
                if pending:
                    worker = asyncio.create_task(self._run(pending, management), name='system-aip-management-turn')
                    self.workers[pending.document['id']] = worker, pending
                    worker.add_done_callback(lambda done: self._worker_done(pending.document['id'], done))
                return result
        finally:
            self.admissions.discard(admission)

    async def close(self):
        self.closing = True
        await asyncio.gather(*self.admissions, return_exceptions=True)
        workers = tuple(self.workers.values())
        for worker, _ in workers:
            worker.cancel()
        await asyncio.gather(*(worker for worker, _ in workers), return_exceptions=True)
        for _, pending in workers:
            await run_blocking(self._finish, pending, failed='平台服务已关闭，请重新发起任务')

    def _worker_done(self, receipt, worker):
        self.workers.pop(receipt, None)
        if not worker.cancelled() and (error := worker.exception()) is not None:
            log.error('系统 AIP 后台任务未能保存回执（%s）', type(error).__name__)

    async def _run(self, pending, management):
        try:
            async with asyncio.timeout(max(0, pending.deadline - time.time())):
                async with self.limit:
                    data = await management.answer(pending.prompt, pending.config, pending.document.get('_history', []))
        except Exception as error:
            log.warning('系统 AIP 后台任务失败（%s）', type(error).__name__)
            await run_blocking(self._finish, pending, failed='本轮未能生成回复，请重新发起任务')
        else:
            await run_blocking(self._finish, pending, data=data)

    def _finish(self, pending, *, data=None, failed=None):
        with self.database.connect(write=True) as db:
            row = db.execute(f'SELECT document,deadline FROM system_management_tasks WHERE {KEY}', pending.key).fetchone()
            if not row:
                return
            document = json.loads(row['document'])
            if document['id'] != pending.document['id'] or document['status']['state'] != 'working':
                return
            deadline = None
            if failed or row['deadline'] <= time.time():
                set_status(document, 'failed', failed or '等待平台回复超时')
            else:
                set_answer(document, pending.prompt, data)
                deadline = time.time() + CONFIRM_TIMEOUT
            self._save(db, pending.key, document, deadline)

    @staticmethod
    def _save(db, key, document, deadline):
        db.execute(f'UPDATE system_management_tasks SET document=?,deadline=? WHERE {KEY}',
                   (dump(document), deadline, *key))

    def _transition(self, command, context, management, *, allow_model=True):
        operation, task_id = command.get('command'), command.get('taskId')
        if operation not in ('start', 'continue', 'get', 'complete', 'cancel') or not task_id:
            raise ManagementTaskError(-32602, '仅支持带 taskId 的 start/continue/get/complete/cancel')
        scope = (context.local_aic, context.peer_aic, context.group_id or '')
        session = command.get('sessionId') or ''
        with self.database.connect(write=True) as db:
            rows = db.execute('''SELECT session_key,document,deadline FROM system_management_tasks
                WHERE local_aic=? AND peer_aic=? AND group_id=? AND task_id=? AND (session_key=? OR session_id=?)''',
                              (*scope, task_id, session, session)).fetchall()
            if len(rows) > 1:
                raise ManagementTaskError(-32602, '任务会话不明确，请指定原 sessionId')
            if rows:
                return self._existing(db, scope, task_id, rows[0], command, management, allow_model)
            if operation != 'start':
                raise ManagementTaskError(-32001, '当前调用者及会话中没有该任务')
            if command_owners(db, scope, session, session, command['id']):
                raise ManagementTaskError(-32602, '命令 id 已用于其他任务，请沿用原 taskId 重试')
            key = (*scope, session, task_id)
            document = {'type': 'task-result', 'senderRole': 'partner', 'senderId': context.local_aic,
                        'mentions': [context.peer_aic], 'taskId': task_id,
                        'sessionId': session or uuid.uuid4().hex, 'products': []}
            if context.group_id:
                document['groupId'] = context.group_id
            try:
                prompt = management.prompt(command.get('dataItems'))
            except ValueError as error:
                set_status(document, 'rejected', str(error))
                deadline, pending = None, None
            else:
                deadline, pending = self._prepare(db, management, allow_model, key, document, prompt)
            db.execute('INSERT INTO system_management_tasks VALUES(?,?,?,?,?,?,?,?,?)',
                       (*scope, session, document['sessionId'], task_id, command['id'], dump(document), deadline))
            return wire(document), pending, None

    def _existing(self, db, scope, task_id, row, command, management, allow_model):
        operation = command['command']
        key = (*scope, row['session_key'], task_id)
        document = json.loads(row['document'])
        state = document['status']['state']
        stopped = None
        if state in ('working', 'awaiting-completion'):
            expired = row['deadline'] is None or row['deadline'] <= time.time()
            closed = ('failed' if expired else 'canceled' if operation == 'cancel' else
                      'completed' if operation == 'complete' and state == 'awaiting-completion' else None)
            if closed:
                message = ('等待平台回复超时' if state == 'working' else '等待 Leader 确认超时') if expired else None
                stopped = document['id'] if state == 'working' else None
                set_status(document, closed, message)
                self._save(db, key, document, None)
                return wire(document), None, stopped
        if operation != 'continue' or state not in ('working', 'awaiting-completion'):
            return wire(document), None, stopped
        command_id = command['id']
        owners = command_owners(db, scope, row['session_key'], document['sessionId'], command_id)
        if owners:
            prior = owners[0]
            if (len(owners) == 1 and prior['task_id'] == task_id and prior['session_key'] == row['session_key']
                    and prior['command_id'] != command_id):
                return wire(document), None, stopped
            raise ManagementTaskError(-32602, '命令 id 已使用，请为每轮使用新 id')
        if state != 'awaiting-completion':
            raise ManagementTaskError(-32009, '仅可继续尚未确认的任务')
        try:
            prompt = management.prompt(command.get('dataItems'))
        except ValueError as error:
            raise ManagementTaskError(-32602, str(error)) from None
        deadline, pending = self._prepare(db, management, allow_model, key, document, prompt)
        self._save(db, key, document, deadline)
        db.execute('INSERT INTO system_management_continuations VALUES(?,?,?,?,?,?)', (*key, command_id))
        return wire(document), pending, stopped

    @staticmethod
    def _prepare(db, management, allow_model, key, document, prompt):
        if allow_model and (config := management.model(db)):
            deadline = time.time() + WORK_TIMEOUT
            set_status(document, 'working', '正在处理本轮平台服务请求')
            document['products'] = []
            return deadline, PendingTurn(key, document, prompt, config, deadline)
        set_answer(document, prompt, management.execute(management.rule(prompt), db=db))
        return time.time() + CONFIRM_TIMEOUT, None
