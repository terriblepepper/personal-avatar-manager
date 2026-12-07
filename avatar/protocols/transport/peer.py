"""分身传输选择与 WIT Direct 适配：ACPS 优先，未就绪时使用明确授权的同平台内部通道。"""
import uuid
import json
import asyncio
import httpx
import logging
from psycopg_pool import PoolClosed
from avatar.protocols.transport.directory import CertificateStatusRateLimited
from fastapi import HTTPException
from wit.acps.aip.base import AipContext
from wit.acps.aip.direct import DIRECT_LEADER
from wit.acps.identity import use_local_entity
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import account_database_access
from avatar.core.db import now
from avatar.core.execution import AgentNeedsInput, run_blocking
from avatar.protocols.transport.endpoints import entity_oidc_identity
from avatar.protocols.repository import WireRepository
from avatar.protocols.transport.delegated import record_command, record_result


from avatar.contracts.ports import PeerEndpointUnavailable


# endpoint 只来自已启动、核验 ACS 的运行时，不接受模型或用户指定地址。
class PeerAcpsTransport:
    def __init__(self, runtime, *, wire_id=None):
        self._runtime, self.wire_id = runtime, wire_id

    @property
    def runtime(self):
        return self._runtime() if callable(self._runtime) else self._runtime

    def ready(self,left,right):
        """只检查真实共享入口是否已装载双方身份；不以 Demo AIC 或磁盘文件冒充上线。"""
        return all((instance := self.runtime.instances.get(uid)) and instance[2] and instance[2].serving for uid in (left,right))

    async def send(self,job,leader_id,partner_id,operation,command_id):
        local=self.runtime.instances.get(leader_id);remote=self.runtime.instances.get(partner_id)
        if not self.ready(leader_id,partner_id):
            raise PeerEndpointUnavailable('分身 ACPS 证书或共享入口尚未就绪，尚未发出本轮调用')
        try:
            entity=await self.runtime.directories[leader_id].select(local[0])
        except CertificateStatusRateLimited:
            raise PeerEndpointUnavailable('证书平台状态校验限流，正在等待恢复；本轮尚未发送') from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code==429:
                raise PeerEndpointUnavailable('证书平台状态校验限流（HTTP 429），正在等待恢复；本轮尚未发送') from None
            raise

        command={'type':'task-command','id':command_id,'senderRole':'leader','senderId':local[0],
                 'mentions':[remote[0]],'command':operation,'taskId':job['id'],'sessionId':job['session_id'],
                 'dataItems':[{'type':'data','data':{'peerDialogueTask':job['id']}}] if operation in ('start','continue') else []}
        context=AipContext(local_aic=local[0],peer_aic=remote[0])
        def prepare():
            database = self.runtime.database
            use = database.read if operation == 'get' else database.write
            def reverse_fingerprint(key):
                with database.read(ServiceScope('Match a legacy sender timestamp to the reverse receipt')) as receipt_db:
                    return WireRepository.reverse_fingerprint(receipt_db, key)
            with account_database_access(leader_id), use(AccountScope(leader_id)) as db:
                owner = entity_oidc_identity(self.runtime.settings, leader_id, db=db)
                command['commandParams']={'requester':{'id':owner['keycloakSubject'],'issuer':owner['keycloakIssuer']}}
                if operation == 'get':
                    return dict(command, sentAt=now())
                return record_command(db, leader_id, command, context, reverse_fingerprint=reverse_fingerprint)
        command = await run_blocking(prepare)
        with use_local_entity(entity):
            method=getattr(local[1].context.get(DIRECT_LEADER),{'start':'start_task','continue':'continue_task','complete':'complete_task','cancel':'cancel_task','get':'get_task'}[operation])
            result = await method(command,context=context,endpoint=remote[3])
        if result.get('taskId') != job['id'] or result.get('sessionId') != job['session_id'] or result.get('groupId') != context.group_id:
            raise HTTPException(502,'对端响应的任务或会话与原命令不一致')
        if operation != 'get' or result['status']['state'] not in ('accepted','working'):
            try:
                await run_blocking(record_result,self.runtime.database,leader_id,context,result)
            except PoolClosed:
                logging.getLogger(__name__).warning('PostgreSQL pool closed after peer acknowledged a command')
        return result

    async def exchange(self,job,leader_id,partner_id):
        def command_scope():
            aics = {job.get('user_id'): job.get('own_aic'), job.get('target_user_id'): job.get('target_aic')}
            with account_database_access(partner_id), self.runtime.database.read(AccountScope(partner_id)) as db:
                command_id = self.wire_id(db, job, partner_id)
                first = WireRepository.first_command(
                    db, partner_id, (aics.get(partner_id), aics.get(leader_id), job['id'], job['session_id']),
                )
            operation = 'start' if not first or first['command_id'] == command_id else 'continue'
            return command_id, operation
        command_id, operation = await run_blocking(command_scope)
        checkpoint=json.loads(job.get('agent_checkpoint') or '{}')
        if checkpoint.get('resume_wire') == command_id:
            result=await self.send(job,leader_id,partner_id,'get',uuid.uuid4().hex)
        else:
            result=await self.send(job,leader_id,partner_id,operation,command_id)
        try:
            async with asyncio.timeout(480):
                while result.get('status',{}).get('state') in ('accepted','working'):
                    await asyncio.sleep(1)
                    result=await self.send(job,leader_id,partner_id,'get',uuid.uuid4().hex)
        except TimeoutError:
            raise HTTPException(504,'ACPS 原任务结果未确认；不会自动重发，请稍后查询会话') from None
        if result.get('status',{}).get('state')=='awaiting-input':
            items=result['status'].get('dataItems',[])
            attempted=any(i.get('type')=='data' and isinstance(i.get('data'),dict) and i['data'].get('sandbox_attempted') is True for i in items)
            reason=next((item['text'] for item in items if item.get('type')=='text' and isinstance(item.get('text'),str)), '')
            return {'needs_input':reason or '等待当前分身的所有人处理','checkpoint':{'v':1,'sandbox_attempted':attempted}}
        if result.get('status',{}).get('state')!='awaiting-completion':
            items=result.get('status',{}).get('dataItems',[])+[i for p in result.get('products',[]) for i in p.get('dataItems',[])]
            detail='；'.join(i['text'] for i in items if i.get('type')=='text' and isinstance(i.get('text'),str))[:1000] if result.get('status',{}).get('state')=='failed' else ''
            timed_out=result.get('status',{}).get('state')=='failed' and any(i.get('type')=='data' and isinstance(i.get('data'),dict) and i['data'].get('peerReplyTimedOut') is True for i in items)
            raise HTTPException(504 if timed_out else 502,'ACPS 对方回复失败：'+detail if detail else 'ACPS 对方任务未返回完整发言；请核对任务状态后再继续')
        data=[i for p in result.get('products',[]) for i in p.get('dataItems',[])]
        return {'text':'\n'.join(i['text'] for i in data if i.get('type')=='text'),
                'usage':next((i['data'].get('usage') for i in data if i.get('type')=='data' and isinstance(i.get('data'),dict)),None),
                'task_action':next((i['data']['peerTaskAction'] for i in data if i.get('type')=='data' and isinstance(i.get('data'),dict) and 'peerTaskAction' in i['data']),None)}

    async def _control(self,job,left,right,operation):
        def started_directions():
            with self.runtime.database.read(ServiceScope('Read both verified directions of peer control')) as db:
                rows = WireRepository.control_directions(db, (left, right), job['id'], job['session_id'])
            return {(r['local_aic'], r['peer_aic']):r['state'] for r in rows}
        started = await run_blocking(started_directions)
        directions = {
            (job['target_aic'],job['own_aic']): (left,right),
            (job['own_aic'],job['target_aic']): (right,left),
        }
        if started.keys() - directions.keys():
            raise HTTPException(502,'已受理命令的身份与任务配对不一致，请核对协议记录')
        expected = 'completed' if operation == 'complete' else 'canceled'
        for pair,(leader,partner) in directions.items():
            if pair not in started or (operation=='complete' and started[pair] in ('failed','canceled')):
                continue
            command_id = str(uuid.uuid5(uuid.NAMESPACE_URL,job['id']+':'+operation+':'+leader))
            result = await self.send(job,leader,partner,operation,command_id)
            if (result.get('status',{}).get('state') != expected or
                result.get('taskId') != job['id'] or result.get('sessionId') != job['session_id']):
                raise HTTPException(502,'对端尚未确认当前任务的终态')

    async def complete(self,job,left,right):
        await self._control(job,left,right,'complete')

    async def cancel(self,job,left,right):
        await self._control(job,left,right,'cancel')


class PeerTransport:
    """同平台通信：发送前选择 ACPS 或已授权的内部通道，发送失败后绝不自动换通道重发。"""
    def __init__(self, runtime_provider, dialogue_provider):
        self._dialogues = dialogue_provider
        self.acps = PeerAcpsTransport(runtime_provider, wire_id=self.wire_id)

    @property
    def dialogues(self):
        return self._dialogues() if callable(self._dialogues) else self._dialogues

    def wire_id(self, db, task, owner):
        return self.dialogues.wire_id(db, task, owner)

    def check_peer_endpoint(self, left, right):
        return self.acps.ready(left, right)

    async def send_dialogue_turn(self, job, leader_id, partner_id):
        return await self.exchange(job, leader_id, partner_id)

    async def exchange(self,job,leader_id,partner_id):
        """内部调用仅接受库中已授权任务、固定双方及当前发言方，继续复用各方资料和额度隔离。"""
        checkpoint=json.loads(job.get('agent_checkpoint') or '{}')
        if checkpoint.get('unconfirmed_wire'):
            raise HTTPException(409,'原协议命令没有确认结果，请核对对端记录后结束当前任务')
        mode='acps' if self.acps.ready(leader_id,partner_id) else 'internal'
        if checkpoint.get('resume_wire') and mode!='acps':
            raise PeerEndpointUnavailable('正在等待原 ACPS 入口确认已接收命令')
        if mode=='internal' and job.get('transport_mode')=='acps' and job.get('status')=='awaiting_identity':
            raise PeerEndpointUnavailable('ACPS 入口尚未恢复，继续等待原通道，不改走内部传输')
        mode, current = await run_blocking(self.dialogues.prepare_peer_transport,
                                           job, leader_id, partner_id, mode, checkpoint)
        if mode=='acps':
            result=await self.acps.exchange(job,leader_id,partner_id)
        else:
            try:
                answer=await self.dialogues.executor.answer_peer(current,partner_id)
                result={'text':answer.text,'usage':answer.usage,'task_action':answer.task_action}
            except AgentNeedsInput as pause:
                result={'needs_input':str(pause),'checkpoint':pause.checkpoint}
        return {**result,'transport_mode':mode}

    async def complete(self,job,left,right):
        """仅有真实协议任务时发送完成命令，纯内部消息不等待证书控制命令。"""
        await self.acps.complete(job,left,right)

    async def cancel(self,job,left,right):
        """保留已发起 ACPS 任务的撤销流程，不将内部任务伪报为 ACPS 任务。"""
        await self.acps.cancel(job,left,right)
