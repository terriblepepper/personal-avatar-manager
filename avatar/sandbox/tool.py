"""Execute authorized Python and Bash steps in a workspace exclusive to this run."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from avatar.core.db import now
from avatar.core.artifact_limits import MAX_SOURCE_BYTES
from avatar.core.resource_budget import SandboxBudget
from avatar.core.execution import AgentNeedsInput, check_execution, current_tool_call, finish_on_cancel, run_blocking, sandbox_checkpoint
from avatar.sandbox.bash_policy import validate_bash
from avatar.sandbox.effects import SandboxEffects, file_versions, https_versions
from avatar.sandbox.https_inputs import configured_resources
from avatar.sandbox.backend import SandboxExecutionError


class SandboxInputs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    input_file_ids: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        default_factory=list, max_length=511, description='本轮已授权原件的真实 ID。文件放在 inputs/<ID>/<文件名>。')
    https_inputs: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=2, description='运维授权的只读 HTTPS 资源名称，文件位于 https/<名称>。沙箱内无网络权限。')


class PythonArguments(SandboxInputs):
    code: str = Field(min_length=1, max_length=24000, description='在隔离环境运行的 Python 源码。产物写入 outputs/。')


class BashArguments(SandboxInputs):
    command: str = Field(min_length=1, max_length=16000, description='离线 Bash 文件处理命令。交付物写入工作区 outputs/。')
    workdir: str = Field(default='.', min_length=1, max_length=4096, description='工作区内的命令起始目录。')


class AtomicSandbox:
    def __init__(self, sandbox, config, *, owner, conversation, caller=None, parent=None, inputs=None, inputs_by_id=None, progress=None):
        self.sandbox = sandbox
        self.config = config
        self.scope = [owner, caller or owner, conversation, parent]
        self.inputs = inputs
        self.inputs_by_id = inputs_by_id
        self.progress = progress
        self.store = config.get('_run_store')
        self.journal = None
        self.local_receipts = []
        self.outputs = config.setdefault('_generated_files', [])
        self.generated = {}
        self.session = None
        self.run_id = getattr(self.store, 'run_id', None) or uuid4().hex
        self.lock = asyncio.Lock()
        self.sources = config.setdefault('_sandbox_sources', [])
        self.start_failures = 0

    async def aclose(self, *, completed=True):
        session, self.session = self.session, None
        if session is not None:
            await finish_on_cancel(session.aclose(completed=completed))

    def arguments_schema(self, model=PythonArguments):
        schema = model.model_json_schema()
        try:
            names = sorted(configured_resources()) if self.config.get('_sandbox_https_enabled', True) else []
        except ValueError:
            names = []
        if names:
            schema['properties']['https_inputs']['items']['enum'] = names
        else:
            del schema['properties']['https_inputs']
        return schema

    @property
    def receipts(self):
        return self.journal.receipts if self.journal else self.local_receipts

    def _catalog(self, ids):
        inputs = self.inputs_by_id(ids) if self.inputs_by_id is not None else self.inputs()
        return {**inputs, **self.generated}

    def _verify(self, sources, catalog=None):
        check_execution()
        if any(source['skill'] is not None for source in sources):
            raise HTTPException(409, '旧技能脚本的运行授权已撤回，不能使用原回执')
        urls = {name for source in sources for name in source['https']}
        if urls and not self.config.get('_sandbox_https_enabled', True):
            raise HTTPException(409, '当前会话未授权使用沙箱 HTTPS 资源')
        ids = {fid for source in sources for fid in source['files']}
        files = file_versions(catalog if catalog is not None else self._catalog(ids), ids) if ids else {}
        resources = https_versions(urls)
        for source in sources:
            if not (source['files'].items() <= files.items() and source['https'].items() <= resources.items()):
                raise HTTPException(409, '沙箱原件或资源授权已改变，未使用结果')

    def validate(self, current=None):
        if self.journal:
            self.journal.check_current()
        sources = [receipt['sources'] for receipt in self.receipts]
        if current is not None:
            sources.append(current)
        if sources:
            self._verify(sources)

    def _adopt(self, files):
        known = {item['id'] for item in self.outputs}
        for item in files:
            fid, name, data = item['id'], item['filename'], item['data']
            self.generated[fid] = {'path': f'inputs/{fid}/{Path(name).name}', 'read': lambda data=data: data}
            if fid not in known:
                self.outputs.append(item)

    async def restore(self):
        if self.store is None:
            return
        if self.journal is not None:
            if (self.journal.state or {}).get('in_flight'):
                raise AgentNeedsInput.from_context('上次沙箱操作结果未确认，已暂停等待核对', self.config)
            return
        checkpoint = sandbox_checkpoint(self.config.get('_agent_checkpoint'))
        self.journal = await run_blocking(SandboxEffects, self.store, self.scope, checkpoint)
        if not self.receipts:
            return
        saved = {item['id'] for item in self.config.get('_agent_saved_files', ())}
        persisted = set(self.config.get('_agent_persisted_file_ids', ()))
        def recover():
            self.journal.check_current()
            ids = {identifier for receipt in self.receipts for identifier in receipt['sources']['files']}
            catalog = self._catalog(ids) if ids else {}
            return self.journal.restore(catalog, lambda source: self._verify([source], catalog), saved, persisted)
        records, files = await run_blocking(recover)
        self._adopt(files)
        self.config['_validate_sandbox'] = self.validate
        if any(record['status'] == 'success' for record in records):
            self.config['_sandbox_succeeded'] = True

    async def execute(self, arguments: PythonArguments | BashArguments):
        async with self.lock:
            try:
                return await self._execute(arguments)
            except BaseException:
                await self.aclose(completed=False)
                raise

    async def _execute(self, arguments):
        await self.restore()
        bash = isinstance(arguments, BashArguments)
        if bash:
            validate_bash(arguments.command, arguments.workdir)
            label, kind, source = '受限 Bash 沙箱', 'bash', arguments.command
            command = [kind, source, arguments.workdir]
            resources = {}
        else:
            if not arguments.code.strip():
                raise ValueError('Python 代码不能为空')
            label, kind, source = 'Python 沙箱', 'python', arguments.code
            command = [kind, source]
            resources = {'__task__.py': source.encode()}
        ids = sorted(set(arguments.input_file_ids))
        https = arguments.https_inputs
        if https and (not self.config.get('_sandbox_https_enabled', True) or
                      any(name not in configured_resources() for name in https) or len(set(https)) != len(https)):
            raise ValueError('请求的 HTTPS 资源超出本轮授权')
        if len(ids) + len(https) > 511:
            raise ValueError('沙箱输入超过 512 个文件')

        def prepare():
            if self.receipts or ids or https:
                self.validate()
            upload_ids = set(ids)
            if self.session is None and hasattr(self.sandbox, 'open_session'):
                # Only confirmed artifacts survive a pause; their IDs remain stable in the new workspace.
                for receipt in self.receipts:
                    upload_ids.update(item['id'] for item in receipt['record'].get('outputs', ()))
            catalog = self._catalog(upload_ids) if upload_ids else {}
            if any(fid not in catalog for fid in ids):
                raise ValueError('脚本请求了未授权文件，请使用当前可见的文件 ID')
            budget = getattr(self.sandbox, 'policy', None) or SandboxBudget()
            return {'skill': None, 'skill_version': None, 'https': https_versions(https),
                    'files': file_versions(catalog, sorted(upload_ids), resources, budget.storage_bytes - len(source.encode()))}

        if https:
            command.append(sorted(https))
        # Keep the same fingerprint as earlier confirmed direct-code actions after migration.
        token = sha256(json.dumps([command, [], ids], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        checkpoint = sandbox_checkpoint(self.config.get('_agent_checkpoint'))
        invocation = None
        if call := current_tool_call.get():
            step, call_id, replay = call
            invocation = f'{step}:{call_id}'
            if replay and self.journal:
                receipt = next((item for item in self.receipts
                                if item['token'] == token and item.get('invocation') == invocation), None)
                if receipt:
                    await run_blocking(self.validate)
                    return self.journal.read_record(receipt)

        prior = {receipt['token'] for receipt in self.receipts} | set(checkpoint.get('sandbox_actions', ()))
        if token in prior:
            raise ValueError('相同沙箱操作已有回执，请复用已有结果或修改参数')
        start_failures = (self.journal.state or {}).get('start_failures', 0) if self.journal else self.start_failures
        if len(prior) + start_failures >= 24:
            raise ValueError('此任务已累计尝试二十四次沙箱操作。请复用已有结果或改用其他工具。')
        sources = await run_blocking(prepare)
        if self.journal:
            await run_blocking(self.journal.claim, token, sources, invocation=invocation, action_kind=kind)
        self.config['_agent_checkpoint'] = {**checkpoint, 'sandbox_attempted': True,
                                            'sandbox_actions': sorted(prior | {token})}

        def authorize():
            self.validate(sources)

        if source not in self.sources:
            self.sources.append(source)
        activity = {'type': 'tool', 'id': uuid4().hex, 'group': 'sandbox', 'name': label}
        if self.progress:
            info = {'input_count': len(ids)}
            project = self.config.get('_sandbox_source_preview')
            if project and (preview := project(source)):
                info['source_preview'] = True
                info['command' if bash else 'code'] = preview
            self.progress({**activity, 'status': 'running', 'input': info,
                           'steps': [{'time': now(), 'message': '正在运行' + label}]})
            self.progress({'type': 'status', 'stage': 'skill_execution', 'message': '正在运行' + label})
        started = False
        try:
            await run_blocking(authorize)
            if hasattr(self.sandbox, 'open_session'):
                if self.session is None:
                    self.session = await self.sandbox.open_session(self.scope[1], self.run_id)
                await self.session.sync_inputs(resources, https_inputs=https)
                started = True
                if bash:
                    result = await self.session.run_bash(source, workdir=arguments.workdir, authorize=authorize)
                else:
                    result = await self.session.run_python('__task__.py', [], authorize=authorize)
            elif not bash:
                started = True
                result = await self.sandbox.execute(self.scope[1], resources, '__task__.py', [],
                                                    https_inputs=https, authorize=authorize)
            else:
                raise SandboxExecutionError('当前执行器未提供受限 Bash')
        except (SandboxExecutionError, ValueError) as exc:
            await self.aclose(completed=False)
            result = {'status': 'error', 'error': str(exc)[:2000]}
        except (RuntimeError, OSError) as exc:
            await self.aclose(completed=False)
            if self.journal and started:
                raise AgentNeedsInput.from_context('沙箱操作未返回可确认的结果，已暂停等待核对', self.config) from exc
            result = {'status': 'error', 'error': str(exc)[:2000]}
        await run_blocking(authorize)
        files = result.get('files', ()) if result['status'] == 'success' else ()
        size = sum(sum(receipt['sizes']) for receipt in self.receipts) + sum(len(item['data']) for item in files)
        if size > MAX_SOURCE_BYTES or (files and not self.scope[3]):
            message = '单次会话交付的生成文件合计不能超过 100 MiB' if self.scope[3] else '当前通道不支持保存生成文件'
            result = {'status': 'error', 'error': message}
            files = ()
            await self.aclose(completed=False)
        files = [{**file, 'id': str(uuid4())} for file in files]
        record = {'name': label, 'status': result['status'], 'error': result.get('error', ''),
                  'outputs': [{'id': item['id'], 'filename': item['filename']} for item in files]}
        if 'exit_code' in result:
            record['exit_code'] = result['exit_code']
        for field in ('stdout', 'stderr'):
            value = result.get(field, '')
            record[field] = '\n'.join(map(str, value)) if isinstance(value, list) else value
        if self.journal:
            try:
                if started:
                    await run_blocking(self.journal.confirm, token, record, files, None)
                else:
                    await run_blocking(self.journal.abandon_unstarted, token)
            except HTTPException:
                raise
            except Exception as exc:
                raise AgentNeedsInput.from_context('沙箱回执未能确认，已暂停等待核对', self.config) from exc
        elif started:
            self.local_receipts.append({'token': token, 'action_kind': kind, 'sources': sources, 'record': record,
                                        'sizes': [len(item['data']) for item in files]})
        if not started:
            self.start_failures += 1
            self.config['_agent_checkpoint']['sandbox_actions'] = sorted(prior)
        self._adopt(files)
        self.config['_validate_sandbox'] = self.validate
        if result['status'] == 'success':
            self.config['_sandbox_succeeded'] = True
        if self.progress:
            self.progress({**activity, 'status': 'completed' if result['status'] == 'success' else 'error',
                           'output': {'status': result['status'], 'file_count': len(files)}})
        return record
