"""Authenticated system management tasks served by the WIT Direct Partner."""
import asyncio
import logging
from collections import OrderedDict
from uuid import uuid4

from avatar.protocols.transport.access import LoggedDirectPartnerComponent
from wit.acps.aip.direct import DirectRpcError
from wit.acps.identity import current_local_entity
from wit.components import WitComponent
from wit_acps_task_runtime import TASK_RUNNER, TASK_RUNTIME, TaskReply, TaskRequest

from avatar.core.execution import run_blocking

log = logging.getLogger(__name__)


def question(prompt):
    return prompt if isinstance(prompt, str) else prompt.query or prompt.skillId


class SystemTaskRunnerComponent(WitComponent):
    name = 'system-management-runner'
    provides = (TASK_RUNNER,)

    def __init__(self, management):
        self.management = management
        self.limit = asyncio.Semaphore(8)
        self.histories = OrderedDict()

    async def setup(self, ctx):
        ctx.provide(TASK_RUNNER, self.run)

    def history(self, request):
        if request.thread_id in self.histories:
            return self.histories[request.thread_id]
        # After restart or cache eviction, recover the last completed turn from the persisted task.
        previous = request.previous
        products = previous.get('products', [])
        if products:
            for command in reversed(previous.get('commandHistory', [])[:-1]):
                if command['command'] in ('start', 'continue'):
                    prior = self.management.prompt(command.get('dataItems'))
                    for item in products[-1]['dataItems']:
                        if item['type'] == 'data':
                            return [{'role': 'user', 'content': question(prior)},
                                    {'role': 'assistant', 'content': item['data']['text'][:1500]}]
                    break
        return []

    async def run(self, request: TaskRequest) -> TaskReply:
        service = self.management
        try:
            prompt = service.prompt(request.command.get('dataItems'))
        except ValueError as error:
            return TaskReply('rejected', [{'type': 'text', 'text': str(error)}])
        history = self.history(request)
        try:
            async with asyncio.timeout(120), self.limit:
                config = await run_blocking(service.model)
                if config:
                    data = await service.answer(prompt, config, history)
                else:
                    data = await run_blocking(service.execute, service.rule(prompt))
        except Exception as error:
            log.warning('系统管理任务执行失败（%s）', type(error).__name__)
            return TaskReply.fail('本轮未能生成回复，请重新发起任务')

        self.histories[request.thread_id] = history[-4:] + [
            {'role': 'user', 'content': question(prompt)},
            {'role': 'assistant', 'content': data['text'][:1500]},
        ]
        self.histories.move_to_end(request.thread_id)
        if len(self.histories) > 128:
            self.histories.popitem(last=False)
        text = data['text']
        if data.get('links'):
            text += '\n' + '\n'.join(f'{label}：{url}' for label, url in data['links'].items())
        return TaskReply(products=[{'id': uuid4().hex, 'dataItems': [
            {'type': 'text', 'text': text}, {'type': 'data', 'data': data},
        ]}])


class SystemPartnerHandler(LoggedDirectPartnerComponent):
    name = 'system-management-partner'
    requires = (TASK_RUNTIME,)

    def __init__(self, admission_directory, **kwargs):
        super().__init__(**kwargs)
        self.admission_directory = admission_directory

    async def _setup(self, ctx):
        self.task_runtime = ctx.get(TASK_RUNTIME)

    async def _dispatch_command(self, command, *, context):
        entity = current_local_entity()
        if entity is None or entity.aic != context.local_aic or command.get('senderId') != context.peer_aic:
            raise DirectRpcError({'code': -32003, 'message': '系统管理 RPC 必须通过真实 mTLS 连接访问'})
        try:
            if await self.admission_directory.select(entity.aic) != entity:
                raise ValueError('本地身份已在接入后更新')
        except Exception:
            raise DirectRpcError({'code': -32003, 'message': '当前证书状态未能核验，请稍后重试'}) from None
        return await self.task_runtime.execute(command, context)
