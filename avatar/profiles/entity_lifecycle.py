# 模块说明：管理员管理个人正式身份的持久队列；Demo 迁移与日常资料审核相互独立。
import asyncio

from avatar.core.dispatch import begin_work, wait_work
from avatar.core.execution import run_blocking
import json
import logging
import time
import uuid
import httpx
from datetime import datetime, timezone
from fastapi import HTTPException
from wit.acps.identity.acs import AcsContractError
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import ServiceScope
from avatar.contracts.ports import ConversationIdentityPort
from avatar.contracts.registration import RegistrationPending, RegistrationFailure
from avatar.core.db import event
from avatar.profiles.identity_repository import IdentityRepository
from avatar.profiles.repository import ProfileRepository
from avatar.profiles.provision_repository import record_identity_change

log = logging.getLogger(__name__)


# 职责：管理个人派生注册、注销、正式证书续期的可恢复任务。
# 输入：数据库、服务器配置，可注入真实契约兼容的测试 runner/maintainer。
# 结果与约束：远程操作不持数据库写锁；只有完整 active 才替换 Demo AIC，正常审核不得悄悄更换身份。
class EntityLifecycleService:
    # 职责：装配队列依赖与注册适配器。
    # 输入：database、settings；runner/maintainer 只供隔离验证注入。
    # 结果与约束：构造不联网，不自动批量迁移。
    def __init__(self, database, settings, identity_registration, dialogue_sessions: ConversationIdentityPort,
                 *, runner=None, maintainer=None):
        self.database, self.settings = database, settings
        self.identity_registration = identity_registration
        self.dialogue_sessions = dialogue_sessions
        if runner is None and settings.provider == 'acps-direct':
            runner = identity_registration.direct_runner(settings)
        self.runner = runner or identity_registration.entity_runner(settings)
        self.maintainer = maintainer or identity_registration.maintain_entity

    # 职责：校验目标并排入一个身份维护任务。
    # 输入：admin 为已认证管理员，user_id 为既有分身账户，action 为 register/renew/unregister。
    # 结果与约束：同账户仅一项活动操作；注销立即关闭本地协议接入，注册失败不影响原 Demo 资料与问答。
    def enqueue(self, admin, user_id, action):
        if action not in ('register', 'renew', 'unregister'):
            raise HTTPException(422, '不支持的身份维护操作')
        if action=='register' and self.settings.provider=='acps-direct':
            raise HTTPException(409,'独立实体须由用户提交最新资料及 ACS，经平台审核后进入 Registry 审核')
        if not self.settings.entity_aip_enabled:
            raise HTTPException(409, '请先配置并启用个人分身协议端点')
        with self.database.write(ServiceScope('Queue personal identity maintenance')) as db:
            AccountRepository.lock_oidc_account(db, user_id)
            row = ProfileRepository.avatar(db, user_id)
            if not row:
                raise HTTPException(404, '分身不存在')
            current = IdentityRepository.active(db, user_id)
            if current:
                if current['action'] == action:
                    return dict(current)
                raise HTTPException(409, '该分身正在执行其他身份维护操作')
            if AccountRepository.provisioning_active(db, user_id):
                raise HTTPException(409, '资料同步任务尚未完成，请稍后维护身份')
            if action == 'unregister' and row['identity_status'] == 'retired':
                raise HTTPException(409, '该身份已注销')
            demo = row['aic'].startswith('DEMO-')
            remote_aic = row['aic'] if not demo else (self.identity_registration.staged_entity_metadata(self.settings.data_dir, user_id) or {}).get('aic', '')
            if action == 'register':
                if not demo or row['account_status'] != 'active' or row['identity_status'] == 'unregistered':
                    raise HTTPException(409, '仅可将已激活账户的 Demo 分身升级为正式派生身份')
                if self.dialogue_sessions.active_identity_conversation(db, row['aic'], datetime.now(timezone.utc)):
                    raise HTTPException(409, '分身正在回答，请结束当前对话后再迁移')
            elif demo and (action != 'unregister' or not remote_aic):
                raise HTTPException(409, '请先完成正式派生注册')
            elif row['identity_status'] != 'active' and action != 'unregister':
                raise HTTPException(409, '分身已经停用或正在注销，不能更新证书')
            identifier = str(uuid.uuid4())
            job = IdentityRepository.enqueue(db, identifier, user_id, admin['username'], action, row['aic'], remote_aic)
            if not job:
                raise HTTPException(409, '该分身正在执行其他身份维护操作')
            if action == 'unregister':
                IdentityRepository.mark_unregistering(db, user_id)
            event(db, user_id, admin['username'], '提交个人身份维护任务', action, actor_id=admin['id'])
            return job

    def schedule_renewals(self):
        if not self.settings.entity_aip_enabled:
            return
        with self.database.write(ServiceScope('Queue expiring personal identity certificates')) as db:
            for row in IdentityRepository.due_renewals(db):
                if AccountRepository.provisioning_active(db, row['user_id']):
                    continue
                job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'avatar-renew:' + row['aic'] + ':' + row['fingerprint']))
                job = IdentityRepository.enqueue(db, job_id, row['user_id'], 'system', 'renew', row['aic'], row['aic'])
                if job:
                    event(db, row['user_id'], 'system', '证书到期自动续签已排队', job_id)

    def refresh(self, admin, identifier):
        with self.database.write(ServiceScope('Refresh pending identity maintenance')) as db:
            job = IdentityRepository.job(db, identifier, lock=True)
            if not job:
                raise HTTPException(404, '身份维护任务不存在')
            if job['status'] != 'waiting':
                raise HTTPException(409, '只能刷新等待中的身份维护任务')
            IdentityRepository.refresh(db, job)
            event(db, job['user_id'], admin['username'], '手动刷新身份审核与证书状态', identifier, actor_id=admin['id'])
        return {'status': 'queued'}

    def claim(self):
        with self.database.write(ServiceScope('Claim due personal identity maintenance')) as db:
            job = IdentityRepository.claim(db)
            if not job:
                return
            return job, ProfileRepository.avatar(db, job['user_id'])

    def restore_unstarted(self, job):
        with self.database.write(ServiceScope('Restore interrupted identity claim')) as db:
            IdentityRepository.restore(db, job)

    def finish_cleanup(self, job):
        self.identity_registration.remove_retired_identity(self.settings.data_dir, job['user_id'])
        with self.database.write(ServiceScope('Complete retired identity cleanup')) as db:
            self.complete(db, job)

    # 职责：执行队列中的一项个人身份维护操作。
    # 输入：从服务器持久队列认领最早的到期任务。
    # 结果与约束：并发更改、活跃会话及 AIC 不一致拒绝提交；失败保存固定提示，不写远端正文或私钥。
    async def once(self):
        job, row = None, None

        def claim():
            nonlocal job, row
            current = self.claim()
            if current:
                job, row = current

        try:
            await run_blocking(claim)
        except asyncio.CancelledError:
            if job:
                await run_blocking(self.restore_unstarted, job)
            raise
        if not job:
            return False
        cleanup = False
        try:
            if not row or row['aic'] != job['expected_aic']:
                raise RegistrationFailure('账户分身身份已经变化，请刷新核对')
            if job['action'] == 'renew' and job['actor'] == 'system' and uuid.UUID(job['id']).version == 5:
                fingerprint = json.loads(row['certificate']).get('id','')
                expected = str(uuid.uuid5(uuid.NAMESPACE_URL, 'avatar-renew:'+row['aic']+':'+fingerprint))
                if job['id'] != expected or row['identity_status'] != 'active':
                    raise RegistrationFailure('排队后身份或证书已变化，跳过旧续签任务')
            cleanup = job['action'] == 'unregister' and row['identity_status'] == 'retired'
            if not cleanup:
                async with asyncio.timeout(self.settings.system_atr_call_timeout):
                    if job['action'] == 'register':
                        result = await self.runner.advance(job['user_id'], json.loads(row['profile']))
                    else:
                        result = await self.maintainer(self.settings, job['user_id'], job['remote_aic'] or row['aic'], job['action'])
                cleanup = await run_blocking(self.commit, job, row, result)
            if cleanup:
                await run_blocking(self.finish_cleanup, job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            limited = job['action']=='register' and isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429
            waiting = cleanup or limited or job['action'] != 'renew' and isinstance(exc, (RegistrationPending, TimeoutError, httpx.RequestError))
            delay = 3600
            message = str(exc) if isinstance(exc, (RegistrationPending, RegistrationFailure)) else '远端身份或证书契约核验失败；保留原 AIC 与 ATR 状态，请管理员对账后重试'
            if cleanup:
                message = '远端身份已注销，等待完成本地身份目录清理'
            if job['action'] == 'renew' and isinstance(exc, (TimeoutError, httpx.RequestError)):
                message = '证书续期响应不确定，保留原状态；先使用 wit status 核对证书代次，再决定是否重试'
            if isinstance(exc, AcsContractError):
                message = self.identity_registration.identity_error_detail(exc) + '；已保留获分配的 AIC，请平台修复既有 ACS 后重试'
            elif isinstance(exc, httpx.HTTPStatusError):
                message = self.identity_registration.identity_error_detail(exc) + '；请核对 Registry/CA 状态和权限，原身份及私有状态保留'
            log.warning('个人身份维护未完成：action=%s type=%s', job['action'], type(exc).__name__)
            def record_failure():
                with self.database.write(ServiceScope('Record identity maintenance failure')) as db:
                    if IdentityRepository.fail(db, job, 'waiting' if waiting else 'failed', message, time.time() + delay):
                        event(db, job['user_id'], job['actor'], '个人身份维护等待' if waiting else '个人身份维护失败', message)
            await run_blocking(record_failure)
        return True

    # 职责：原子提交已被 wit 核验的迁移或证书维护结果。
    # 输入：job 是认领记录，before 是远端操作前的分身行，result 是正式身份或证书投影。
    # 结果与约束：迁移只改身份和会话目标引用，保留资料、草稿、附件、Key、账户及原消息正文。
    def commit(self, job, before, result):
        with self.database.write(ServiceScope('Commit verified personal identity')) as db:
            AccountRepository.lock_oidc_account(db, job['user_id'])
            current = IdentityRepository.job(db, job['id'], lock=True)
            row = ProfileRepository.avatar(db, job['user_id'])
            if (not current or current['status'] != 'running' or current['attempts'] != job['attempts']
                    or not row or row['aic'] != before['aic'] or row['version'] != before['version']
                    or row['updated_at'] != before['updated_at']):
                raise RegistrationFailure('维护期间分身数据已变化，保留远端状态，请重新核对后重试')
            if job['action'] == 'register':
                old, new = before['aic'], result['aic']
                document = result['acs_document']
                if not old.startswith('DEMO-') or new.startswith('DEMO-') or document.get('aic') != new or document.get('entityUserId') != job['user_id']:
                    raise RegistrationFailure('迁移结果身份核验失败')
                if self.dialogue_sessions.active_identity_conversation(db, old, datetime.now(timezone.utc)):
                    raise RegistrationFailure('迁移期间分身正在回答；保留正式状态，请结束对话后重试')
                IdentityRepository.replace_avatar(db, row, new, result['certificate'], document, 'active')
                self.dialogue_sessions.remap_participant_aic(db, job['user_id'], old, new)
                record_identity_change(db, job['user_id'], old, new)
            elif job['action'] == 'renew':
                previous = json.loads(before['certificate'])
                if (result.get('id') == previous.get('id') or not result.get('expires_at') or
                        previous.get('expires_at') and datetime.fromisoformat(result['expires_at']) <= datetime.fromisoformat(previous['expires_at'])):
                    raise RegistrationFailure('续签未读回有效期更长的新证书')
                IdentityRepository.replace_avatar(db, row, row['aic'], result, json.loads(row['acs_document']), 'active')
            else:
                certificate = json.loads(row['certificate'])
                if not row['aic'].startswith('DEMO-'):
                    certificate['status'] = '已注销并撤销证书'
                if self.settings.provider=='acps-direct':
                    IdentityRepository.replace_avatar(db, row, row['aic'], {}, {}, 'retired')
                    ProfileRepository.set_draft_status(db, job['user_id'], 'draft', '原实体已注销；请填写新 ACS 后重新提交双层审核')
                    # retired 与活动任务同在时，即使进程中断，恢复也只操作本地目录。
                    return True
                IdentityRepository.replace_avatar(db, row, row['aic'], certificate, json.loads(row['acs_document']), 'unregistered')
            self.complete(db, job)
            return False

    @staticmethod
    def complete(db, job):
        if IdentityRepository.complete(db, job):
            event(db, job['user_id'], job['actor'], '个人身份维护完成', job['action'])

    def _recover(self):
        with self.database.write(ServiceScope('Recover interrupted personal identity maintenance')) as db:
            IdentityRepository.recover(db)

    # 职责：恢复进程中断的维护任务并持续轮询。
    # 输入：由应用单进程生命周期启动。
    # 结果与约束：注册复用原 ATR 状态，注销逐项恢复；已开始的续期中断后要求人工核对，不自动重复签发。
    async def run(self):
        recovered = False
        next_scan = 0.0
        while True:
            latch = begin_work(self.database, 'identity')
            try:
                if not recovered:
                    await run_blocking(self._recover)
                    recovered = True
                if time.monotonic() >= next_scan:
                    await run_blocking(self.schedule_renewals)
                    next_scan = time.monotonic() + self.identity_registration.renewal_scan_seconds
                if not await self.once():
                    await wait_work(latch, 1.)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning('个人身份队列异常：%s', type(exc).__name__)
                await asyncio.sleep(2)
