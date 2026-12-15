"""Compose the domain services shared by HTTP, WIT and the protocol listeners."""
from avatar.accounts.identity_migration import IdentityMigrationService
from avatar.accounts.oidc import OidcService
from avatar.accounts.repository import provision_queue_depth
from avatar.conversation.collaboration.dialogues import AgentDialogues
from avatar.conversation.jobs.runner import GenerationRunner
from avatar.conversation.identity_repository import ConversationIdentityRepository
from avatar.conversation.repository import queue_depths
from avatar.conversation.soul_sampling_repository import SoulSamplingRepository
from avatar.core.config import require_database_url, runtime_environment
from avatar.core.database_access import service_database_access
from avatar.core.dispatch import Changes
from avatar.core.monitoring import PlatformMonitor
from avatar.knowledge.build_worker import SoulBuildWorker
from avatar.knowledge.service import KnowledgeService
from avatar.knowledge.repository import soul_queue_depth
from avatar.models.probes import CapabilityProbes
from avatar.profiles.entity_lifecycle import EntityLifecycleService
from avatar.runtime.pending_reviews import PendingReviews
from avatar.profiles.repository import ProfileRepository, identity_queue_depth
from avatar.rag.stores.repository import rag_queue_depth
from avatar.protocols.tasks.dialogues import PeerDialogueTasks
from avatar.protocols.transport.peer import PeerTransport
from avatar.protocols.transport.heartbeat import AmpHeartbeatScheduler
from avatar.protocols.transport.tls_listener import SharedMtlsIngress
from avatar.runtime.personal_aip import PersonalAipRuntime
from avatar.runtime.ops_repository import OpsRepository, take_dispatch_batch
from avatar.runtime.resource_settings import ResourceSettingsService
from avatar.runtime.platform_certificate import PlatformCertificate
from avatar.runtime.system_aip import SystemAipRuntime
from avatar.runtime.system_registration import SystemRegistrationRuntime
from avatar.runtime.wit_runtime import AvatarRuntime


class DialogueDispatch:
    def __init__(self, service):
        self._service = service

    async def trigger(self, user, message, parent):
        return await self._service().trigger(user, message, parent)

    def save_draft(self, session, user_id, conversation_id, draft, message_id):
        return self._service().intent.save_draft(session, user_id, conversation_id, draft, message_id)

    def loop_draft(self, owner, conversation, message, arguments, outputs):
        return self._service().intent.loop_draft(owner, conversation, message, arguments, outputs)


@service_database_access()
def configure(state, settings, provider, run_worker, model_client):
    require_database_url(settings.database_url)
    state.settings = settings
    state.runtime = AvatarRuntime(settings, provider, run_worker, model_client,
                                  dialogue_dispatch=DialogueDispatch(lambda: state.dialogues))
    resources = state.runtime.services
    # HTTP 管理界面与 wit Entry 共用领域对象；兼容测试注入模型客户端，不建立第二套数据或认证。
    state.database = resources.database
    state.service = resources.profiles
    state.worker = resources.worker
    state.chat = resources.chat
    state.rag_resources = state.chat.rag.resources
    operations = OpsRepository(state.database, queue_readers=(queue_depths, rag_queue_depth,
                               soul_queue_depth, provision_queue_depth, identity_queue_depth))
    state.resource_settings = ResourceSettingsService(operations, state.rag_resources, state.chat.sandbox)
    state.environment = runtime_environment(settings, resources.provider)

    state.pending_reviews = PendingReviews(state.database, settings.redis_socket)
    state.changes = Changes(state.database, settings.redis_socket, settings.kafka_bootstrap,
                           state.pending_reviews.invalidate, take_batch=take_dispatch_batch)
    state.database.changes = state.changes
    state.amp_heartbeat = AmpHeartbeatScheduler(settings)
    state.monitor = PlatformMonitor(operations, state.changes,
                                    state.pending_reviews.client, state.amp_heartbeat, state.chat.sandbox)
    state.generations = GenerationRunner(state.runtime, state.database)
    state.knowledge = KnowledgeService(state.database, state.chat, sampling=SoulSamplingRepository())
    state.soul_builds = SoulBuildWorker(state.knowledge)
    state.capability_probes = CapabilityProbes()
    state.oidc = OidcService(state.database, settings, initialize_profile=ProfileRepository.initial_draft)
    state.identity_migration = IdentityMigrationService(state.database, settings)

    state.aip_ingress = None
    if settings.aip_port_reuse_enabled and (run_worker and settings.entity_aip_enabled
                                           or settings.system_aip_enabled and settings.system_aip_shares_domain_port):
        state.aip_ingress = SharedMtlsIngress(
            bind_address=settings.system_aip_bind_address, bind_port=settings.aip_domain_bind_port,
            trusted_proxies=settings.trusted_proxies, proxy_protocol=settings.aip_proxy_protocol,
        )
    state.system_aip = SystemAipRuntime(settings, state.database, state.chat.model_client, state.service.vault,
                                        heartbeat=state.amp_heartbeat, ingress=state.aip_ingress)
    state.system_registration = SystemRegistrationRuntime(settings, state.system_aip)
    state.platform_certificate = PlatformCertificate(state.database, settings)
    state.entity_lifecycle = EntityLifecycleService(
        state.database, settings, state.service.identity_registration, ConversationIdentityRepository())
    transport = PeerTransport(lambda: state.personal_aip, lambda: state.dialogues)
    state.dialogues = AgentDialogues(state.database, state.chat, transport=transport)
    state.personal_aip = PersonalAipRuntime(
        settings, state.chat, heartbeat=state.amp_heartbeat, ingress=state.aip_ingress,
        peer_dialogues=PeerDialogueTasks(state.dialogues, settings), turn_execution=state.chat.turn_execution,
    )
