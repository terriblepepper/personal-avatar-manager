"""按需工具授权、执行幂等和离线沙箱。"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from avatar.models.client import ModelClient
from avatar.core.execution import AgentNeedsInput
from avatar.core.resource_budget import SandboxBudget
from avatar.sandbox.pool import SandboxWarmPool
from avatar.sandbox.tool import AtomicSandbox, PythonArguments
from tests.support import (
    _react_probe_call,
    _react_probe_definition,
    _react_probe_receipt,
    _run_react_probe,
)


def session_backend(execute):
    async def open_session(owner, run_id):
        class Session:
            async def sync_inputs(self, resources, https_inputs=None):
                self.resources = resources

            async def run_python(self, script, args, *, authorize, on_start):
                authorize()
                on_start()
                return await execute(owner, self.resources, script, args)

            async def aclose(self, *, completed=True):
                pass

        return Session()

    return SimpleNamespace(open_session=open_session)


@pytest.mark.parametrize('exit_code', [None, 17], ids=['legacy-success', 'guest-error'])
def test_repeated_python_action_keeps_result(exit_code):
    from avatar.core.execution import current_tool_call

    calls=[]
    checkpoint={}
    files={'original':b'original'}
    async def execute(owner,resources,script,args,**kwargs):
        assert owner == 'visitor'
        calls.append(resources[script])
        if exit_code is None:
            return {'status':'success','stdout':['1986569672'],'files':[]}
        return {'status':'error','exit_code':exit_code,'stdout':['1986569672'],'stderr':['message'],'files':[]}
    def merge(patch, *, expected):
        assert checkpoint.get('sandbox')==expected['sandbox']
        checkpoint.update(patch)
    store=SimpleNamespace(load=lambda: checkpoint,merge=merge)
    runtime=session_backend(execute)
    def inputs():
        return {'original':{'path':'inputs/original/file.txt','read':lambda: files['original']}}
    def new_tool(config):
        return AtomicSandbox(runtime,config,owner='owner',caller='visitor',conversation='c1',inputs=inputs)
    args=PythonArguments(code='print(17348 * 114514)',input_file_ids=['original'])

    async def invoke(tool, step, call_id, replay=False):
        token=current_tool_call.set((step,call_id,replay))
        try:
            return await tool.execute(args)
        finally:
            current_tool_call.reset(token)

    config={'_run_store':store}
    async def run():
        receipt=await invoke(new_tool(config),1,'provider-call')
        assert receipt['stdout']=='1986569672'
        if exit_code is None:
            assert 'exit_code' not in receipt
        else:
            assert receipt['exit_code']==exit_code and receipt['stderr']=='message' and not receipt['outputs']
        resumed=new_tool({'_run_store':store})
        assert await invoke(resumed,1,'provider-call',replay=True)==receipt
        with pytest.raises(ValueError,match='已有回执'):
            await invoke(resumed,1,'provider-call')
        with pytest.raises(ValueError,match='已有回执'):
            await invoke(resumed,2,'provider-call',replay=True)
        files['original']=b'changed'
        with pytest.raises(HTTPException) as rejected:
            await invoke(resumed,1,'provider-call',replay=True)
        assert rejected.value.status_code==409
    asyncio.run(run())
    assert calls==[args.code.encode()]
    assert bool(config.get('_sandbox_succeeded')) == (exit_code is None) and config['_generated_files']==[]


def test_distinct_actions_stop_at_task_attempt_cap():
    calls=[]
    async def execute(owner,resources,script,args,**kwargs):
        calls.append(resources[script])
        return {'status':'success','stdout':'','files':[]}
    tool=AtomicSandbox(session_backend(execute),{},owner='owner',conversation='c1',inputs=dict)
    async def run():
        for index in range(24):
            await tool.execute(PythonArguments(code=f'print({index})'))
        with pytest.raises(ValueError,match='二十四次'):
            await tool.execute(PythonArguments(code='print(24)'))
    asyncio.run(run())
    assert len(calls)==24


@pytest.mark.parametrize('interrupted', ['execution', 'confirmation'])
def test_unknown_sandbox_operation_preserves_intent(interrupted):
    from avatar.conversation.loop.store import MemoryRunStore

    class Store(MemoryRunStore):
        def merge(self, patch, *, expected=None):
            if interrupted=='confirmation' and not patch['sandbox']['in_flight']:
                raise OSError('receipt write interrupted')
            super().merge(patch, expected=expected)

    store = Store()
    config = {'_run_store':store}
    runs = []

    async def execute(owner, resources, script, args, **kwargs):
        runs.append(resources[script])
        if interrupted=='execution':
            raise RuntimeError('sandbox result lost')
        return {'status':'success','stdout':'ok','files':[]}

    def sandbox(config):
        return AtomicSandbox(session_backend(execute),config,owner='owner',conversation='c1',inputs=dict)

    async def run():
        args = PythonArguments(code='print(1)')
        active = sandbox(config)
        with pytest.raises(AgentNeedsInput) as interrupted_operation:
            await active.execute(args)
        assert interrupted_operation.value.checkpoint['sandbox_attempted']
        assert store.load()['sandbox']['in_flight']
        assert not store.load()['sandbox']['receipts']
        with pytest.raises(AgentNeedsInput,match='上次沙箱操作结果未确认'):
            await active.execute(PythonArguments(code='print(2)'))
        with pytest.raises(AgentNeedsInput,match='上次沙箱操作结果未确认'):
            await sandbox({'_run_store':store}).execute(args)

    asyncio.run(run())
    assert runs==[b'print(1)']


def test_docker_long_socket_path_closes_directory_fd(tmp_path):
    import errno
    import os
    from unittest.mock import patch
    from avatar.core.config import Settings
    from avatar.sandbox import docker_backend

    async def check():
        settings = Settings(data_dir=tmp_path / ('d' * 105), sandbox_enabled=True)
        settings.sandbox_data_dir.mkdir(parents=True)
        backend = docker_backend.DockerBackend(settings)
        with patch.object(docker_backend, 'SandboxTransport', wraps=docker_backend.SandboxTransport) as transport:
            backend.connection()
            fd = backend.directory_fd
            assert transport.call_args.kwargs['uds'] == f'/proc/self/fd/{fd}/docker.sock'
            assert os.path.samefile(fd, settings.sandbox_data_dir)
        await backend.aclose()
        assert backend.directory_fd is None
        with pytest.raises(OSError) as exc:
            os.fstat(fd)
        assert exc.value.errno == errno.EBADF

    asyncio.run(check())


def test_docker_warm_lease_requires_confirmed_owner(tmp_path):
    import httpx
    from avatar.core.config import Settings
    from avatar.sandbox.backend import SandboxExecutionError
    from avatar.sandbox.docker_backend import DockerBackend, Box

    async def check():
        backend = DockerBackend(Settings(data_dir=tmp_path, sandbox_enabled=True))
        box = Box('9c83aac8-1d5a-4183-97c3-a36e30e7e1cc', 0)
        backend.control = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(409)),
                                            base_url='http://sandbox')
        with pytest.raises(SandboxExecutionError, match='租约'):
            await backend._claim(box, 'user', 'run', 120, backend.policy.timeout_seconds)
        assert not box.owner and not box.expires
        await backend.control.aclose()
        calls = []
        def handle(request):
            calls.append(request)
            if request.method == 'PUT':
                assert request.url.params['timeout_seconds'] == '300.0'
                return httpx.Response(204)
            if request.method == 'POST':
                import json
                assert json.loads(request.content)['timeout'] == 300
                return httpx.Response(504)
            return httpx.Response(204)
        backend.control = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='http://sandbox')
        policy = SandboxBudget(timeout_seconds=300)
        backend.configure(SandboxBudget(timeout_seconds=90))
        await backend._claim(box, 'user', 'run', 650, policy.timeout_seconds)
        assert box.expires and box.owner
        from avatar.sandbox.docker_backend import command
        with pytest.raises(SandboxExecutionError, match='300 秒'):
            await command(backend.control, box, ['run-report', 'script', 'nonce'], 'nonce', 300)
        await backend.control.aclose()
        def lost(request):
            if request.method == 'PUT':
                raise httpx.ReadError('lost claim')
            return httpx.Response(204 if request.headers.get('X-Avatar-Run') else 403)
        backend.control = httpx.AsyncClient(transport=httpx.MockTransport(lost), base_url='http://sandbox')
        unknown = Box(box.id, 0)
        with pytest.raises(httpx.ReadError):
            await backend._claim(unknown, 'user', 'run', 650, policy.timeout_seconds)
        assert not unknown.owner and unknown.pending_owner == box.owner
        await backend._destroy(unknown)
        await backend.aclose()
        assert backend.control is None
        await backend._destroy(unknown)

    asyncio.run(check())


def test_docker_rejects_unsafe_resources_and_cleans_accounts(tmp_path):
    from avatar.sandbox.limits import clear_staging, collect_inputs
    for name in ('../a', '/root', 'https/item', '_runtime/meta', 'x/../a', 'a\\b'):
        with pytest.raises(ValueError):
            collect_inputs({name: b'x'}, {}, 64*1024**2)
    data = b'x' * (9 * 1024**2)
    assert collect_inputs({'a': data}, {}, len(data)) == {'a': data}
    with pytest.raises(ValueError):
        collect_inputs({'a': data}, {'https/ref': b'x'}, len(data))
    root = tmp_path / 'workspaces'
    root.mkdir(mode=0o700)
    account = root / ('1' * 64)
    account.mkdir(mode=0o700)
    orphan = account / 'run-stale'
    orphan.mkdir(mode=0o700)
    (account / 'run-other').symlink_to(tmp_path)
    clear_staging(tmp_path)
    assert not orphan.exists() and (account / 'run-other').is_symlink()


def test_docker_streams_verified_input_and_detects_replacement(tmp_path):
    from avatar.files.conversation.resources import scan_input
    from avatar.sandbox.effects import file_versions
    from avatar.sandbox.docker_backend import verified_chunks

    original = tmp_path / 'original.txt'
    data = b'x' * (2 * 1024**2 + 1)
    original.write_bytes(data)

    def scan(limit, keep):
        with original.open('rb') as source:
            return scan_input(source, limit, keep=keep)

    resources = {}
    file_versions({'id': {'path': 'inputs/a', 'scan': scan}}, ['id'], resources, len(data))

    async def check():
        assert b''.join([block async for block in verified_chunks(resources['inputs/a'])]) == data
        original.write_bytes(b'y' * len(data))
        sent = 0
        with pytest.raises(HTTPException) as exc:
            async for chunk in verified_chunks(resources['inputs/a']):
                sent += len(chunk)
        assert exc.value.status_code == 409 and sent < len(data)
    asyncio.run(check())


def test_docker_stream_and_export_budgets():
    from avatar.sandbox import docker_backend as docker
    from avatar.sandbox.limits import MIB, validate_exported_files
    block = b'x' * MIB
    async def raw():
        for _ in range(31):
            yield block
    async def consume():
        async for _ in docker.BoundedStream(raw()):
            pass
    with pytest.raises(docker.SandboxExecutionError, match='30 MiB'):
        asyncio.run(consume())
    with pytest.raises(ValueError):
        validate_exported_files([('unsafe.sh', b'')], 32*MIB)
    assert len(validate_exported_files([('large.txt', block*31)], 32*MIB)[0]['data']) == 31*MIB
    with pytest.raises(docker.SandboxExecutionError):
        validate_exported_files([('a.txt', block*8)]*3, 23*MIB)


def test_live_sandbox_limits_apply_when_a_slot_is_granted():
    from avatar.core.resource_budget import SandboxBudget
    from avatar.sandbox.limits import SandboxConcurrencyLimiter

    async def run():
        from contextlib import AsyncExitStack
        old = SandboxBudget(concurrency=40)
        larger = SandboxBudget(concurrency=41, per_user=2, storage_mib=128)
        limiter = SandboxConcurrencyLimiter(old)
        async with AsyncExitStack() as slots:
            for n in range(40):
                assert await asyncio.wait_for(slots.enter_async_context(limiter.acquire(str(n))), 1) == old
            first, second = limiter.acquire('0'), limiter.acquire('extra')
            a = asyncio.create_task(first.__aenter__())
            b = asyncio.create_task(second.__aenter__())
            await asyncio.sleep(0)
            assert not a.done() and not b.done()
            limiter.configure(larger)
            assert await asyncio.wait_for(a, 1) == larger and not b.done()
            limiter.configure(SandboxBudget(concurrency=1))
            await first.__aexit__(None, None, None)
            await asyncio.sleep(0)
            assert not b.done()
        assert (await asyncio.wait_for(b, 1)).concurrency == 1
        waiting = asyncio.create_task(limiter.acquire('wait').__aenter__())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await second.__aexit__(None, None, None)
        limiter.configure(SandboxBudget(concurrency=2, per_user=1))
        async with limiter.acquire('a'):
            queued = limiter.acquire('a')
            same = asyncio.create_task(queued.__aenter__())
            await asyncio.sleep(0)
            async with limiter.acquire('b'):
                assert not same.done() and limiter.active == 2
        await asyncio.wait_for(same, 1)
        await queued.__aexit__(None, None, None)
        assert not limiter.accounts and not limiter.waiting and limiter.active == 0

    asyncio.run(run())


def test_docker_contract_and_error_outcomes(tmp_path, monkeypatch):
    from hashlib import sha256
    from uuid import uuid4
    import base64
    import json
    import httpx
    from avatar.core.config import Settings
    from avatar.sandbox import docker_backend as docker
    from avatar.sandbox.backend import SandboxExecutionError, SandboxUnavailable

    settings = Settings(data_dir=tmp_path, sandbox_enabled=True, sandbox_pool_enabled=False)
    backend = docker.DockerBackend(settings)
    sent, boxes, events = [], [], []
    disposed = []
    discard = backend.pool.discard
    def observe_discard(box, *, completed=False):
        disposed.append(completed)
        return discard(box, completed=completed)
    monkeypatch.setattr(backend.pool, 'discard', observe_discard)
    waiting = asyncio.Event()
    mode = 'success'
    output = bytearray(b'v1')
    destroyed = set()

    async def transport(request):
        path = request.url.path.strip('/').split('/')
        if path == ['boxes']:
            if mode == 'offline':
                raise httpx.ConnectError('refused')
            sent.append(json.loads(request.content))
            box = SimpleNamespace(id=str(uuid4()), writes=[])
            boxes.append(box)
            return httpx.Response(200, json={'id': box.id})
        box = next(b for b in boxes if b.id == path[1])
        if request.method == 'DELETE':
            assert box.id not in destroyed
            destroyed.add(box.id)
            return httpx.Response(204)
        assert len(request.headers['X-Avatar-Account']) == 64 and len(request.headers['X-Avatar-Run']) == 48
        if path[-1] == 'input':
            events.append('write')
            box.writes.append(request.url.params['path'])
            return httpx.Response(204)
        if path[-1] == 'output':
            assert request.url.params['path'] == 'result.txt'
            return httpx.Response(200, content=bytes(output))
        assert path[-1] == 'execute' and events[-1] == 'authorize'
        action, *arguments = json.loads(request.content)['argv']
        assert action in ('run-report', 'bash-report')
        nonce = arguments[1] if action == 'run-report' else arguments[2]
        if mode == 'api-unknown':
            return httpx.Response(502)
        if mode == 'lost':
            raise httpx.ReadError('lost')
        if mode == 'oom':
            return httpx.Response(507)
        if mode == 'wait':
            waiting.set()
            await asyncio.Event().wait()
        stdout = 'x'*(1024**2+1) if mode == 'oversize' else '6\n'
        stderr = ''
        listing = []
        if mode in ('delta','corrupt-file'):
            row = ['result.txt', len(output), sha256(output).hexdigest()]
            if mode == 'corrupt-file':
                row[2] = '0' * 64
            if output == b'v1':
                row.append(base64.b64encode(output).decode())
            listing.append(row)
        if mode != 'missing-frame':
            report = {'exit_code': 0, 'files': listing}
            if mode in ('user-nonzero', 'supervisor-failure', 'invalid-exit'):
                report = {'exit_code': False if mode == 'invalid-exit' else 17}
                stderr = 'diagnostic\n'
            if mode == 'reported-oom':
                report = {'error': 'oom'}
            stdout += f'\nAVATAR-REPORT-{nonce} '+json.dumps(report)+'\n'
        return httpx.Response(200, json={'stdout': stdout, 'stderr': stderr,
                                         'status': 17 if mode == 'supervisor-failure' else 0})

    backend.control = httpx.AsyncClient(transport=httpx.MockTransport(transport), base_url='http://sandbox')

    async def invoke(timeout=10):
        return await backend.execute('../account', {'task.py': b'print(6)'}, 'task.py', [],
                                     timeout=timeout, authorize=lambda: events.append('authorize'))

    async def check():
        nonlocal mode
        assert (await invoke())['stdout'] == ['6']
        assert not (settings.sandbox_data_dir / 'workspaces').exists()
        assert sent[0]['budget']['cpu'] == 1 and sent[0]['budget']['memory_mib'] == 512
        assert sent[0]['budget']['storage_mib'] == 5120
        assert 'volumes' not in sent[0] and 'env' not in sent[0]
        assert events == ['authorize', 'write', 'authorize', 'authorize']
        mode = 'offline'
        with pytest.raises(SandboxUnavailable):
            await invoke()
        mode = 'lost'
        with pytest.raises(RuntimeError, match='执行回执未确认') as lost:
            await invoke()
        assert not isinstance(lost.value, SandboxExecutionError)
        mode = 'api-unknown'
        with pytest.raises(RuntimeError, match='执行回执未确认'):
            await invoke()
        mode = 'missing-frame'
        with pytest.raises(RuntimeError, match='产物回执未确认'):
            await invoke()
        mode = 'corrupt-file'
        with pytest.raises(RuntimeError, match='产物.*回执未确认') as corrupted:
            await invoke()
        assert not isinstance(corrupted.value, SandboxExecutionError)
        for mode in ('supervisor-failure','invalid-exit'):
            with pytest.raises(RuntimeError, match='回执未确认') as unconfirmed:
                await invoke()
            assert not isinstance(unconfirmed.value, SandboxExecutionError)
        for mode in ('oom','reported-oom'):
            with pytest.raises(SandboxExecutionError, match='内存'):
                await invoke()
        mode = 'oversize'
        with pytest.raises(SandboxExecutionError, match='1 MiB'):
            await invoke()
        mode = 'wait'
        with pytest.raises(SandboxExecutionError, match='已终止'):
            await invoke(.05)
        waiting.clear()
        task = asyncio.create_task(invoke())
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        mode = 'delta'
        session = await backend.open_session('account', 'run')
        authorize = lambda: events.append('authorize')
        for expected in ([b'v1'], [], [b'v2']):
            if expected == []:
                mode = 'user-nonzero'
                failed = await session.run_python('step.py', [], authorize=authorize)
                assert failed == dict(status='error', exit_code=17, error='沙箱命令退出码 17',
                                      stdout=['6'], stderr=['diagnostic'], files=[])
                assert not session.closed
                mode = 'delta'
            if expected == [b'v2']:
                output[:] = b'v2'
            await session.sync_inputs({'step.py': b'pass', 'inputs/a': b'original'})
            step = await session.run_python('step.py', [], authorize=authorize)
            assert step['stdout'] == ['6'] and [f['data'] for f in step['files']] == expected
        assert boxes[-1].writes.count('inputs/a') == 1
        session.inputs['inputs/large'] = ('0'*64, session.policy.storage_bytes - 8)
        with pytest.raises(ValueError, match='存储'):
            await session.sync_inputs({'inputs/other': b'x'})
        assert not session.closed
        session.inputs.pop('inputs/large')
        assert len(set(boxes[-1].writes)) == 4
        mode = 'success'
        assert (await session.run_bash('printf 6', authorize=authorize))['stdout'] == ['6']
        original = b'original'
        verified = docker.VerifiedInput(len(original), lambda sink: sink.write(original), sha256(original).hexdigest())
        await session.sync_inputs({'inputs/new': verified})
        await session.sync_inputs({'inputs/new': verified})
        assert boxes[-1].writes.count('inputs/new') == 1
        assert not list(settings.sandbox_data_dir.glob('workspaces/*/run-*'))
        await session.aclose()
        assert not backend.tasks and not backend.limiter.accounts
        await backend.aclose()
        assert disposed == [True] + [False] * 12
        assert len(boxes) == 13 and destroyed == {b.id for b in boxes}

    asyncio.run(check())


@pytest.mark.parametrize('failed', ['python','bash'])
def test_docker_healthcheck_requires_successful_commands(failed, tmp_path):
    from avatar.core.config import Settings
    from avatar.sandbox.backend import SandboxExecutionError
    from avatar.sandbox.docker_backend import DockerBackend

    backend = DockerBackend(Settings(data_dir=tmp_path, sandbox_pool_enabled=False))
    session = SimpleNamespace(sync_inputs=AsyncMock(), aclose=AsyncMock(), run_python=AsyncMock(return_value={
        'status':'error' if failed=='python' else 'success', 'stdout':['6'], 'files':[{'filename':'probe.txt','data':b'avatar'}],
    }), run_bash=AsyncMock(return_value={'status':'error' if failed=='bash' else 'success', 'stdout':['avatar'], 'files':[]}))
    backend.open_session = AsyncMock(return_value=session)
    with pytest.raises(SandboxExecutionError, match='自检失败'):
        asyncio.run(backend.healthcheck())
    session.aclose.assert_awaited_once_with(completed=False)


def test_tool_arguments_accept_only_integral_numeric_offsets():
    from pydantic import ValidationError
    from avatar.conversation.loop.context import ReceiptArguments
    from avatar.conversation.tools.material_delivery import FindMaterial
    from avatar.conversation.tools.html_revision import SourceEdit

    assert ReceiptArguments(receipt=0.0).receipt == 0
    assert FindMaterial(offset=2.0).offset == 2
    assert SourceEdit(old=' a ', new=' b ', offset=1.0).old == ' a '
    for offset in (True, '1', 1.3, float('inf')):
        with pytest.raises(ValidationError):
            FindMaterial(offset=offset)


def test_reply_gate_keeps_api_examples_and_rejects_private_downloads():
    from avatar.conversation.tools.material_delivery import valid_reply

    assert valid_reply('例如 GET /api/users', ())
    assert valid_reply('~~~js\nconst s = "blob:example"\n~~~', ())
    assert not valid_reply('~~~\n/api/conversations/session/files/original\n~~~', ())
    assert not valid_reply('[原件](sandbox:/a.txt)', ())


def test_peer_task_controls_and_explicit_binary_attachment_disclosure():
    from avatar.conversation.agent_loop import run_agent
    from avatar.conversation.collaboration.tools import TASK_TOOLS, task_tool_result
    from avatar.conversation.loop.entry_tools import EntryToolContext, bind_entry_tools
    from avatar.sandbox.tool import AtomicSandbox

    async def run(task, filename):
        args = {'who':'target', 'content':'', 'reason':'请选择报告格式', 'options':['PDF', 'HTML']}

        async def stream(settings, *_):
            active = {tool['name'] for tool in settings['_tools']}
            assert {'list_avatars', 'application_status'} <= active
            assert ('ask_user' not in active) == task
            assert ({'run_python','run_bash'} <= active) == filename.endswith(('.zip', '.csv'))
            if task:
                assert active.intersection({'send_message','end_task','wait_for_user'}) == {
                    'send_message','end_task','wait_for_user'}
                yield _react_probe_receipt(_react_probe_call('wait','wait_for_user',args))
            else:
                yield {'type':'delta','text':'完成。'}
                yield _react_probe_receipt(reason='stop')

        rag = SimpleNamespace(validate=lambda _:None)
        chat = SimpleNamespace(rag=rag, model_client=SimpleNamespace(stream=stream))
        rag.chat = chat
        config = {'context_tokens':32768, **({'_tools':TASK_TOOLS} if task else {})}

        def sandbox(inputs):
            return AtomicSandbox(None, config, owner='owner', conversation='session', inputs=inputs)

        context = await bind_entry_tools(chat, (config,'key','测试',[]),
            EntryToolContext('owner','aic',{'id':'session'},[{'filename':filename, 'content_type':'text/csv' if filename.endswith('.csv') else ''}]),
            sandbox=sandbox, directory_reply=lambda *_:'', status=lambda:'')
        result = await run_agent(rag,context,'测试')
        if task:
            _, state, reason, required, action = task_tool_result(result.tool_calls)
            assert (state, required) == ('awaiting_input', 2)
            assert 'PDF' in reason and action['arguments']['options'] == ['PDF','HTML']

    asyncio.run(run(True, 'data.zip'))
    asyncio.run(run(True, 'data.csv'))
    asyncio.run(run(False, 'data.txt'))


def test_v2_old_pending_batch_requires_safety_review():
    from avatar.conversation.loop.runtime import resume_safe

    state = {'schema_version':2, 'phase':'running', 'pending_batch':{'assistant':{'tool_calls':[
        _react_probe_call('pending', 'send_material', {'file_id':'original'}),
    ]}}}
    assert not resume_safe(state, automatic=True)
    assert resume_safe({**state, 'pending_batch':None})
    archived = {**state, 'pending_batch':{'ref':'react-batch-legacy'}}
    assert not resume_safe(archived, automatic=True)
    assert not resume_safe(archived, automatic=True, read_batch=lambda _:json.dumps(state['pending_batch']))
    current = {'assistant':{'tool_calls':[_react_probe_call('pending','deliver_materials',{'file_ids':['original']})]}}
    assert resume_safe(archived, automatic=True, read_batch=lambda _:json.dumps(current))


def test_independent_read_tools_overlap_with_receipts_in_call_order():
    requests = []
    in_flight = set()
    both = asyncio.Event()
    config = {'context_tokens':32768, '_entry_tools':[_react_probe_definition('search_materials')]}

    async def execute(name, args):
        in_flight.add(args['query'])
        if len(in_flight) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        return {'evidence':args['query']}

    async def stream(settings, key, system, history, message):
        requests.append(history)
        if len(requests) == 1:
            yield _react_probe_receipt(_react_probe_call('first','search_materials',{'query':'甲'}),
                                       _react_probe_call('second','search_materials',{'query':'乙'}))
        else:
            assert [row['tool_call_id'] for row in history if row['role']=='tool'] == ['first','second']
            yield {'type':'delta', 'text':'已完成'}
            yield _react_probe_receipt(reason='stop')

    config['_execute_entry_tool'] = execute
    assert asyncio.run(_run_react_probe(stream, config)).text == '已完成'


def test_sandbox_start_failure_can_retry_without_replaying_unknown_command():
    from avatar.conversation.loop.store import MemoryRunStore
    from avatar.sandbox.backend import SandboxExecutionError
    from avatar.sandbox.tool import AtomicSandbox

    session = SimpleNamespace(sync_inputs=AsyncMock(), run_python=AsyncMock(
        return_value={'status':'success','stdout':'ok','files':[]}), aclose=AsyncMock())
    runtime = SimpleNamespace(open_session=AsyncMock(side_effect=[SandboxExecutionError('容量不足'), session]))
    store = MemoryRunStore()
    tool = AtomicSandbox(runtime, {'_run_store':store}, owner='owner', conversation='c1', inputs=dict)

    async def run():
        args = PythonArguments(code='print(1)')
        assert (await tool.execute(args))['status'] == 'error'
        assert not store.load()['sandbox']['in_flight']
        assert not store.load()['sandbox']['receipts']
        def success(*args, on_start, **kwargs):
            on_start()
            return {'status':'success','stdout':'ok','files':[]}
        session.run_python.side_effect = success
        from avatar.sandbox.tool import BashArguments
        session.run_bash = AsyncMock(side_effect=SandboxExecutionError('上传失败'))
        assert (await tool.execute(BashArguments(command='pwd')))['status'] == 'error'
        assert not store.load()['sandbox']['receipts'] and not store.load()['sandbox']['in_flight']
        runtime.open_session.side_effect = [session]
        assert (await tool.execute(args))['stdout'] == 'ok'
        await tool.aclose()

    asyncio.run(run())
    session.run_python.assert_awaited_once()


def test_disclosure_schema_compaction_preserves_constraints_and_property_names():
    from avatar.conversation.loop.drafts import APPEND_HTML_DRAFT
    from avatar.conversation.tools.html import CREATE_HTML
    from avatar.models.tools import compact_schema
    from pydantic import BaseModel, Field

    class Named(BaseModel):
        title: str = Field(pattern='^[A-Z]+$')
        state: str = Field(json_schema_extra={'enum':['old','new']})
        example: dict = Field(default={'title':'keep data literal'})

    class Envelope(BaseModel):
        title: Named

    schema = Envelope.model_json_schema()
    compact = compact_schema(schema)
    assert 'title' not in compact and 'title' in schema
    assert compact['required'] == ['title']
    assert compact['properties']['title']['$ref'] == '#/$defs/Named'
    fields = compact['$defs']['Named']['properties']
    assert fields['title']['pattern'] == '^[A-Z]+$' and 'title' not in fields['title']
    assert fields['state']['enum'] == ['old','new']
    assert fields['example']['default'] == {'title':'keep data literal'}
    for tool in (CREATE_HTML, APPEND_HTML_DRAFT):
        parameters = tool['parameters']
        result = compact_schema(parameters)
        assert list(result['properties']) == list(parameters['properties'])
        assert result['required'] == parameters['required']
        assert result['additionalProperties'] == parameters['additionalProperties']


def test_disclosure_batches_keep_stable_prefix_and_native_wire_pairs():
    from avatar.conversation.loop.store import MemoryRunStore
    from avatar.models.client import generation_deadline, generation_http_timeout

    request_config = {'_run_store':MemoryRunStore(),'_html_enabled':True,'context_tokens':32768,
                      '_entry_tools':[_react_probe_definition('run_python')],
                      '_load_session_source':lambda *_:None}
    requests, executions = [], []

    async def execute(name, args):
        executions.append((name,args['code']))
        return {'stdout':'1'}

    async def stream(settings, key, system, history, message):
        active = [tool['name'] for tool in settings['_tools']]
        requests.append((settings,system,history,active))
        assert system == requests[0][1]
        replies = {row['tool_call_id']:row for row in history if row['role']=='tool'}
        if len(requests)==1:
            assert 'enable_tools' in active and not {'run_python','create_html','edit_html'} & set(active)
            assert generation_deadline(settings)==180 and generation_http_timeout(settings).read==120
            yield _react_probe_receipt(
                _react_probe_call('activate','enable_tools',{'names':['run_python','create_html']}),
                _react_probe_call('early','run_python',{'code':'print(0)'}),
            )
        elif len(requests)==2:
            assert not executions and replies['early']['is_error'] and not replies['activate']['is_error']
            assert active == [*requests[0][3],'run_python','create_html']
            assert generation_deadline(settings)==600 and generation_http_timeout(settings).read==600
            yield _react_probe_receipt(
                _react_probe_call('repeat','enable_tools',{'names':['create_html','run_python']}),
                _react_probe_call('python','run_python',{'code':'print(1)'}),
                _react_probe_call('html','create_html',{'filename':'demo.html','html':'<!doctype html><main>test</main>'}),
            )
        else:
            assert len(requests)==3
            assert active[:len(requests[1][3])] == requests[1][3] and 'edit_html' in active
            assert replies['repeat']['is_error'] and not replies['python']['is_error'] and not replies['html']['is_error']
            yield {'type':'delta','text':'已完成。'}
            yield _react_probe_receipt(reason='stop')

    request_config['_execute_entry_tool']=execute
    assert asyncio.run(_run_react_probe(stream,request_config)).text=='已完成。'
    assert executions == [('run_python','print(1)')]
    settings,system,history,_ = requests[-1]
    for fmt in ('openai','anthropic','gemini'):
        wire = {**settings,'api_format':fmt,'base_url':'https://model.example/v1','model':'test',
                'provider':'custom','max_tokens':1024}
        *_, body = ModelClient().build_request(wire,'fixture-key',system,history,None)
        if fmt=='openai':
            assert any(row.get('tool_call_id')=='activate' for row in body['messages'])
            assert any(tool['function']['name']=='enable_tools' for tool in body['tools'])
        elif fmt=='anthropic':
            assert any(block.get('tool_use_id')=='activate' for row in body['messages']
                       for block in row.get('content',[]) if isinstance(block,dict))
            assert any(tool['name']=='enable_tools' for tool in body['tools'])
        else:
            parts = [part for row in body['contents'] for part in row['parts']]
            assert any(part.get('functionResponse',{}).get('name')=='enable_tools' for part in parts)
            assert any(tool['name']=='enable_tools' for tool in body['tools'][0]['functionDeclarations'])


def test_guest_material_directory_unlocks_original_with_revision():
    from avatar.conversation.agent_loop import run_agent
    from avatar.conversation.loop.entry_tools import EntryToolContext, bind_entry_tools
    from avatar.rag.service import MaterialRag
    from avatar.rag.reading import MaterialToolResult

    rag = object.__new__(MaterialRag)
    rag.documents = lambda *_, **kw: [dict(id='public', source='profile', user_id='owner',
                                           sha256='digest', filename='公开.pdf', relative_path='共享/公开.pdf')]
    rag.read_tool = AsyncMock(return_value=MaterialToolResult({'text':'已读原件'}, [], []))
    config = {'context_tokens':32768}
    requests = []

    async def stream(settings, key, system, history, message):
        names = {tool['name'] for tool in settings['_tools']}
        requests.append(names)
        if len(requests) == 1:
            assert 'read_material' not in names
            yield _react_probe_receipt(_react_probe_call('list','search_materials',{'mode':'files'}))
        elif len(requests) == 2:
            assert 'read_material' in names and 'deliver_materials' not in names
            assert config['_rag_access']['revisions'][0][0] == ('profile','public')
            yield _react_probe_receipt(_react_probe_call('read','read_material',{'file_id':'public'}))
        else:
            yield {'type':'delta','text':'已读取。'}
            yield _react_probe_receipt(reason='stop')

    rag.chat = SimpleNamespace(rag=rag, model_client=SimpleNamespace(stream=stream))

    async def run():
        context = await bind_entry_tools(rag.chat, (config,'key','测试',[]),
                                         EntryToolContext('owner','aic',{'id':'session'},[]))
        assert (await run_agent(rag, context, '读取公开原件')).text == '已读取。'
        rag.read_tool.assert_awaited_once()

    asyncio.run(run())


def test_disclosure_search_unlocks_verified_materials_and_archived_receipts():
    from avatar.conversation.agent_loop import run_agent
    from avatar.conversation.loop.entry_tools import EntryToolContext, bind_entry_tools

    source = {'file_id':'doc'}
    hit = SimpleNamespace(content={'items':[{'file_id':'doc','text':'x'*12500}]},
                          sources=[],revisions=[(('profile','doc'),'v1')],images=[],audio=[])
    read = SimpleNamespace(content={'text':'授权原件'},sources=[source],
                           revisions=hit.revisions,images=[],audio=[])
    requests = []
    rag = SimpleNamespace(validate=lambda _:None, search_tool=AsyncMock(return_value=hit),
                          read_tool=AsyncMock(return_value=read), retrieve=None)

    async def stream(settings, key, system, history, message):
        active = [tool['name'] for tool in settings['_tools']]
        requests.append(active)
        if len(requests)==1:
            assert 'search_materials' in active
            assert not {'read_material','deliver_materials','read_step_receipt'} & set(active)
            yield _react_probe_receipt(_react_probe_call('search','search_materials',{'query':'资料'}))
        elif len(requests)==2:
            assert active[:len(requests[0])]==requests[0]
            assert {'read_material','deliver_materials','read_step_receipt'} <= set(active)
            search, = [row for row in history if row['role']=='tool']
            assert not search['is_error'] and search['receipt_ref']>0
            yield _react_probe_receipt(_react_probe_call('read','read_material',{'file_id':'doc'}))
        else:
            assert len(requests)==3
            yield {'type':'delta','text':'已核对原件。'}
            yield _react_probe_receipt(reason='stop')

    chat = SimpleNamespace(rag=rag, service=SimpleNamespace(attachments=SimpleNamespace(database=None,directory=None)), model_client=SimpleNamespace(stream=stream))
    rag.chat=chat

    async def run():
        config = {'context_tokens':32768,'_material_owner':'owner'}
        context = await bind_entry_tools(chat,(config,'fixture-key','测试',[]),
                                         EntryToolContext('owner','aic',{'id':'chat'},[]))
        assert (await run_agent(rag,context,'核对原件')).text=='已核对原件。'
        assert config['_material_sources']==[source]
        rag.search_tool.assert_awaited_once()
        rag.read_tool.assert_awaited_once()

    asyncio.run(run())


def test_disclosure_resume_drops_retracted_tools_and_town_questions():
    from avatar.conversation.loop.store import MemoryRunStore

    store=MemoryRunStore()
    config={'_run_store':store,'_html_enabled':True,'context_tokens':32768,
            '_entry_tools':[_react_probe_definition('run_python')]}
    requests=[]

    async def stream(settings, key, system, history, message):
        active = {tool['name'] for tool in settings['_tools']}
        requests.append(active)
        if len(requests)==1:
            yield _react_probe_receipt(_react_probe_call('enable','enable_tools',{'names':['create_html','run_python']}))
        elif len(requests)==2:
            assert {'create_html','run_python'} <= active
            yield _react_probe_receipt(_react_probe_call('ask','ask_user',{'question':'是否继续？'}))
        elif len(requests)==3:
            assert 'create_html' in active and 'run_python' not in active and 'run_python' not in system
            yield _react_probe_receipt(_react_probe_call('revoked','run_python',{'code':'print(1)'}))
        else:
            assert len(requests)==4
            revoked, = [row for row in history if row.get('tool_call_id')=='revoked']
            assert revoked['is_error'] and 'run_python' not in active
            yield {'type':'delta','text':'继续。'}
            yield _react_probe_receipt(reason='stop')

    async def check():
        with pytest.raises(AgentNeedsInput) as paused:
            await _run_react_probe(stream,config)
        assert store.load()['unlocked_tools'] == ['create_html','run_python']
        config['_entry_tools']=[]
        config['_answered_question']={**paused.value.user_question,'answer':'继续'}
        assert (await _run_react_probe(stream,config)).text=='继续。'
        assert store.load()['unlocked_tools']==['create_html']

        rounds=0
        async def town(settings, key, system, history, message):
            nonlocal rounds
            rounds+=1
            active = {tool['name'] for tool in settings['_tools']}
            assert not {'ask_user','run_python'} & active
            assert 'ask_user' not in system
            if rounds==1:
                yield _react_probe_receipt(_react_probe_call('forbidden','enable_tools',{'names':['ask_user','run_python']}))
            else:
                denied, = [row for row in history if row.get('tool_call_id')=='forbidden']
                assert denied['is_error']
                yield {'type':'delta','text':'继续。'}
                yield _react_probe_receipt(reason='stop')
        assert (await _run_react_probe(town,{'_html_enabled':True,'_allow_user_questions':False})).text=='继续。'

    asyncio.run(check())


@pytest.mark.parametrize('truncated,failed_steps', [(False,0), (True,0), (False,3)])
def test_disclosure_undeclared_call_recovers_without_first_execution(truncated,failed_steps):
    from avatar.conversation.loop.store import MemoryRunStore

    store = MemoryRunStore()
    config = {'_run_store':store,'_html_enabled':True,'context_tokens':32768}
    seen = []

    async def stream(settings, key, system, history, message):
        active = {tool['name'] for tool in settings['_tools']}
        seen.append(active)
        args = {'filename':'after.html','html':'<!doctype html><main>done</main>'}
        step = len(seen)
        if step<=failed_steps:
            yield _react_probe_receipt(_react_probe_call(f'unknown-{step}','unknown_tool',{}))
        elif step==failed_steps+1:
            assert 'create_html' not in active
            yield _react_probe_receipt(_react_probe_call('early','create_html',args),
                                       reason='length' if truncated else 'tool_calls',partial=truncated)
        elif step==failed_steps+2:
            assert 'create_html' in active
            assert not store.load()['drafts'] and not store.load().get('files')
            if truncated:
                assert any('create_html' in row['content'] for row in history if row['role']=='user')
            else:
                early, = [row for row in history if row.get('tool_call_id')=='early']
                assert early['is_error']
            yield _react_probe_receipt(_react_probe_call('retry','create_html',args))
        else:
            assert step==failed_steps+3
            assert config['_generated_files'][0]['filename']=='after.html'
            yield {'type':'delta','text':'已完成。'}
            yield _react_probe_receipt(reason='stop')

    assert asyncio.run(_run_react_probe(stream,config)).text=='已完成。'


def test_disclosure_replays_archived_enable_without_exposing_meta_again():
    from avatar.conversation.loop.store import BATCH_PREFIX, MemoryRunStore

    store = MemoryRunStore()
    reference = BATCH_PREFIX + 'enable-replay'
    call = _react_probe_call('pending-enable','enable_tools',{'names':['create_html']})
    batch = {'assistant':{'role':'assistant','content':'','tool_calls':[call]},
             'declared':['enable_tools']}
    store.archive(reference,json.dumps(batch).encode(),patch={
        'schema_version':2,'phase':'running','step':1,'unlocked_tools':['create_html'],
        'pending_batch':{'ref':reference},
    })

    async def stream(settings, key, system, history, message):
        active = {tool['name'] for tool in settings['_tools']}
        assert 'create_html' in active and 'enable_tools' not in active
        assert 'enable_tools' not in system
        receipt, = [row for row in history if row.get('tool_call_id')=='pending-enable']
        assert not receipt['is_error']
        assert json.loads(receipt['content']) == {'activated':[], 'already_active':['create_html'], 'unavailable':[]}
        yield {'type':'delta','text':'已经加载。'}
        yield _react_probe_receipt(reason='stop')

    config = {'_run_store':store,'_html_enabled':True,'context_tokens':32768}
    assert asyncio.run(_run_react_probe(stream,config)).text=='已经加载。'
    assert store.load()['pending_batch'] is None and not store.read(reference)


def test_disclosure_rechecks_state_on_resume_guesses_and_truncation():
    from avatar.conversation.loop.store import MemoryRunStore

    store = MemoryRunStore()
    name = 'read_session_file'
    call = _react_probe_call('stale', name, {})
    store.merge({'schema_version':2, 'phase':'running', 'unlocked_tools':[name],
                 'pending_batch':{'assistant':{'role':'assistant','content':'','tool_calls':[call]},
                                  'declared':[name]}})
    execute = AsyncMock(return_value={'ok':True})
    config = {'_run_store':store, '_entry_tools':list(map(_react_probe_definition, (name,'run_python'))),
              '_execute_entry_tool':execute, 'context_tokens':32768}
    rounds = 0

    async def stream(settings, key, system, history, message):
        nonlocal rounds
        rounds += 1
        active = {tool['name'] for tool in settings['_tools']}
        receipts = {row['tool_call_id']:row for row in history if row['role']=='tool'}
        if rounds <= 3:
            assert name not in active and name not in system
            execute.assert_not_awaited()
        if rounds == 1:
            assert receipts['stale']['is_error']
            yield _react_probe_receipt(_react_probe_call('enable','enable_tools',{'names':[name]}),
                                       _react_probe_call('early',name,{}))
        elif rounds == 2:
            assert receipts['enable']['is_error'] and receipts['early']['is_error']
            yield _react_probe_receipt(_react_probe_call('partial',name,{}), reason='length', partial=True)
        elif rounds == 3:
            config['_has_session_files'] = True
            yield _react_probe_receipt(_react_probe_call('clock','get_current_time',{}))
        elif rounds == 4:
            assert name in active
            yield _react_probe_receipt(_react_probe_call('available',name,{}))
        else:
            assert rounds == 5 and not receipts['available']['is_error']
            yield {'type':'delta','text':'已读。'}
            yield _react_probe_receipt(reason='stop')

    assert asyncio.run(_run_react_probe(stream,config)).text == '已读。'
    execute.assert_awaited_once_with(name,{})


def test_session_pdf_images_follow_requested_page_and_resume(context):
    import io
    from PIL import Image
    from avatar.core.database_access import account_database_access
    from avatar.conversation.loop.entry_tools import bind_entry_tools, EntryToolContext, SessionFileAccess
    from avatar.conversation.loop.store import MemoryRunStore

    app, client, _ = context
    chat = app.state.chat
    actor = client.get('/api/auth/me').json()['user']
    with account_database_access(actor['id']):
        session = chat.session(actor['id'], 'assistant')
    data = io.BytesIO()
    pages = [Image.new('RGB', (40, 40), color) for color in ('red','blue','green','yellow','purple','gray')]
    pages[0].save(data, format='PDF', save_all=True, append_images=pages[1:])
    with account_database_access(actor['id']):
        file = asyncio.run(chat.chat_files.upload(actor, session['id'], 'scan.pdf', data.getvalue()))['items'][0]
    entry = EntryToolContext(actor['id'], 'test', session, [file])
    store = MemoryRunStore()
    store.merge({'schema_version': 2})

    async def bind(vision=True):
        config = {'_run_store': store, 'vision_enabled': vision, 'context_tokens': 32768}
        await bind_entry_tools(chat, (config, 'key', '', []), entry,
                               session_access=SessionFileAccess(session['id']))
        return config

    async def read():
        config = await bind()
        first, = config['_image_inputs']
        explicit, = config['_explicit_session_files']
        assert explicit['image_page'] == 1 and explicit['next'] == {'start':2, 'offset':0}
        from avatar.conversation.loop.entry_tools import SessionFileRequest

        async def fetch(page):
            return await config['_tool_turn'].tools['read_session_file'].execute(SessionFileRequest(file_id=file['id'], page=page))

        report = await fetch(2)
        assert report.value['has_content'] and report.value['image_page'] == 2
        assert 'image_input' not in report.value and 'sandbox' not in report.value
        second, = report.media['images']
        assert second != first and config['_image_inputs'] == [first]
        turn = config['_tool_turn']
        ref = {'name':'read_session_file', 'arguments':{'file_id':file['id'], 'page':2}}
        store.merge({**turn.checkpoint_patch(), 'tool_media_refs':[ref]})
        resumed = await bind()
        assert resumed['_image_inputs'] == [first]
        assert resumed['_tool_turn'].media.tool['images'] == [second]
        for page in range(3, 7):
            receipt = await fetch(page)
            assert receipt.value['image_page'] == page and receipt.media
        assert config['_image_inputs'] == [first]
        state = store.load()
        state.pop('tool_media_refs')
        store.save({**state, 'session_image_ids':[file['id']]})
        assert (await bind())['_image_inputs'] == [first]
        text_only = await bind(False)
        assert not text_only.get('_image_inputs')
        chat.chat_files.reference_enabled(actor['id'], session['id'], file['id'], False)
        with pytest.raises(HTTPException) as revoked:
            await bind()
        assert revoked.value.status_code == 409

    with account_database_access(actor['id']):
        asyncio.run(read())


def test_town_scan_reads_first_page_without_a_sandbox(tmp_path):
    import hashlib
    from PIL import Image
    from avatar.conversation.loop.temporary_tools import TemporarySessionFiles

    path = tmp_path / 'scan'
    Image.new('RGB', (30, 40), 'red').save(path, format='PDF')
    previous = {'id':'scan', 'name':'scan.pdf', 'path':path, 'size':path.stat().st_size,
                'sha256':hashlib.sha256(path.read_bytes()).hexdigest(), 'mimeType':'application/pdf'}
    files = TemporarySessionFiles(SimpleNamespace(chat_files=None), 'owner', [], tmp_path, {}, {'scan':previous})
    scan = files.read('scan', 0, 1, vision=True, sandbox=False)
    assert scan['has_content'] and scan['image_page'] == 1
    assert scan['image_input']['mime_type'] == 'image/jpeg' and 'sandbox' not in scan
    previous.update(name='slides.ppt', mimeType='application/vnd.ms-powerpoint')
    slides = files.read('scan', 0, 1, vision=True, sandbox=False)
    assert slides['coverage'] == 'metadata_only' and 'pages' not in slides

    from tests.support import word_document
    original = tmp_path / 'word'
    original.write_bytes(word_document('Readable legacy document'))
    previous.update(name='legacy.docx', path=original, size=original.stat().st_size,
                    sha256=hashlib.sha256(original.read_bytes()).hexdigest(),
                    mimeType='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    word = files.read('scan', 0, 1, vision=True, sandbox=False)
    assert word['image_page'] == 1 and 'Readable legacy document' in word['pages'][0]['text']


def test_bash_policy_validates_workdir_and_offline_commands():
    from avatar.sandbox.bash_policy import validate_bash

    validate_bash('jq . inputs/data.json | sort > outputs/result.txt', '.')
    validate_bash('pip install --no-index --find-links=/opt/wheelhouse --user localpkg', '/workspace')
    for command, directory in [('pwd', '../parent'), ('pwd', '/workspace/_runtime'),
                               ('cat /proc/1/status', '.'), ('wget https://example.org', '.'),
                               ('pip install localpkg', '.'), ('中' * 5334, '.')]:
        with pytest.raises(ValueError):
            validate_bash(command, directory)


def test_sandbox_metadata_pins_workspace_inode_and_recognizes_dead_notification(tmp_path, monkeypatch):
    import ctypes
    import errno
    import os
    import stat
    from sandbox.runner_metadata import MetadataService
    import socket
    import threading

    broker = MetadataService.__new__(MetadataService)
    broker.parent, broker.child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    broker.stop_r, broker.stop_w = os.pipe()
    broker.thread = broker.fd = None
    socket.send_fds(broker.child, [b'L'], [broker.stop_r])
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, 'start', lambda thread: (_ for _ in ()).throw(RuntimeError('no PIDs')))
        with pytest.raises(RuntimeError, match='no PIDs'):
            broker.receive()
        broker.close()
    for fd in (broker.stop_r, broker.stop_w, broker.fd):
        with pytest.raises(OSError) as error:
            os.fstat(fd)
        assert error.value.errno == errno.EBADF

    work = tmp_path / 'work'
    work.mkdir()
    item = work / 'item'
    renamed = work / 'renamed'
    protected = tmp_path / 'input'
    for file in (item, protected):
        file.write_text('value')
        file.chmod(0o400)
    service = MetadataService.__new__(MetadataService)
    service.roots = (work,)
    service.device = work.stat().st_dev
    service.fd = 0
    calls = []
    def swap_name(*_):
        item.rename(renamed)
        item.symlink_to(protected)
        calls.append(True)
        return 0
    service.lib = SimpleNamespace(seccomp_notify_id_valid=swap_name)
    proc = os.open('/proc/self', os.O_PATH)
    mem = os.memfd_create('metadata-test')
    try:
        os.write(mem, os.fsencode(item) + b'\0')
        args = (ctypes.c_uint64 * 6)(0, 0o600)
        service.apply_at(proc, mem, 'chmod', args, 1)
        assert calls == [True] and stat.S_IMODE(renamed.stat().st_mode) == 0o600
        assert stat.S_IMODE(protected.stat().st_mode) == 0o400
        with pytest.raises(OSError) as denied:
            service.apply_at(proc, mem, 'chmod', args, 1)
        assert denied.value.errno == errno.EPERM
        os.pwrite(mem, os.fsencode(renamed) + b'\0', 0)
        args[1] = 0o700
        service.lib = SimpleNamespace(seccomp_notify_id_valid=lambda *_: -errno.ENOENT)
        with pytest.raises(OSError) as expired:
            service.apply_at(proc, mem, 'chmod', args, 1)
        assert expired.value.errno == errno.ESRCH and stat.S_IMODE(renamed.stat().st_mode) == 0o600
    finally:
        os.close(mem)
        os.close(proc)


class SandboxPoolRuntime:
    def __init__(self):
        self.created = []
        self.claimed = []
        self.destroyed = []
        self.pressure = False
        self.create_gate = asyncio.Event()
        self.create_gate.set()
        self.claim_gate = asyncio.Event()
        self.claim_gate.set()
        self.destroy_gate = asyncio.Event()
        self.destroy_gate.set()

    async def create(self, policy, ttl, user, run):
        class Blank:
            expires = float('inf')
        box = Blank()
        self.created.append((box, policy, ttl, user, run))
        await self.create_gate.wait()
        return box

    async def claim(self, box, user, run, ttl, timeout_seconds):
        self.claimed.append((box, user, run))
        await self.claim_gate.wait()

    async def destroy(self, box):
        await self.destroy_gate.wait()
        self.destroyed.append(box)

    def pool(self, *, minimum=1, maximum=2, ttl=60, window=300):
        settings = SimpleNamespace(sandbox_pool_enabled=True, sandbox_pool_min_warm=minimum,
                                   sandbox_pool_max_warm=maximum, sandbox_pool_idle_ttl=ttl,
                                   sandbox_pool_scale_window=window, sandbox_ready_timeout=2)
        return SandboxWarmPool(settings, SandboxBudget(), create=self.create, claim=self.claim,
                               destroy=self.destroy, pressure=lambda: self.pressure)


async def wait_for_pool(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.005)


def test_claim_is_one_use_and_reaping_does_not_block():
    async def check():
        runtime = SandboxPoolRuntime()
        pool = runtime.pool()
        policy = SandboxBudget()
        await pool.start()
        try:
            await wait_for_pool(lambda: pool.ready)
            runtime.destroy_gate.clear()
            first = await pool.acquire('a', '1', policy, 120)
            pool.discard(first)
            pool.discard(first)
            other = await pool.acquire('b', '2', policy, 120)
            assert first is not other and runtime.claimed[0] == (first, 'a', '1')
            assert not runtime.destroyed
            pool.discard(other)
            assert pool.hits >= 1
        finally:
            runtime.destroy_gate.set()
            await pool.aclose()
        assert sorted(map(id, runtime.destroyed)) == sorted(id(item[0]) for item in runtime.created)
    asyncio.run(check())


def test_pool_replaces_policy_and_rejects_stale_refills():
    async def check():
        runtime = SandboxPoolRuntime()
        runtime.create_gate.clear()
        pool = runtime.pool()
        old = SandboxBudget()
        new = SandboxBudget(memory_mib=768)
        await pool.start()
        try:
            await wait_for_pool(lambda: runtime.created)
            pool.configure(new)
            runtime.create_gate.set()
            await wait_for_pool(lambda: pool.ready)
            assert runtime.created[0][1] == old
            box = await pool.acquire('a', 'one', new, 60)
            assert box is not runtime.created[0][0]
            assert next(x[1] for x in runtime.created if x[0] is box) == new
            await wait_for_pool(lambda: runtime.created[0][0] in runtime.destroyed)
            pool.discard(box)
            await wait_for_pool(lambda: pool.ready)
            previous = len(runtime.created)
            pool.configure(new.model_copy(update={'per_user': 4}))
            assert pool.ready and len(runtime.created) == previous
            runtime.pressure = True
            await wait_for_pool(lambda: not pool.ready)
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_cancelled_cold_create_and_hot_claim_are_reaped_on_close():
    async def check():
        for hot in (False, True):
            runtime = SandboxPoolRuntime()
            pool = runtime.pool(minimum=int(hot), maximum=int(hot))
            await pool.start()
            if hot:
                await wait_for_pool(lambda: pool.ready)
                runtime.claim_gate.clear()
            else:
                runtime.create_gate.clear()
            task = asyncio.create_task(pool.acquire('user', 'run', SandboxBudget(), 120))
            await wait_for_pool(lambda: runtime.claimed if hot else runtime.created)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            close = asyncio.create_task(pool.aclose())
            await asyncio.sleep(0)
            runtime.claim_gate.set()
            runtime.create_gate.set()
            await asyncio.wait_for(close, 3)
            assert sorted(map(id, runtime.destroyed)) == sorted(id(x[0]) for x in runtime.created)
    asyncio.run(check())


def test_expiry_and_pressure_recover_without_new_requests():
    async def check():
        runtime = SandboxPoolRuntime()
        runtime.pressure = True
        pool = runtime.pool(ttl=.08)
        await pool.start()
        try:
            await asyncio.sleep(.02)
            assert not runtime.created
            runtime.pressure = False
            await wait_for_pool(lambda: len(runtime.created) >= 2)
            await wait_for_pool(lambda: runtime.created[0][0] in runtime.destroyed)
        finally:
            await pool.aclose()
    asyncio.run(check())

def test_evicted_ready_box_falls_back_cold_once_and_recovers():
    async def check():
        runtime = SandboxPoolRuntime()
        pool = runtime.pool()
        class Gone(Exception):
            status_code = 404

        async def evicted(box, user, run, ttl, timeout_seconds):
            raise Gone()

        pool.claim = evicted
        await pool.start()
        try:
            await wait_for_pool(lambda: pool.ready)
            first = pool.ready[0].box
            box = await pool.acquire('u', 'r', SandboxBudget(), 120)
            assert box is not first
            assert next(row[3:] for row in runtime.created if row[0] is box) == ('u', 'r')
            assert (pool.hits, pool.misses) == (0, 1)
            pool.discard(box)
        finally:
            await pool.aclose()
        assert first not in runtime.destroyed
    asyncio.run(check())

def test_ready_expiry_uses_start_time_across_out_of_order_guards(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        runtime = SandboxPoolRuntime()
        clock = [100.]
        monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
        pool = runtime.pool(minimum=2, maximum=2, ttl=10)
        gates = [asyncio.Event(), asyncio.Event()]

        async def create(policy, ttl, user, run):
            box = await runtime.create(policy, ttl, user, run)
            i = len(runtime.created) - 1
            if i < 2:
                clock[0] = 105.
                await gates[i].wait()
            return box

        pool.create = create
        await pool.start()
        try:
            await wait_for_pool(lambda: len(runtime.created) == 2)
            first, second = [x[0] for x in runtime.created]
            gates[1].set()
            await wait_for_pool(lambda: len(pool.ready) == 1)
            gates[0].set()
            await wait_for_pool(lambda: len(pool.ready) == 2)
            clock[0] = 111.
            pool._expire(clock[0])
            assert [x.box for x in pool.ready] == [second]
            assert await pool.acquire('u', 'r', SandboxBudget(), 60) is second
            await wait_for_pool(lambda: first in runtime.destroyed)
            assert first not in [x.box for x in pool.ready]
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_concurrent_shutdown_waiters_can_cancel_without_losing_cleanup():
    async def check():
        runtime = SandboxPoolRuntime()
        pool = runtime.pool(minimum=0, maximum=0)
        await pool.start()
        box = await pool.acquire('u', 'r', SandboxBudget(), 120)
        runtime.destroy_gate.clear()
        first = asyncio.create_task(pool.aclose())
        second = asyncio.create_task(pool.aclose())
        await wait_for_pool(lambda: pool.closed)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        runtime.destroy_gate.set()
        await second
        await pool.aclose()
        assert runtime.destroyed == [box] and not pool.leases
    asyncio.run(check())


def test_optional_refill_yields_to_hit_but_cold_miss_wakes_it():
    async def check():
        runtime = SandboxPoolRuntime()
        pool = runtime.pool(minimum=1, maximum=1)
        await pool.start()
        try:
            await wait_for_pool(lambda: pool.ready)
            first = await pool.acquire('a', '1', SandboxBudget(), 60)
            await asyncio.sleep(.02)
            assert len(runtime.created) == 1
            cold = await pool.acquire('b', '2', SandboxBudget(), 60)
            await asyncio.wait_for(wait_for_pool(lambda: pool.ready), .3)
            assert pool.misses == 1
            second = await pool.acquire('c', '3', SandboxBudget(), 60)
            await wait_for_pool(lambda: pool.ready)
            assert {first, cold, second} == set(pool.leases.values())
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_only_completed_leases_can_wait_briefly_for_reaping(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        monkeypatch.setattr(module, 'SUCCESS_REAP_GRACE', .08)
        runtime = SandboxPoolRuntime()
        pool = runtime.pool(minimum=2, maximum=2)
        budget = SandboxBudget()
        await pool.start()
        try:
            await wait_for_pool(lambda: len(pool.ready) == 2)
            a = await pool.acquire('a', '1', budget, 60)
            pool.discard(a, completed=True)
            assert a not in pool.leases.values() and a not in runtime.destroyed
            b = await pool.acquire('b', '2', budget, 60)
            assert a is not b
            pool.discard(b, completed=True)
            await wait_for_pool(lambda: a in runtime.destroyed and b in runtime.destroyed)
            c = await pool.acquire('c', '3', budget, 60)
            pool.discard(c, completed=True)
            await wait_for_pool(lambda: c in runtime.destroyed)
            urgent = await pool.acquire('d', '4', budget, 60)
            runtime.pressure = True
            pool.discard(urgent, completed=True)
            await asyncio.sleep(0)
            assert urgent in runtime.destroyed
        finally:
            await pool.aclose()
        assert all(runtime.destroyed.count(x[0]) == 1 for x in runtime.created)
    asyncio.run(check())


def test_zero_minimum_pool_warms_on_demand_and_returns_to_idle():
    async def check():
        runtime = SandboxPoolRuntime()
        pool = runtime.pool(minimum=0, maximum=2, window=.1)
        await pool.start()
        try:
            await asyncio.sleep(.02)
            assert not runtime.created
            cold = await pool.acquire('a', 'run', SandboxBudget(), 60)
            assert runtime.created[0][3:] == ('a', 'run')
            pool.discard(cold)
            await asyncio.wait_for(wait_for_pool(lambda: len(pool.ready) == 2), .5)
            await asyncio.wait_for(wait_for_pool(lambda: not pool.ready), .5)
        finally:
            await pool.aclose()
        assert len(runtime.destroyed) == len(runtime.created) == 3
    asyncio.run(check())


def test_pool_rotates_before_real_expiry_and_keeps_old_slots_until_replacements_pass(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        runtime = SandboxPoolRuntime()
        clock = [100.]
        monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
        pool = runtime.pool(minimum=2, maximum=2, ttl=600)
        gate = asyncio.Event()

        async def create(policy, ttl, user, run):
            box = SimpleNamespace(expires=clock[0] + 20)
            runtime.created.append((box, policy, ttl, user, run))
            if len(runtime.created) > 2 and user is None:
                await gate.wait()
            return box

        pool.create = create
        await pool.start()
        try:
            await wait_for_pool(lambda: len(pool.ready) == 2)
            original_ids = {id(s.box) for s in pool.ready}
            for step in range(1, 80):
                clock[0] = 100 + step / 4
                pool.changed.set()
                await asyncio.sleep(.001)
                if len(runtime.created) > 2:
                    break
            assert len(runtime.created) == 3 and clock[0] < 120
            assert {id(s.box) for s in pool.ready} == original_ids
            gate.set()
            await wait_for_pool(lambda: len(runtime.destroyed) == 1)
            assert len(pool.ready) == 2 and len(runtime.created) == 3
            gate.clear()
            clock[0] = 119.9
            pool.changed.set()
            await wait_for_pool(lambda: len(runtime.created) == 4)
            clock[0] = 120.01
            box = await pool.acquire('a', 'run', SandboxBudget(), 60)
            assert id(box) not in original_ids and pool.hits == 1
            await wait_for_pool(lambda: original_ids <= {id(b) for b in runtime.destroyed})
        finally:
            gate.set()
            await pool.aclose()
    asyncio.run(check())


def test_reaper_timer_release_wakes_pending_pool_refill(monkeypatch):
    async def check():
        import avatar.sandbox.pool as module
        monkeypatch.setattr(module, 'SUCCESS_REAP_GRACE', .06)
        runtime = SandboxPoolRuntime()
        runtime.pressure = True
        pool = runtime.pool()
        await pool.start()
        try:
            await asyncio.sleep(.01)
            pool.reaper.postpone(object())
            runtime.pressure = False
            pool.changed.set()
            await asyncio.wait_for(wait_for_pool(lambda: pool.ready), .4)
        finally:
            await pool.aclose()
    asyncio.run(check())


def test_runner_local_ipc_and_landlock_domains(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path('sandbox').resolve()))
    import runner_limits as limits
    with monkeypatch.context() as patch:
        patch.setattr(limits, 'os', SimpleNamespace(uname=lambda: SimpleNamespace(machine='aarch64')))
        patch.setattr(limits, 'LIBC', SimpleNamespace(syscall=lambda *args: 6))
        assert limits.landlock_abi() == 6
        patch.setattr(limits.LIBC, 'syscall', lambda *args: 1)
        assert limits.landlock_abi() == 1
        patch.setattr(limits.LIBC, 'syscall', lambda *args: 0)
        with pytest.raises(RuntimeError, match='Landlock ABI'):
            limits.landlock_abi()

    probe = r"""
import array, asyncio, errno, fcntl, multiprocessing, os, socket, sys, termios
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import runner_limits as limits
root = Path(sys.argv[2])
limits.WORK, limits.GUEST = root, root / 'work'
for name in ('work', 'inputs', 'https', '.tmp'):
    (root / name).mkdir()
os.chdir(limits.GUEST)
outside = socket.socket(socket.AF_UNIX)
outside.bind(''); outside.listen(1)
outside_path = socket.socket(socket.AF_UNIX)
outside_path.bind('outside.sock'); outside_path.listen(1)
master, slave = os.openpty()
abi = min(limits.landlock_abi(), int(sys.argv[3]))
limits.landlock(root / 'inputs', False, abi)

def denied(connect):
    try: connect()
    except PermissionError: return
    raise AssertionError('expected an isolated socket endpoint')

lib = limits.seccomp_lib()
ctx = lib.seccomp_init(0x7fff0000)
assert ctx
try:
    limits.ipc_rules(lib, ctx, abi)
    assert lib.seccomp_load(ctx) == 0
finally:
    lib.seccomp_release(ctx)
with socket.socket(socket.AF_UNIX) as client:
    denied(lambda: client.connect(outside.getsockname()))
denied(lambda: socket.socket(socket.AF_INET))
denied(lambda: socket.socket(socket.AF_INET6))
assert termios.tcgetattr(slave) and len(fcntl.ioctl(slave, termios.TIOCGWINSZ, bytes(8))) == 8
os.close(master); os.close(slave)
if abi < 9:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.setblocking(False)
        denied(lambda: client.connect('outside.sock'))
        denied(lambda: client.bind('inside.sock'))
    denied(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
    denied(lambda: socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM))
else:
    with socket.socket(socket.AF_UNIX) as client, socket.socket(socket.AF_UNIX) as local:
        denied(lambda: client.connect('outside.sock'))
        local.bind('inside.sock'); local.listen(1)
        client.connect('inside.sock')
        peer, _ = local.accept()
        with peer:
            client.sendall(b'p'); assert peer.recv(1) == b'p'

async def run():
    left, right = socket.socketpair()
    with left, right:
        left.setblocking(False); right.setblocking(False)
        fcntl.ioctl(right, termios.FIONCLEX)
        assert not fcntl.fcntl(right, fcntl.F_GETFD) & fcntl.FD_CLOEXEC
        fcntl.ioctl(right, termios.FIOCLEX)
        assert fcntl.fcntl(right, fcntl.F_GETFD) & fcntl.FD_CLOEXEC
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(left, b'ok')
        count = array.array('i', [0])
        fcntl.ioctl(right, termios.FIONREAD, count, True)
        assert count[0] == 2 and await loop.sock_recv(right, 2) == b'ok'
        try: fcntl.ioctl(right, termios.TIOCOUTQ, count, True)
        except OSError as error: assert error.errno == errno.ENOTTY
        else: raise AssertionError('unexpected ioctl capability')
asyncio.run(run())
context = multiprocessing.get_context('fork')
def echo(conn):
    conn.send(conn.recv() + 1)
left, right = context.Pipe()
with left, right:
    child = context.Process(target=echo, args=(right,))
    child.start()
    left.send(41)
    assert left.poll(5) and left.recv() == 42
    child.join(5)
    assert child.exitcode == 0
"""
    for abi in (1, 9):
        root = tmp_path / str(abi)
        root.mkdir()
        subprocess.run(['/usr/bin/python3', '-I', '-B', '-c', probe, str(Path('sandbox').resolve()),
                        str(root.resolve()), str(abi)], check=True, timeout=15)


def test_managed_unix_ipc_requires_private_mounts(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path('sandbox').resolve()))
    import runner_limits as limits

    marker = tmp_path / 'marker'
    marker.write_bytes(b'avatar-managed-unix-ipc-v1\n')
    marker.chmod(0o444)
    monkeypatch.setattr(limits, 'IPC_MARKER', marker)
    hosts = [str(tmp_path / name) for name in ('hosts', 'hostname', 'resolv.conf')]
    for host in hosts:
        Path(host).touch()
    monkeypatch.setattr(limits, 'DOCKER_FILES', frozenset(hosts))
    rows = [('/', '/', 'ro', 'overlay'), ('/proc', '/', 'rw', 'proc'), ('/dev', '/', 'rw', 'tmpfs'),
            ('/dev/pts', '/', 'rw', 'devpts'), ('/sys', '/', 'ro', 'sysfs'),
            ('/sys/fs/cgroup', '/', 'ro', 'cgroup2'), ('/mnt/avatar-disk', '/run1', 'ro', 'ext4'),
            (str(limits.WORK), '/', 'rw,nosuid,nodev,noexec', 'fuse.fuse2fs'),
            (str(marker), '/trusted/marker', 'ro', 'ext4'),
            *((target, '/docker/' + Path(target).name, 'ro', 'ext4') for target in hosts)]
    info = tmp_path / 'mountinfo'
    monkeypatch.setattr(limits, 'MOUNTINFO', info)

    def mounts(topology):
        info.write_text(''.join(f'{i} 1 0:1 {root} {target} {flags} - {fs} unused rw\n'
                                for i, (target, root, flags, fs) in enumerate(topology)))

    mounts(rows)
    assert limits.managed_unix_ipc(True)
    assert not limits.managed_unix_ipc(False)
    for kind in ('ext2', 'ext3', 'xfs', 'btrfs', 'zfs', 'tmpfs', 'nfs'):
        mounts([(t, r, f, kind if fs == 'ext4' else fs) for t, r, f, fs in rows])
        assert limits.managed_unix_ipc(True) == (kind not in ('tmpfs', 'nfs'))
    for extra in [('/opt/wheelhouse', '/wheels', 'ro', 'ext4'),
                  ('/sys', '/other', 'ro', 'sysfs'), ('/dev/mqueue', '/share', 'rw', 'tmpfs')]:
        mounts([*rows, extra])
        assert not limits.managed_unix_ipc(True)
    mounts([*rows[:7], (str(limits.WORK), '/', 'rw,nosuid,nodev,noexec', 'ext4'), *rows[8:]])
    assert not limits.managed_unix_ipc(True)
    mounts([row for row in rows if row[0] != str(marker)])
    assert not limits.managed_unix_ipc(True)
    mounts(rows)
    marker.chmod(0o644)
    marker.write_bytes(b'avatar-managed-unix-ipc-v1\nunexpected')
    assert not limits.managed_unix_ipc(True)
    marker.unlink()
    assert not limits.managed_unix_ipc(True)
    marker.symlink_to(hosts[0])
    assert not limits.managed_unix_ipc(True)


def test_assistant_directory_search_uses_structured_filters_and_natural_language(monkeypatch):
    from avatar.conversation import avatar_assistant as aa
    from avatar.conversation.loop.entry_tools import EntryToolContext, bind_entry_tools

    rows = [
        {'aic': 'AIC-1', 'name': '张敏', 'avatar_name': '张敏老师的分身',
         'person_type': 'teacher', 'gender': '女', 'teacher_team': '智能通信与网络团队',
         'organization': '信息学院', 'specialty': '无线网络', 'bio': '研究无线网络'},
        {'aic': 'AIC-2', 'name': '张伟', 'avatar_name': '张伟的分身',
         'person_type': 'teacher', 'gender': '男', 'teacher_team': '人工智能与视觉团队',
         'organization': '信通院', 'specialty': 'AI', 'bio': '研究大模型'},
    ]
    router = aa.AvatarAssistantRouter(database=None)
    monkeypatch.setattr(router, '_directory_rows', lambda: rows)
    monkeypatch.setattr(router, '_enabled_teams', lambda: ('智能通信与网络团队', '人工智能与视觉团队'))

    reply = router.catalog_reply(surname='张', gender='女', teacher_team='智能通信')
    assert '张敏' in reply and '张伟' not in reply
    assert not reply.startswith('平台公开分身（共') and '- 张敏（AIC：' not in reply

    # Verify list_avatars schema & entry tool guidance
    assert {'query', 'surname', 'gender', 'teacher_team', 'person_type', 'offset'} <= set(aa.LIST_AVATARS['parameters']['properties'])
    from avatar.conversation.agent_loop import run_agent

    recorded = {}
    calls = 0

    def capture(query='', offset=0, **filters):
        recorded.update(query=query, offset=offset, **filters)
        return reply

    async def stream(settings, *_):
        nonlocal calls
        calls += 1
        tool = next(t for t in settings['_tools'] if t['name'] == 'list_avatars')
        assert 'surname' in tool['parameters']['properties']
        if calls == 1:
            yield _react_probe_receipt(_react_probe_call('c1', 'list_avatars', {
                'query': '', 'offset': 0, 'surname': '张', 'gender': '女', 'teacher_team': '智能通信',
            }))
        else:
            tool_messages = [m for m in _[2] if isinstance(m, dict) and m.get('role') == 'tool']
            assert any('不要原样粘贴内部 JSON' in m.get('content', '') and '张敏' in m.get('content', '') for m in tool_messages)
            yield {'type': 'delta', 'text': '找到张敏老师。'}
            yield _react_probe_receipt(reason='stop')

    rag = SimpleNamespace(validate=lambda _: None)
    chat = SimpleNamespace(rag=rag, model_client=SimpleNamespace(stream=stream))
    rag.chat = chat

    async def run():
        context = await bind_entry_tools(
            chat, ({'context_tokens': 32768}, 'key', '测试', []),
            EntryToolContext('owner', 'aic', {'id': 'session'}, []),
            directory_reply=capture,
        )
        result = await run_agent(rag, context, '找姓张的女老师')
        assert '张敏' in result.text

    asyncio.run(run())
    assert recorded == {'query': '', 'offset': 0, 'surname': '张', 'gender': '女', 'teacher_team': '智能通信'}
