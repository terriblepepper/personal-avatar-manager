"""Schedule peer turns and reconcile interrupted protocol work."""
import httpx
import traceback
import asyncio
from avatar.core.dispatch import begin_work, wait_work
import json
import logging
import time
from pathlib import Path
from contextlib import ExitStack
from fastapi import HTTPException
from psycopg import OperationalError
from avatar.contracts.db import ServiceScope
from avatar.conversation.collaboration import maintenance_repository, repository
from avatar.core.db import now, dump
from avatar.conversation.timestamps import lease_time
from avatar.conversation.loop.peer import PeerTurn, speaker as turn_speaker, wire_id
from avatar.conversation.loop.store import RunStore
from avatar.core.execution import run_blocking
from avatar.conversation.collaboration.transport import PeerEndpointUnavailable


logger = logging.getLogger(__name__)
RETRY_WINDOW=300
RETRY_TIMEOUT='通信入口自动重试已超时，本请求已停止自动尝试；可重新编辑并发送'


DB_RETRY_DELAY = 1.


async def retry_database(operation, *args):
    delay = DB_RETRY_DELAY
    while True:
        try:
            return await run_blocking(operation, *args)
        except OperationalError as error:
            logger.warning('Peer database unavailable: operation=%s type=%s',operation.__name__,type(error).__name__)
            await asyncio.sleep(delay)
            delay = min(15., 2 * delay)


class PeerRecovery:
    def __init__(self, executor, calls):
        self.executor = executor
        self.database = executor.database
        self.resources = executor.resources
        self.transport = executor.transport
        self.close_record = executor.close_record
        self.calls = calls

    # 只有双方均清理的原文才物理回收；个人记忆清理绝不触及另一方保留记录。
    def cleanup(self):
        self.resources.cleanup()
        with ExitStack() as resources:
            with self.database.write(ServiceScope('Clean abandoned peer workspaces and dismissed messages')) as db:
                RunStore.prune_in(db)
                # 未发送的独立任务草稿七天后回收；已创建任务的工作区不在此删除。
                stale = maintenance_repository.stale_workspaces(db)
                self.resources.release_workspaces(db, resources, [(row['user_id'], row['id']) for row in stale])
                # 已保存到气泡的调用状态须保留，否则刷新后会丢失取消/确认结果。
                maintenance_repository.prune(db)

    def claim_record(self, receipt, select, *args):
        scope = ServiceScope('Claim pending peer work')
        if receipt:
            xid, row = receipt
            # COMMIT may have succeeded before the socket dropped. Only dispatch a confirmed claim.
            with self.database.read(scope) as db:
                status = repository.claim_status(db, xid)
            if status == 'committed':
                return row
            if status != 'aborted':
                raise OperationalError('Peer claim commit is not yet confirmed')
            receipt.clear()
        with self.database.write(scope) as db:
            row = select(db, *args)
            if row:
                xid = repository.claimed_transaction(db)
                receipt.extend((xid, row))
            return row

    def claim(self, receipt=None):
        receipt = [] if receipt is None else receipt
        if not receipt:
            current = time.time()
            with self.database.read(ServiceScope('Check for pending peer work')) as db:
                if not repository.peer_work_ready(db, current, list(self.calls)):
                    return None
        return self.claim_record(receipt, self.select_job)

    def select_job(self, db):
        current = time.time()
        # 旧等待记录首次调度时建立截止时间；重启或轮询不会延长它。
        return repository.claim_peer_task(db, current, list(self.calls), retry_window=RETRY_WINDOW,
                                          timeout_message=RETRY_TIMEOUT, timestamp=now())

    async def once(self):
        job = None
        receipt = []
        def claim():
            nonlocal job
            job = self.claim(receipt)
        try:
            await retry_database(claim)
        except asyncio.CancelledError:
            if job:
                try:
                    await run_blocking(self.record_failure, job, job['status'], job['error'], lease_time(job['retry_until']))
                except OperationalError:
                    logger.warning('Peer task claim will be reconciled on startup')
            raise
        if not job:return False
        task=asyncio.create_task(self.executor.turn(job));self.calls[job['id']]=task
        try:await task
        except (asyncio.CancelledError,Exception) as exc:
            if isinstance(exc,asyncio.CancelledError) and asyncio.current_task().cancelling():
                raise
            frames=[(Path(frame.filename).name,frame.lineno,frame.name) for frame in traceback.extract_tb(exc.__traceback__)]
            logging.getLogger(__name__).warning('Peer invocation failed: task=%s type=%s frames=%s',job['id'],type(exc).__name__,frames)
            deadline=lease_time(job['retry_until']);error=str(exc.detail) if isinstance(exc,HTTPException) else 'ACPS 调用未完成，未自动重放；请核对证书、对端状态及任务结果'
            if isinstance(exc,ConnectionResetError):error='ACPS TLS 连接被对端重置，可能是对端证书校验暂不可用；未自动重放，请核对对端状态及任务结果'
            elif isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429:error='证书平台状态校验限流（HTTP 429）；未自动重放，请等待证书服务恢复后核对任务结果'
            if isinstance(exc,asyncio.CancelledError):status='paused';deadline=0
            elif isinstance(exc,PeerEndpointUnavailable):
                deadline=deadline or time.time()+RETRY_WINDOW
                status='awaiting_identity' if deadline>time.time() else 'failed'
                if status=='failed':error=RETRY_TIMEOUT
            else:
                status='failed'
                deadline=time.time() if isinstance(exc,(TimeoutError,httpx.TimeoutException)) or isinstance(exc,HTTPException) and exc.status_code==504 else 0
                if deadline:error+='；本次调用已超时，未自动重放，可重新编辑并发送'
            await retry_database(self.record_failure, job, status, error, deadline)
        finally:self.calls.pop(job['id'],None)
        return True

    def record_failure(self, job, status, error, deadline):
        with self.database.write(ServiceScope('Record peer execution outcome')) as db:
            repository.record_task_failure(db, job, status, error, deadline, now())

    # 完成/取消确认独立持久重试；仅重发幂等 ACPS 控制命令，不重新运行模型。
    async def flush_controls(self,identifier=None):
        row = None
        acknowledged = False
        receipt = []
        def claim():
            nonlocal row
            row = self.claim_control(identifier,receipt)
        try:
            await retry_database(claim)
            if not row:return False
            transport = self.transport()
            if transport is None:raise HTTPException(503,'ACPS 入口未就绪')
            method=getattr(transport,row['action'])
            await method(dict(row),row['user_id'],row['target_user_id'])
            acknowledged = True
            await retry_database(self.finish_control, row['task_id'])
        except asyncio.CancelledError:
            if row:
                try:
                    await run_blocking(self.finish_control, row['task_id'], None if acknowledged else 'CancelledError')
                except OperationalError:
                    logger.warning('Peer control claim will be reconciled on startup')
            raise
        except Exception as error:
            if row is None or acknowledged:
                raise
            await retry_database(self.finish_control, row['task_id'], type(error).__name__)
        return True

    def claim_control(self, identifier, receipt=None):
        receipt = [] if receipt is None else receipt
        if not receipt:
            with self.database.read(ServiceScope('Check for pending peer controls')) as db:
                if not repository.peer_control_ready(db, time.time(), identifier):
                    return None
        return self.claim_record(receipt, self.select_control, identifier)

    def select_control(self, db, identifier):
        return repository.claim_peer_control(db, time.time(), identifier)

    def finish_control(self, task_id, error=None):
        with self.database.write(ServiceScope('Record peer control acknowledgement')) as db:
            if error is None:
                repository.complete_peer_control(db, task_id)
            else:
                repository.retry_peer_control(db, task_id, error, time.time() + 30)

    async def control_loop(self):
        while True:
            latch = begin_work(self.database, 'controls')
            if await self.flush_controls():
                await asyncio.sleep(1.)
            else:
                await wait_work(latch, 1., reconcile=2.)

    async def worker(self):
        while True:
            latch = begin_work(self.database, 'peer')
            if not await self.once():
                await wait_work(latch, .4)

    async def cleanup_loop(self):
        while True:
            try:
                await run_blocking(self.cleanup)
            except Exception as exc:
                logger.error('Peer cleanup failed: type=%s sqlstate=%s',type(exc).__name__,getattr(exc,'sqlstate',None))
            await asyncio.sleep(60)

    def recover(self):
        with self.database.write(ServiceScope('Recover interrupted peer tasks'), advisory_lock_key='peer-recovery') as db:
            # 结构化升级后的未结任务沿用正式收尾流程，包括工作区、回执和双方通知。
            for row in maintenance_repository.historical_completed_tasks(db):
                self.close_record(db, row['user_id'], row['id'], row['state_detail'] or '分身已声明任务完成')
            for task in maintenance_repository.running_tasks(db):
                safe = PeerTurn.recoverable(self.executor,db,task)
                checkpoint = json.loads(task['agent_checkpoint'] or '{}')
                if task['transport_mode']=='acps':
                    command=wire_id(db,task,turn_speaker(task))
                    checkpoint.update(speaker_id=turn_speaker(task))
                    checkpoint['resume_wire' if safe else 'unconfirmed_wire']=command
                elif safe:
                    checkpoint.update(speaker_id=turn_speaker(task),resume_internal=True)
                maintenance_repository.recover_task(
                    db, task['user_id'], task['id'], 'queued' if safe else 'paused',
                    dump(checkpoint) if checkpoint else None,
                    '' if safe else '上次进程中断，未自动重放，请核对后继续',
                    checkpoint.get('resume_wire'), checkpoint.get('unconfirmed_wire'),
                )
            maintenance_repository.recover_controls(db)

    async def run(self):
        await retry_database(self.recover)
        tasks=[asyncio.create_task(self.worker()) for _ in range(4)]+[asyncio.create_task(self.cleanup_loop()),asyncio.create_task(self.control_loop())]
        try:await asyncio.gather(*tasks)
        finally:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
