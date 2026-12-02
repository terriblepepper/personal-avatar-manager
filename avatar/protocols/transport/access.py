"""Publish WIT access events from the platform's authenticated Direct RPC path."""
import logging

from wit.acps.aip.direct import (
    DIRECT_ACCESS_EVENT_HOOK,
    BaseDirectPartnerComponent,
    DirectAccessEvent,
)
from wit.acps.identity import current_local_entity, use_local_entity


async def publish_access(ctx, entity, direction, peer_aic, command, outcome, error=None):
    task_id = command.get('taskId')
    if not isinstance(task_id, str) or not 0 < len(task_id) <= 256:
        task_id = ''
    operation = command.get('command')
    if operation not in ('start', 'continue', 'get', 'complete', 'cancel'):
        operation = 'rpc'
    event = DirectAccessEvent(direction, operation, task_id, peer_aic, outcome, error, entity.aic)
    try:
        with use_local_entity(entity):
            await ctx.broadcast(DIRECT_ACCESS_EVENT_HOOK, event)
    except Exception as exc:
        logging.getLogger(__name__).warning('WIT 访问日志写入失败（%s）', type(exc).__name__)


class DirectAccessContext:
    async def _setup(self, ctx):
        await super()._setup(ctx)
        self._access_context = ctx

    async def _teardown(self, ctx):
        self._access_context = None
        await super()._teardown(ctx)


class LoggedDirectPartnerComponent(DirectAccessContext, BaseDirectPartnerComponent):
    async def _handle(self, command, *, context):
        entity = current_local_entity()
        try:
            result = await self._dispatch_command(command, context=context)
        except Exception as exc:
            if entity is not None:
                await publish_access(self._access_context, entity, 'inbound', context.peer_aic,
                                     command, 'error', type(exc).__name__)
            raise
        if entity is not None:
            await publish_access(self._access_context, entity, 'inbound', context.peer_aic, command, 'success')
        return result
