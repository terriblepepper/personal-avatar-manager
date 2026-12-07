"""Authenticated system management requests, using PostgreSQL and signed AMP."""
from wit.acps.aip.direct import DirectRpcError
from wit.acps.amp.emitter import EMITTER
from wit.acps.identity import current_local_entity
from wit_acps_amp.component import TASK_AUDIT
from wit_acps_task_runtime.authorization import AipAuthorization

from avatar.protocols.tasks.store import SystemTaskStore
from avatar.protocols.transport.access import LoggedDirectPartnerComponent
from avatar.runtime.ops_repository import SystemManagementRepository


class SystemPartnerHandler(LoggedDirectPartnerComponent):
    name = 'system-management-partner'
    requires = (TASK_AUDIT, EMITTER)

    def __init__(self, directory, aic, management, **kwargs):
        super().__init__(**kwargs)
        self.directory, self.aic, self.management = directory, aic, management

    async def _setup(self, ctx):
        await super()._setup(ctx)
        emitter = ctx.get(EMITTER)

        async def audit_decision(body):
            await emitter.emit_audit(body.model_dump(by_alias=True, exclude_none=True))

        authorization = AipAuthorization(directory=self.directory, audit=audit_decision)
        self.tasks = SystemTaskStore(self.management, self.aic, ctx.get(TASK_AUDIT), authorization,
                                     repository=SystemManagementRepository(self.management.database, self.aic))
        await ctx.effect(lambda: self.tasks.close, label='system-management-tasks')
        await self.tasks.open()

    async def _dispatch_command(self, command, *, context):
        entity = current_local_entity()
        if entity is None or entity.aic != self.aic or entity.aic != context.local_aic or command.get('senderId') != context.peer_aic:
            raise DirectRpcError({'code': -32003, 'message': '系统管理 RPC 必须通过真实 mTLS 连接访问'})
        try:
            if await self.directory.select(entity.aic) != entity:
                raise ValueError('本地身份已在接入后更新')
        except Exception:
            raise DirectRpcError({'code': -32003, 'message': '当前证书状态未能核验，请稍后重试'}) from None
        return await self.tasks.execute(command, context)
