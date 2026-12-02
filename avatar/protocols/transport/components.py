"""Bind WIT ACPs services to a platform-owned local identity."""
from wit.acps.identity import current_local_entity, use_local_entity
from wit.components import WitComponent
from wit_acps_amp import AmpEmitterComponent
from wit_acps_identity import ENTITY_DIRECTORY
from wit_acps_task_runtime import TaskRuntimeComponent


class LocalEntityDirectoryComponent(WitComponent):
    name = 'avatar-local-entity-directory'
    provides = (ENTITY_DIRECTORY,)

    def __init__(self, directory):
        super().__init__()
        self.directory = directory

    async def setup(self, ctx):
        ctx.provide(ENTITY_DIRECTORY, self.directory)


class LocalAmpEmitter(AmpEmitterComponent):
    async def emit_audit(self, body, *, trace=None):
        selected = current_local_entity()
        if selected is not None and selected.aic != self.local_aic:
            raise ValueError('审计证书与当前容器身份不一致')
        # An async task may outlive the admission certificate.
        entity = await self.directory.select(self.local_aic)
        with use_local_entity(entity):
            return await super().emit_audit(body, trace=trace)


def install_task_components(agent, directory, aic, root, settings, runner, *, sample_interval=0):
    amp_config = {
        'store': 'file',
        'log_dir': str((root / 'amp-logs').resolve()),
        'multi_entity': True,
        'sample_interval': sample_interval,
    }
    if sample_interval:
        amp_config['local_aic'] = aic
    if settings.amp_kafka_brokers:
        amp_config['kafka_brokers'] = list(settings.amp_kafka_brokers)
    amp = LocalAmpEmitter.from_config(amp_config)
    amp.local_aic = aic
    agent.install(LocalEntityDirectoryComponent(directory), required=True)
    agent.install(amp, required=True)
    agent.install(runner, required=True)
    agent.install(TaskRuntimeComponent.from_config({
        'state_dir': str((root / 'task-state').resolve()),
        'executor': 'service',
        'max_running': 8,
    }), required=True)


async def stop_entity_agent(agent, directory, aic):
    try:
        entity = await directory.select(aic)
    except Exception:
        # Always tear down the component graph and release its state lock.
        await agent.stop()
    else:
        with use_local_entity(entity):
            await agent.stop()
