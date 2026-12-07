"""Apply resource policies and keep the host limits consistent with saved settings."""
import asyncio

from fastapi import HTTPException

from avatar.core.execution import finish_on_cancel
from avatar.core.resource_limits import ServiceLimits


class ResourceSettingsService:
    def __init__(self, settings, controller, sandbox):
        self.settings = settings
        self.controller = controller
        self.sandbox = sandbox

    async def save(self, body):
        controller = self.controller
        async def apply_and_save(sample):
            old=controller.policy;backend=ServiceLimits();applied=None
            if body.enforce_systemd or old.enforce_systemd:
                try:applied=await asyncio.to_thread(backend.apply,body,sample)
                except HTTPException as error:
                    if getattr(error,'system_limit_changed',False):
                        controller.enforcement={'mode':'unconfirmed','error':str(error.detail)}
                        controller.update(await asyncio.to_thread(controller.sampler))
                    raise
            try:
                await asyncio.to_thread(self.settings.save_setting, 'rag_resource_policy', body.model_dump_json())
            except Exception:
                if applied:
                    try:controller.enforcement=await asyncio.to_thread(backend.apply,old,sample)
                    except HTTPException:controller.enforcement={'mode':'unconfirmed','error':'配置未保存，系统限制回滚结果未确认'}
                raise
            controller.policy=body;controller.update(sample)
            if body.sandbox is not None:
                self.sandbox.configure(body.sandbox)
            if applied:controller.enforcement=applied
        async with controller.settings_lock:
            if body.sandbox is None:
                body = body.model_copy(update={'sandbox': controller.policy.sandbox})
            elif 'concurrency' not in body.sandbox.model_fields_set and controller.policy.sandbox is not None:
                # Older clients omit the global field when saving unrelated sandbox settings.
                sandbox = body.sandbox.model_copy(update={'concurrency': controller.policy.sandbox.concurrency})
                body = body.model_copy(update={'sandbox': sandbox})
            sample=await asyncio.to_thread(controller.sampler)
            await finish_on_cancel(apply_and_save(sample))
        return controller.status()
