# 模块说明：后台创建任务：执行审核通过的持久化队列，单进程轮询 Demo 或正式本体派生注册器。
import asyncio
import json
import logging
from datetime import datetime

from avatar.contracts.ports import IdentityRegistrationPort, ProfileLifecyclePort
from avatar.contracts.registration import RegistrationFailure, RegistrationPending
from avatar.core.dispatch import begin_work, wait_work
from avatar.core.execution import run_blocking

log = logging.getLogger(__name__)


def _timestamp(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


# 职责：轮询持久化队列并创建或更新审核通过的分身。
# 输入：每个应用进程启动一个工作协程，当前部署使用单个 uvicorn worker。
# 结果与约束：Demo 注册可幂等重放；真实注册重试须先对账，多进程扩展须增加可靠认领和租约机制。
class ProvisionWorker:
    """One worker per application process; deploy with one uvicorn worker.

    Demo provider is replay-safe. Real remote writes require Registry reconciliation
    instead of blind restart recovery; add leases/outbox for multi-worker deployment.
    """
    # 职责：注入队列存储和分身注册适配器。
    # 输入：database 为派发源，registration 与 profiles 实现注册和持久化契约。
    # 结果与约束：只保存依赖，不启动后台任务。
    def __init__(self, database, registration: IdentityRegistrationPort, profiles: ProfileLifecyclePort):
        self.database = database
        self.registration = registration
        self.profiles = profiles

    # 职责：恢复进程异常退出时仍标为运行中的任务。
    # 输入：扫描 jobs 中 running 状态的记录。
    # 结果与约束：将其改为 queued 供重放；Demo 可幂等重放；正式派生使用原 wit 状态恢复，不确定提交由框架阻断并要求对账，不重新创建。
    def recover(self):
        self.profiles.recover_provisioning()

    def _cleanup(self, job):
        self.registration.cleanup_retired_identity(job['user_id'])
        # 新注册可写入同一路径；先持久化清理完成，重启时才不会误删新候选。
        self.profiles.finish_identity_cleanup(job)

    def _complete(self, job, old, profile, direct, retired, identity):
        if direct and (not old or retired):
            doc = identity.get('acs_document') or {}
            cert = identity.get('certificate') or {}
            if (doc.get('active') is not True or doc.get('aic') != identity.get('aic')
                    or doc.get('entityUserId') != job['user_id'] or not cert.get('public_pem') or not cert.get('server_public_pem')):
                raise RegistrationFailure('新注册的 AIC、正式 ACS 或双证书未核验完整',phase='identity_verification')
        registration = self.registration
        read_input = registration.personal_input if direct else registration.resolve_input
        content = read_input(json.loads(job['acs_input']), profile)
        document = identity.get('acs_document') or registration.build_acs_document(content, job['user_id'], identity['aic'])
        # 正式 ACS 契约已绑定时不自动覆盖；新候选继续留在审核快照；派生正式能力继承本体，不能按用户改写注册声明。
        previous_document = old.get('acs_document', {}) if old else {}
        keep_input = old and not retired and (direct or (not old.get('acs_input', {}).get('template_owner')
            and previous_document.get('name') == content.name))
        if not retired and previous_document.get('aic') and (keep_input or not previous_document['aic'].startswith('DEMO-')):
            document = previous_document
        if old and not retired and old['aic'] != identity['aic']:
            raise RegistrationFailure('更新不得替换已有分身 AIC，请使用专门迁移流程')
        saved_input = content.model_dump()
        if keep_input:
            saved_input = old.get('acs_input', {})
        elif direct:
            saved_input = registration.signed_input(saved_input, document)
            if document.get('skills') and not document['skills'][0]['description'].startswith(content.template_owner+'能够'):
                saved_input.pop('template_owner', None)
        entity_meta = document.get('entityMeta') or {}
        signed_name = entity_meta.get('avatarName') if entity_meta.get('ontologyAic') else document.get('name')
        if signed_name:
            profile['avatar_name'] = signed_name
            saved_input = {**saved_input,'name':signed_name}
        certificate_reused = bool(direct and old and not retired and not old['aic'].startswith('DEMO-'))
        self.profiles.complete_avatar_provisioning(
            job, old, profile, identity, saved_input, document, retired=retired, certificate_reused=certificate_reused,
        )

    def _fail(self, job, exc, phase):
        log.warning("Provision failed: job=%s type=%s", job["job_id"], type(exc).__name__)
        # 用户可见错误只给出处理提示，不包含凭据或外部平台响应正文。
        message = str(exc) if isinstance(exc, RegistrationFailure) else "注册适配器执行失败，请管理员检查服务日志后重试"
        failed_phase = getattr(exc,'phase',None)
        if not failed_phase or failed_phase=='failed':failed_phase=phase
        self.profiles.mark_provision_failed(job, failed_phase, message, rejected=failed_phase=='registry_rejected')

    # 职责：认领并执行最早的一条审核通过的排队任务。
    # 输入：无参数，从 submissions 读取审核资料及 ACS 候选；模型配置保持独立，传入旧分身保持身份。
    # 结果与约束：无任务返回 False，处理过返回 True；成功事务同步分身与任务，失败记录脱敏原因，远程调用不占数据库写事务。
    async def once(self):
        claimed = await run_blocking(self.profiles.claim_provisioning)
        if claimed is None:
            return False
        job, old = claimed
        phase = "registry_submitting"
        try:
            if (old and old.get('last_modified_at') and job.get('last_modified_at')
                    and _timestamp(old['last_modified_at']) > _timestamp(job['last_modified_at'])):
                await run_blocking(self.profiles.supersede_provisioning, job)
                return True
            profile = json.loads(job["snapshot"])
            profile.pop("attachments",None)
            # 外部创建可能耗时，先结束认领事务再 await，避免长期持有 数据库写锁。
            registration = self.registration
            direct = registration.mode == 'acps-direct'
            acs_input = json.loads(job['acs_input'])
            approved_document = json.loads(job['acs_document'])
            web_app_url = approved_document.get('webAppUrl') or ''
            cleanup_pending = job['registration_phase'] == 'identity_cleanup'
            if old and direct and old.get('identity_status') in ('active','unregistering'):
                incoming = registration.personal_input(acs_input, profile)
                existing = registration.active_input(old)
                reuse = job['reuse_signed_acs']
                if reuse and approved_document != old.get('acs_document'):
                    raise RegistrationFailure('审核快照绑定的正式 ACS 已变化，请核对当前身份')
                replacing = not reuse and (
                    incoming.model_copy(update={'web_app_url_prefix': existing.web_app_url_prefix}) != existing
                    or registration.web_app_host(web_app_url) != registration.web_app_host(old['acs_document'].get('webAppUrl'))
                    or not registration.same_endpoint_identity(approved_document, old['acs_document'])
                )
                if replacing or old['identity_status']=='unregistering':
                    await run_blocking(registration.ensure_registration_candidate, job['user_id'],
                                       profile, acs_input, web_app_url=web_app_url)
                    await run_blocking(self.profiles.begin_retiring_avatar, job, old['aic'])
                    phase = 'certificate_revocation'
                    await registration.maintain_entity_cert(job['user_id'], old['aic'], 'unregister')
                    await run_blocking(self.profiles.retire_avatar, job, old['aic'])
                    cleanup_pending = True
                    old={**old,'identity_status':'retired','certificate':{},'acs_document':{}}
                elif not old['aic'].startswith('DEMO-'):
                    phase = 'identity_verification'
                    await registration.verify_existing(job['user_id'], old)
            retired=bool(old and old.get("identity_status")=="retired" and direct)
            if cleanup_pending:
                if not retired:
                    raise RegistrationFailure('待清理身份与账户当前状态不匹配，请核对')
                await run_blocking(self._cleanup, job)
            if direct and old and not retired and old['identity_status'] not in ('active','unregistering'):
                raise RegistrationFailure('原身份未激活，请先核对身份维护记录')
            if retired:phase = 'certificate_issuing'
            identity = await registration.run_entity_registration(
                job['user_id'], profile, None if retired else old, acs_input=acs_input, web_app_url=web_app_url,
            )
            await run_blocking(self._complete, job, old, profile, direct, retired, identity)
        except RegistrationPending as exc:
            await run_blocking(self.profiles.mark_provision_waiting, job, exc.phase, str(exc),
                               exc.delay if exc.phase == 'draining' else 3600)
        except Exception as exc:
            await run_blocking(self._fail, job, exc, phase)
        return True

    # 职责：执行启动恢复及持续队列轮询。
    # 输入：由应用生命周期创建为 asyncio 后台任务。
    # 结果与约束：空队列等待 1 秒，异常等待 2 秒再轮询；取消异常向上传播以便优雅停止。
    async def run(self):
        recovered = False
        while True:
            latch = begin_work(self.database, 'provision')
            try:
                if not recovered:
                    await run_blocking(self.recover)
                    recovered = True
                if not await self.once():
                    await wait_work(latch, 1.)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Worker polling failed")
                await asyncio.sleep(2)
