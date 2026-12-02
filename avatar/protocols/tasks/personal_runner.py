"""Personal mTLS task execution through the official WIT state machine."""
import asyncio
import logging
from contextvars import ContextVar
from threading import Event
import time
from uuid import uuid4
from weakref import WeakValueDictionary

from wit.components import WitComponent
from wit.acps.aip.direct import DirectRpcError
from wit_acps_task_runtime import TASK_RUNNER, TaskReply
from wit_acps_task_runtime.runtime import TERMINAL, task_key

from avatar.conversation.loop.runtime import prepare_checkpoint, resume_safe
from avatar.conversation.loop.store import RunConflict
from avatar.core.execution import execution_guard, run_blocking
from avatar.protocols.tasks import personal_turns as turns
from avatar.protocols.tasks.guest_maintenance import guest_cutoff
from avatar.protocols.tasks.personal_workspace import PersonalWorkspace, release_resources, resource_scope
from avatar.protocols.tasks.store import ManagementTaskError
from avatar.protocols.tasks.town_progress import WORKING_TIMEOUT, WorkingProgress


class PersonalTaskRunnerComponent(WitComponent):
    name = 'personal-task-runner'
    provides = (TASK_RUNNER,)

    def __init__(self, service, user_id, aic):
        super().__init__()
        self.service, self.user_id, self.aic = service, user_id, aic
        self.admission = WeakValueDictionary()
        self.entry = ContextVar('authenticated_personal_task')
        self.active = {}
        self.releases = {}

    async def setup(self, ctx):
        ctx.provide(TASK_RUNNER, self.run)

    async def teardown(self, ctx):
        if self.releases:
            await asyncio.gather(*tuple(self.releases.values()))

    def bind(self, runtime):
        self.runtime = runtime
        runtime.subscribe(self.transition)

    async def recover(self):
        # WIT fences interrupted workers on opening SQLite, before listeners are attached.
        for key, identity in self.runtime.store.items('personal-resources'):
            task = self.runtime.store.get('task', key)
            if task is None or task['status']['state'] in TERMINAL:
                await self.release(key, identity)

    async def release(self, key, identity):
        if self.runtime.store.db is not None:
            task = self.runtime.store.get('task', key)
            if task and task['status']['state'] not in TERMINAL:
                return
        await run_blocking(release_resources, self.service, self.user_id, resource_scope(key, identity))
        if self.runtime.store.db is not None:
            with self.runtime.store.transaction():
                self.runtime.store.delete('personal-resources', key)

    def transition(self, key, task):
        store = self.runtime.store
        state = task['status']['state']
        if state == 'accepted':
            identity = self.entry.get()[0]
            # Task and ownership commit or roll back together, even when audit or admission fails.
            store.put('personal-owner', key, identity)
            store.put('personal-resources', key, identity)
        elif state in TERMINAL:
            active = self.active.get(key)
            if active:
                active[0].set()
            identity = store.get('personal-resources', key)
            if identity is not None:
                self.releases[key] = asyncio.create_task(self.release(key, identity))
                self.releases[key].add_done_callback(lambda job: self.release_finished(key, job))

    def release_finished(self, key, job):
        self.releases.pop(key, None)
        if not job.cancelled() and job.exception():
            # The SQLite marker survives and is retried on get or next activation.
            logging.getLogger(__name__).error('Personal task resource cleanup failed: %s', type(job.exception()).__name__)

    async def deny(self, command, context, code, message):
        if self.runtime.audit:
            await self.runtime.audit(command, context, 'rejected', 'rejected')
        raise DirectRpcError({'code':code, 'message':message})

    async def execute(self, command, context, target, principal):
        identity = (['guest' if principal.get('anonymous') else 'public', principal['visitor_id']]
                    if principal is not None else ['owner',self.user_id])
        key = task_key(command, context)
        lock = self.admission.setdefault(key, asyncio.Lock())
        async with lock:
            owner = self.runtime.store.get('personal-owner', key)
            previous = self.runtime.store.get('task', key)
            if owner is not None and owner != identity:
                await self.deny(command, context, -32009, '当前访客无权访问此任务')
            if owner is None and (command['command'] != 'start' or previous):
                await self.deny(command, context, -32001, '当前调用者和会话中没有该任务')
            if identity[0] == 'guest' and previous and key not in self.runtime.workers and previous['sentAt'] < guest_cutoff():
                await self.deny(command, context, -32001, '访客任务已过期，请使用新任务')
            selected = {}
            question = None
            if command['command'] in ('start','continue'):
                skills = self.service.approved_skills(target, selected)
                question = self.service.question(command.get('dataItems'), skills, selected=selected)
            token = self.entry.set((identity, key, context, principal, question, selected))
            try:
                result = await self.runtime.execute(command, context)
            finally:
                self.entry.reset(token)
        state = result['status']['state']
        if state in TERMINAL:
            pending = self.releases.get(key)
            if pending:
                await asyncio.shield(pending)
            elif self.runtime.store.get('personal-resources', key) is not None:
                await self.release(key, identity)
            result = {**result, 'products': turns.without_file_products(result.get('products', []))}
        elif state == 'working' and key in self.active:
            result = self.active[key][1].view(result)
        return result

    async def run(self, request):
        identity, key, context, principal, question, skills = self.entry.get()
        command = request.command
        if (request.local_aic != self.aic or request.leader_aic != context.peer_aic
                or task_key(command, context) != key):
            return TaskReply.fail('任务身份不匹配')
        revoked = Event()
        workspace = PersonalWorkspace(self.service, self.user_id, resource_scope(key, identity), command['id'], revoked)
        run = {'run_id':command['id'], 'work_until':time.time()+WORKING_TIMEOUT}
        snapshot = {**request.previous, 'sessionId':command.get('sessionId') or request.thread_id}
        progress = WorkingProgress(snapshot, run)
        self.active[key] = (revoked, progress)
        reply = None

        def commit(db, text, *, files=None, pause=None):
            nonlocal reply
            items = workspace.finish(db, text, files=files, pause=pause)
            if pause:
                reply = (TaskReply.fail(turns.QUESTION_UNAVAILABLE) if pause.user_question
                         else TaskReply.request_input(text))
            else:
                reply = TaskReply(products=[{'id':uuid4().hex, 'dataItems':[{'type':'text','text':text}, *items]}])

        def claim(conversation_id):
            workspace.renew(progress.deadline(), conversation_id)

        async def answer():
            async with self.service.limit:
                target = await run_blocking(self.service.target, self.user_id, self.aic)
                self.service.approved_skills(target, skills)
                state = await run_blocking(workspace.store.acquire)
                if not resume_safe(state, initial=not workspace.resuming, allow_question=False):
                    raise RunConflict('上次操作缺少可安全恢复的回执')
                await run_blocking(prepare_checkpoint, workspace.store, state, allow_question=False)
                with execution_guard(workspace.guard):
                    await self.service.answer(target, context, snapshot['sessionId'], principal=principal,
                                              resume=workspace.run, store=workspace.store, progress=progress.update,
                                              commit=commit, stream_state=progress.stream_state, claim=claim)
        try:
            await run_blocking(workspace.begin, question, skills, principal, run['work_until'])
            progress.run = workspace.run
            worker = asyncio.create_task(answer())
            try:
                while not worker.done():
                    remaining = progress.deadline() - time.time()
                    done, _ = await asyncio.wait((worker,), timeout=min(remaining,turns.RENEW_INTERVAL))
                    if not done:
                        await run_blocking(workspace.renew, progress.deadline())
                worker.result()
            finally:
                if not worker.done():
                    worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if reply is None:
                raise RunConflict('缺少回答提交回执')
            return reply
        except turns.WorkDeadlineExceeded:
            return TaskReply.fail(turns.TIMEOUT_MESSAGE)
        except ManagementTaskError as exc:
            return TaskReply.fail(exc.message)
        finally:
            revoked.set()
            self.active.pop(key, None)
