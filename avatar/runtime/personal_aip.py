# 模块说明：个人分身 mTLS 入口，每账户独立证书、Endpoint 与动态就绪检查。
import asyncio
import json
import logging
from urllib.parse import urlsplit
from avatar.conversation.collaboration.access_repository import peer_task_present, peer_wire_retained
from avatar.core.database_access import account_database_access
from avatar.core.dispatch import begin_work, wait_work
from avatar.core.execution import finish_on_cancel, run_blocking
from wit import WitAgent
from avatar.protocols.transport.access import LoggedDirectPartnerComponent
from wit.acps.aip.direct import DirectRpcError, DIRECT_MTLS_SERVER
from avatar.protocols.transport.direct_leader import DirectLeaderComponent
from wit.acps.identity import current_local_entity
from avatar.protocols.identity.atr_config import read_atr_config
from avatar.protocols.identity.web_app import web_app_host
from avatar.protocols.registration.entity import entity_identity_paths
from avatar.protocols.transport.endpoints import domain_endpoint_url, entity_ingress_config, entity_url
from avatar.protocols.errors import RegistrationFailure
from avatar.protocols.transport.heartbeat import AmpHeartbeatScheduler
from avatar.protocols.transport.request_logs import AipRequestLog
from avatar.protocols.transport.components import install_amp_components, stop_entity_agent
from wit_acps_task_runtime import TASK_AUDIT
from wit_acps_task_runtime.authorization import AipAuthorization
from wit_acps_amp import EMITTER
from avatar.protocols.transport.directory import CachedEntityDirectory, PassiveTlsListener
from avatar.protocols.transport.tls_listener import SharedEntityListenerAdapter
from avatar.protocols.identity.document import LocalEntityDirectory
from avatar.protocols.repository import peer_receipt_retention
from avatar.protocols.tasks.personal import PersonalTaskService
from avatar.protocols.tasks.store import ManagementTaskError
from avatar.core.db import now
from avatar.profiles.provision_repository import PersonalEndpointRepository

log = logging.getLogger(__name__)


# 职责：接收某一个个人分身的真实 mTLS 调用。
# 输入：task_service 为共享问答服务，user_id/AIC 是服务器装配时固定的账户身份。
# 结果与约束：不允许消息修改目标或冒充 peer，不能调用管理功能，也不执行账号绑定。
class PersonalPartnerHandler(LoggedDirectPartnerComponent):
    name = 'personal-avatar-partner'
    requires = (TASK_AUDIT, EMITTER)

    # 职责：绑定一个个人分身的目标和端点配置。
    # 输入：service、user_id、aic 由服务端提供，kwargs 为框架公开监听参数。
    # 结果与约束：所有请求永远使用同一目标账户。
    def __init__(self, service, user_id, aic, admission_directory=None, **kwargs):
        super().__init__(**kwargs)
        self.service, self.user_id, self.aic = service, user_id, aic
        self.admission_directory=admission_directory

    async def _setup(self, ctx):
        await super()._setup(ctx)
        self.audit = ctx.get(TASK_AUDIT)
        self.service.direct.stopping.discard(self.aic)
        emitter = ctx.get(EMITTER)
        async def decision(body):
            await emitter.emit_audit(body.model_dump(by_alias=True, exclude_none=True))
        self.authorize = AipAuthorization(directory=self.admission_directory, audit=decision)
        await self.service.direct.flush(self.aic, self.audit)
        peer = getattr(self.service, 'peer_dialogues', None)
        if peer is not None:
            await peer.flush_audits(self.aic, self.audit)

    async def _teardown(self, ctx):
        peer = getattr(self.service, 'peer_dialogues', None)
        try:
            await self.service.direct.stop(self.aic)
            if peer is not None and hasattr(self, 'audit'):
                await peer.stop(self.aic, audit=self.audit)
        finally:
            await super()._teardown(ctx)

    # 职责：把通过传输认证的命令交给个人任务服务。
    # 输入：command 与 context 遵循 WIT Direct 契约。
    # 结果与约束：同时核对 TLS peer、当前本地证书身份、目标 AIC；公开错误不包含私钥或数据库正文。
    async def _dispatch_command(self, command, *, context):
        entity = current_local_entity()
        if entity is None or entity.aic != self.aic or context.local_aic != self.aic or command.get('senderId') != context.peer_aic:
            raise DirectRpcError({'code': -32003, 'message': '个人分身 RPC 必须通过真实 mTLS 连接'})
        if self.admission_directory is not None:
            try:
                if await self.admission_directory.select(entity.aic) != entity:
                    raise ValueError('本地身份已在接入后更新')
            except Exception:raise DirectRpcError({'code':-32003,'message':'本地身份证书无效或正在更新，请由管理员核对部署材料'}) from None
        if context.peer_aic==self.aic and command.get('command')=='get' and str(command.get('taskId','')).startswith('health-'):
            # 本人证书发起的只读探测：返回标准任务不存在，不进入访客会话或模型流程。
            raise DirectRpcError({'code':-32001,'message':'Health 探测任务不存在；分身 ACPS 端点正常响应'})
        try:
            with account_database_access(None):
                target, principal, peer = await self.service.access(command, context, self.user_id, self.aic)
            with account_database_access(self.user_id):
                if peer is not None:
                    try:
                        return await peer.handle(command, context, self.user_id, audit=self.audit)
                    except ManagementTaskError as exc:
                        raise DirectRpcError({'code':exc.code, 'message':exc.message}) from None
                try:
                    result = await self.service.direct.execute_command(command, context, self.user_id, target, principal,
                                                               self.authorize, self.audit)
                except DirectRpcError:
                    await self.audit(command, context, 'rejected', 'rejected')
                    raise
                return await self.service.present(command, result)
        except ManagementTaskError as exc:
            log.warning('Personal AIP rejected op=%.16r taskId=%.128r sessionId=%.128r peer=%.128r code=%d reason=%s',
                        command.get('command'), command.get('taskId'), command.get('sessionId'), context.peer_aic,
                        exc.code, exc.message)
            await self.audit(command, context, 'rejected', 'rejected')
            raise DirectRpcError({'code': exc.code, 'message': exc.message}) from None


prune_peer_command_times = peer_receipt_retention(peer_task_present, peer_wire_retained)


# 职责：按启动模式为每个个人实体装配 mTLS 入口；拓扑变化先关该实体入口再重建。
# 证书仍由账户独立 ATR 目录维护；不能通过消息或路径覆盖 TLS 选定的目标所有者。
class PersonalAipRuntime:
    def __init__(self, settings, chat, *, heartbeat=None, peer_dialogues=None, turn_execution=None, ingress=None):
        self.heartbeat = heartbeat or AmpHeartbeatScheduler(settings)
        self.owns_heartbeat = heartbeat is None
        self.request_log = AipRequestLog(settings, 'avatar')
        self.settings, self.database = settings, chat.service.database
        self.endpoint_repository = PersonalEndpointRepository(self.database)
        self.tasks = PersonalTaskService(chat, settings, peer_dialogues=peer_dialogues,
                                         turn_execution=turn_execution, prune_peer_receipts=prune_peer_command_times)
        self.instances, self.failures = {}, {}
        self.directories = {}
        self.failure_reasons = {}
        self.health_checks={}
        self.sync_lock=asyncio.Lock()
        self.ingress = ingress
        self.endpoint_urls = {}
        self._topology = None
        self.batch_size = 1

    # 职责：核验 ACS、OIDC、端点与证书，并按启动模式选用该实体自己的端点。
    # 任意字段不一致拒绝该实体，不能降级为匿名或共用其他账户的证书。
    def _materials(self, row):
        # 旧 ACS 的身份由下方可信绑定核验；切换登录 issuer 不重新分配端口。
        paths = entity_identity_paths(self.settings.data_dir, row['user_id'])
        document = json.loads(paths.acs.read_text())
        start, end, host = entity_ingress_config(self.settings)
        port, bound = self.endpoint_repository.reserved_identity(row['user_id'], document.get('entityMeta', {}))
        if port is None or not start <= port <= end:
            raise RegistrationFailure('个人正式身份缺少当前服务器端口段内的固定端口')
        ip_url = entity_url(host, port)
        ip_endpoint = {'url': ip_url, 'transport': 'JSONRPC', 'security': [{'mtls': []}]}
        declared = document.get('endPoints', [])
        if (document.get('aic') != row['aic'] or document.get('entityUserId') != row['user_id']
                or ip_endpoint not in declared or not bound):
            raise ValueError('正式个人 ACS 与当前账户、OIDC 或固定端点不一致')

        domain_url = None
        if declared != [ip_endpoint]:
            domain = web_app_host(document.get('webAppUrl'))
            if not domain:
                raise RegistrationFailure('正式个人 ACS 的域名与 Web App URL 不一致')
            domain_url = domain_endpoint_url(domain, self.settings.aip_domain_public_port)
            domain_endpoint = {**ip_endpoint, 'url': domain_url}
            if domain_url == ip_url or len(declared) != 2 or domain_endpoint not in declared:
                raise RegistrationFailure('正式个人 ACS 的域名、共享公开端口或端点格式不一致')
        mode = self.settings.aip_mode
        if mode != 'ip_port' and not domain_url:
            raise RegistrationFailure('该实体 ACS 尚未包含域名端点，请完成双端点换证')
        endpoints = {}
        if mode != 'domain':
            endpoints['ip_port'] = ip_url
        if mode != 'ip_port':
            endpoints['domain'] = domain_url
        config = read_atr_config(paths.registration)
        if config.mode not in ('entity','integrated'):
            raise ValueError('个人端点必须使用正式实体证书')
        return endpoints, config

    async def activate(self, row):
        if self.owns_heartbeat:
            self.heartbeat.start()
        aic = row['aic']
        endpoints, config = await run_blocking(self._materials, row)
        directory = CachedEntityDirectory({aic: config}, LocalEntityDirectory({aic: config}), ttl=60)
        await directory.select(aic)
        ip_url, domain_url = endpoints.get('ip_port'), endpoints.get('domain')
        if ip_url and any(urls.get('ip_port') == ip_url for urls in self.endpoint_urls.values()):
            raise ValueError('重复的个人端口，拒绝覆盖其他实体绑定')
        options = dict(max_streams=1, request_timeout=180, max_body_bytes=65536, request_log=self.request_log)
        fixed = (PassiveTlsListener(directory, local_aic=aic, endpoint_url=ip_url,
                    bind_address=self.settings.system_aip_bind_address, bind_port=urlsplit(ip_url).port,
                    max_connections=128, **options) if ip_url else None)
        if domain_url and self.ingress is None:
            raise RuntimeError('个人分身共享 mTLS 入口未装配')
        listener = (SharedEntityListenerAdapter(self.ingress, directory, local_aic=aic, domain_endpoint=domain_url,
                                                fixed_listener=fixed, **options) if domain_url else fixed)
        public_endpoint = domain_url or ip_url
        agent = WitAgent(metadata={'application': 'personal-avatar-manager', 'entry': 'personal-avatar'})
        identity_root = entity_identity_paths(self.settings.data_dir, row['user_id']).root
        install_amp_components(agent, directory, aic, identity_root, self.heartbeat.kafka)
        agent.install(DirectLeaderComponent(directory=directory), required=True)
        handler = await run_blocking(PersonalPartnerHandler, self.tasks, row['user_id'], aic,
                                     admission_directory=directory, server_name=urlsplit(public_endpoint).hostname,
                                     base_path='/aip', public_endpoint=public_endpoint, listener=listener)
        agent.install(handler, required=True)
        try:
            await agent.start()
            server = agent.context.get(DIRECT_MTLS_SERVER)
            await self.heartbeat.register('personal', row['user_id'], aic, identity_root,
                                          server, batch_size=self.batch_size)
        except BaseException:
            await finish_on_cancel(stop_entity_agent(agent, directory, aic))
            raise
        self.directories[row['user_id']] = directory
        self.endpoint_urls[row['user_id']] = endpoints
        # 同平台直连在双模优先使用固定端口；域名仍独立探测并对外服务。
        self.instances[row['user_id']] = (aic, agent, server, ip_url or domain_url)

    # 职责：关闭各实体监听器；允许重复调用，部分启动失败也能清理。
    async def stop(self):
        await asyncio.gather(*(self.heartbeat.unregister('personal', uid) for uid in tuple(self.instances)))
        await asyncio.gather(*(stop_entity_agent(agent, self.directories[uid], aic)
                               for uid, (aic, agent, _, _) in self.instances.items()), return_exceptions=True)
        if self.owns_heartbeat:
            await self.heartbeat.close()
        await self.tasks.stop()
        self.instances.clear()
        self.directories.clear()
        self.endpoint_urls.clear()
        self._topology = None

    # 职责：协调注册、注销、账号改名后的拓扑；启动失败等待手动 Health。
    # 拓扑变化时重建；单个失败重试只补启动缺失实体，避免清空其他实体的有效缓存。
    async def sync(self):
        async with self.sync_lock:
            await self._sync()

    async def _sync(self):
        import time
        if not self.settings.entity_aip_enabled:
            await self.stop()
            return
        rows = await run_blocking(self.endpoint_repository.active_entities)
        fields = ('user_id', 'aic', 'username', 'subject', 'issuer', 'port', 'linked_identities')
        topology = tuple(tuple(row[field] for field in fields) for row in rows)
        if topology == self._topology and not any(deadline <= time.time() for deadline in self.failures.values()):
            return
        previous={item[0]:item for item in self._topology or ()}
        current={item[0]:item for item in topology}
        for uid in list(self.instances):
            if current.get(uid)!=previous.get(uid):
                aic, agent, _, _ = self.instances[uid]
                await self.heartbeat.unregister('personal', uid)
                try:
                    await finish_on_cancel(stop_entity_agent(agent, self.directories[uid], aic))
                except Exception as error:
                    log.warning('个人协议停止时回收异常：user=%s type=%s', uid, type(error).__name__,
                                extra={'local_aic': aic})
                finally:
                    self.instances.pop(uid, None)
                    self.directories.pop(uid, None)
                    self.endpoint_urls.pop(uid, None)
                    self.failures.pop(uid, None)
                    self.failure_reasons.pop(uid, None)
                    self.health_checks.pop(uid, None)
        for uid in list(self.failures):
            if current.get(uid)!=previous.get(uid):
                self.failures.pop(uid,None)
                self.failure_reasons.pop(uid,None)
        self.failures = {uid: value for uid, value in self.failures.items() if any(r['user_id'] == uid for r in rows)}
        self.failure_reasons = {uid: reason for uid, reason in self.failure_reasons.items() if uid in self.failures}
        self.batch_size = sum(row['user_id'] not in self.instances for row in rows)
        try:
            for row in rows:
                if row['user_id'] in self.instances or self.failures.get(row['user_id'], 0) > time.time():
                    continue
                try:
                    await self.activate(row)
                    self.failures.pop(row['user_id'], None)
                    self.failure_reasons.pop(row['user_id'], None)
                except Exception as exc:
                    self.failures[row['user_id']] = float('inf')
                    import httpx
                    reason = '入口尚未就绪，请手动 Health 检查'
                    if isinstance(exc, RegistrationFailure):
                        reason = str(exc)
                    elif isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                        reason = '证书平台限流，请手动 Health 检查'
                    self.failure_reasons[row['user_id']] = reason
                    log.warning('个人协议未就绪：user=%s type=%s', row['user_id'], type(exc).__name__,
                                extra={'local_aic': row['aic']})
            self._topology = topology
        except BaseException:
            await self.stop()
            raise

    # 职责：恢复中断任务后轮询状态；应用退出始终先关闭入口。
    async def run(self):
        recovered = False
        try:
            while True:
                latch = begin_work(self.database, 'topology')
                try:
                    if not recovered:
                        await run_blocking(self.tasks.recover)
                        recovered = True
                    await self.sync()
                    for aic, agent, _, _ in tuple(self.instances.values()):
                        await self.tasks.direct.flush(aic, agent.context.get(TASK_AUDIT))
                    peer = getattr(self.tasks, 'peer_dialogues', None)
                    if peer is not None and self.instances:
                        await peer.retry_audits(self.instances)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning('个人端口监听协调异常：%s', type(exc).__name__)
                await wait_work(latch, 30., reconcile=30.)
        finally:
            await self.stop()

    def operation_protocol(self, user_id, fallback_endpoint):
        instance = self.instances.get(user_id)
        endpoint = instance[3] if instance else fallback_endpoint if self.settings.aip_mode != 'domain' else None
        return {'endpoint': endpoint, 'endpoints': dict(self.endpoint_urls.get(user_id, {})),
                'aip_mode': self.settings.aip_mode, 'health': self.health_checks.get(user_id)}

    def online_count(self):
        return sum(bool(instance[2] and instance[2].serving) for instance in tuple(self.instances.values()))

    # 职责：报告真实 TLS 接纳状态，不把已分配 AIC 或已登记端点误报为上线。
    def status(self, user_id, *, endpoint_result=None):
        instance = self.instances.get(user_id)
        directory = self.directories.get(user_id)
        serving = bool(instance and instance[2] and instance[2].serving)
        if not self.settings.entity_aip_enabled:
            state,reason='disabled','未启用 ACPS 通信入口'
        elif serving:
            state,reason='online',''
        elif user_id in self.failures:
            state,reason='waiting',self.failure_reasons.get(user_id,'通信入口正在恢复')
        elif instance:
            limited=directory and instance[0] in directory.cooldown
            state,reason='waiting',('证书平台限流，等待重新校验' if limited else '证书状态校验或通信入口暂未就绪')
        else:
            state,reason='offline','正式身份尚未上线或已停用'
        endpoint=instance[3] if instance else None
        if not endpoint and self.settings.entity_aip_enabled and self.settings.aip_mode != 'domain':
            if endpoint_result is not None:
                endpoint, error = endpoint_result
                if error and user_id not in self.failures and not instance:
                    reason = error
            else:
                try:
                    start, end, host = entity_ingress_config(self.settings)
                    port = self.endpoint_repository.preview_port(user_id, self.settings.oidc_issuer.rstrip('/'),
                                                                 start, end)
                    if port is None:
                        raise RegistrationFailure('个人分身固定端口段已用尽')
                    if not start <= port <= end:
                        raise RegistrationFailure('已有固定端口不在当前范围，需显式迁移')
                    endpoint = entity_url(host, port)
                except RegistrationFailure as exc:
                    if user_id not in self.failures and not instance:reason=str(exc)
        return {'enabled': self.settings.entity_aip_enabled, 'serving':serving,'health':self.health_checks.get(user_id),
                'state': state, 'reason': reason, 'endpoint': endpoint, 'endpoints': dict(self.endpoint_urls.get(user_id, {})),
                'aip_mode': self.settings.aip_mode, 'heartbeat': self.heartbeat.status('personal', user_id)}

    async def health(self, user_id):
        from fastapi import HTTPException
        from uuid import uuid4
        from wit.acps.aip.base import AipContext
        from wit.acps.identity import use_local_entity
        from wit.acps.aip.direct import DIRECT_LEADER

        identity_status = await asyncio.to_thread(self.endpoint_repository.identity_status, user_id)
        if identity_status != 'active':
            raise HTTPException(409, '正式身份尚未部署，请先完成注册和证书签发')
        checks, endpoints = {}, {}
        try:
            async with asyncio.timeout(30):
                if user_id not in self.instances:
                    self.failures[user_id] = 0
                    await self.sync()
                aic, agent, listener, _ = self.instances[user_id]
                endpoints = self.endpoint_urls[user_id]
                entity = await self.directories[user_id].select(aic)
            leader = agent.context.get(DIRECT_LEADER)
            context = AipContext(local_aic=aic, peer_aic=aic)
            serving_for = getattr(listener, 'serving_for', lambda _: listener.serving)
            with use_local_entity(entity):
                for mode, url in endpoints.items():
                    ok = False
                    if serving_for(url):
                        probe = 'health-' + uuid4().hex
                        command = {'type': 'task-command', 'id': uuid4().hex, 'sentAt': now(), 'senderRole': 'leader',
                                   'senderId': aic, 'mentions': [aic], 'command': 'get',
                                   'taskId': probe, 'sessionId': probe, 'dataItems': []}
                        try:
                            async with asyncio.timeout(30):
                                await leader.get_task(command, context=context, endpoint=url)
                        except DirectRpcError as error:
                            ok = error.error.get('code') == -32001
                        except Exception:
                            pass
                    checks[mode] = {'endpoint': url, 'ok': ok}
        except Exception:
            pass
        ok = bool(checks) and len(checks) == len(endpoints) and all(check['ok'] for check in checks.values())
        message = ('分身 URL 的 mTLS 及 ACPS 只读请求检查通过' if ok else
                   '分身 URL 的 mTLS / ACPS 检查未通过；未查询注册服务器，部署记录保留')
        result = {'ok': ok, 'checked_at': now(), 'message': message, 'endpoints': checks}
        self.health_checks[user_id] = result
        return result
