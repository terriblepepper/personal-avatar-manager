"""Bind WIT ACPs services to a platform-owned local identity."""
from dataclasses import replace
from uuid import uuid7

from wit.acps.identity import current_local_entity, use_local_entity
from wit.components import WitComponent
from wit_acps_amp import AmpEmitterComponent
from wit_acps_amp.store import AmpLogFileStore
from wit_acps_identity import ENTITY_DIRECTORY

from avatar.protocols.transport.amp_kafka import PublishedAmpStore


class LocalEntityDirectoryComponent(WitComponent):
    name = 'avatar-local-entity-directory'
    provides = (ENTITY_DIRECTORY,)

    def __init__(self, directory):
        super().__init__()
        self.directory = directory

    async def setup(self, ctx):
        ctx.provide(ENTITY_DIRECTORY, self.directory)


class LocalAmpEmitter(AmpEmitterComponent):
    def _record(self, kind, body, trace):
        record = super()._record(kind, body, trace)
        # WIT signs the canonical document after this construction step.
        return replace(record, schema_version='2.3.0', log_id=str(uuid7()))

    async def emit_audit(self, body, *, trace=None):
        selected = current_local_entity()
        if selected is not None and selected.aic != self.local_aic:
            raise ValueError('审计证书与当前容器身份不一致')
        # An async task may outlive the admission certificate.
        entity = await self.directory.select(self.local_aic)
        with use_local_entity(entity):
            return await super().emit_audit(body, trace=trace)


def install_amp_components(agent, directory, aic, root, kafka):
    store = AmpLogFileStore(root / 'amp-logs')
    if kafka.brokers:
        store = PublishedAmpStore(store, kafka)
    amp = LocalAmpEmitter(store=store, multi_entity=True, directory=directory, sample_interval=0)
    amp.local_aic = aic
    agent.install(LocalEntityDirectoryComponent(directory), required=True)
    agent.install(amp, required=True)


async def stop_entity_agent(agent, directory, aic):
    try:
        entity = await directory.select(aic)
    except Exception:
        # Always tear down the component graph and release its state lock.
        await agent.stop()
    else:
        with use_local_entity(entity):
            await agent.stop()
