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
from avatar.sandbox.python_tool import AtomicPython, PythonArguments
from tests.support import (
    _react_probe_call,
    _react_probe_definition,
    _react_probe_receipt,
    _run_react_probe,
)


def test_repeated_python_action_keeps_result():
    from avatar.core.execution import current_tool_call

    calls=[]
    checkpoint={}
    files={'original':b'original'}
    async def execute(owner,resources,script,args,**kwargs):
        assert owner == 'visitor'
        calls.append(resources[script])
        return {'status':'success','stdout':['1986569672'],'files':[]}
    def merge(patch, *, expected):
        assert checkpoint.get('sandbox')==expected['sandbox']
        checkpoint.update(patch)
    store=SimpleNamespace(load=lambda: checkpoint,merge=merge)
    runtime=SimpleNamespace(execute=execute)
    def inputs():
        return {'original':{'path':'inputs/original/file.txt','read':lambda: files['original']}}
    def new_tool(config):
        return AtomicPython(runtime,config,owner='owner',caller='visitor',conversation='c1',inputs=inputs)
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
    assert config['_sandbox_succeeded'] and config['_generated_files']==[]


def test_distinct_actions_stop_at_task_attempt_cap():
    calls=[]
    async def execute(owner,resources,script,args,**kwargs):
        calls.append(resources[script])
        return {'status':'success','stdout':'','files':[]}
    tool=AtomicPython(SimpleNamespace(execute=execute),{},owner='owner',conversation='c1',inputs=dict)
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
        return AtomicPython(SimpleNamespace(execute=execute),config,owner='owner',conversation='c1',inputs=dict)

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


def test_opensandbox_rejects_unsafe_resources_and_cleans_accounts(tmp_path):
    from avatar.sandbox.limits import collect_inputs, user_workspace
    for name in ('../a', '/root', 'https/item', '_runtime/meta', 'x/../a', 'a\\b'):
        with pytest.raises(ValueError):
            collect_inputs({name: b'x'}, {}, 64*1024**2)
    data = b'x' * (9 * 1024**2)
    assert collect_inputs({'a': data}, {}, len(data)) == {'a': data}
    with pytest.raises(ValueError):
        collect_inputs({'a': data}, {'https/ref': b'x'}, len(data))
    with user_workspace(tmp_path, '../account-a') as a, user_workspace(tmp_path, 'account-b') as b:
        assert a.parent != b.parent and a.parent.parent == b.parent.parent == tmp_path / 'workspaces'
        (a / 'same.txt').write_bytes(b'a')
        assert not (b / 'same.txt').exists()
        assert a.stat().st_mode & 0o777 == 0o700
    assert not a.exists() and not b.exists()


def test_opensandbox_stages_verified_input_and_detects_replacement(tmp_path):
    from fastapi import HTTPException
    from avatar.files.conversation.resources import scan_input
    from avatar.sandbox.effects import file_versions
    from avatar.sandbox.limits import collect_inputs, user_workspace

    original = tmp_path / 'original.txt'
    data = b'x' * (2 * 1024**2 + 1)
    original.write_bytes(data)

    def scan(limit, keep):
        with original.open('rb') as source:
            return scan_input(source, limit, keep=keep)

    resources = {}
    file_versions({'id': {'path': 'inputs/a', 'scan': scan}}, ['id'], resources, len(data))
    with user_workspace(tmp_path, 'account') as work:
        staged = collect_inputs(resources, {}, len(data), work)['inputs/a']
        assert staged.parent == work and staged.read_bytes() == data
    original.write_bytes(b'y' * len(data))
    with user_workspace(tmp_path, 'account') as work, pytest.raises(HTTPException) as exc:
        collect_inputs(resources, {}, len(data), work)
    assert exc.value.status_code == 409 and not work.exists()


def test_opensandbox_stream_and_export_budgets():
    from avatar.sandbox import opensandbox_backend as sdk
    from avatar.sandbox.limits import MIB, validate_exported_files
    block = b'x' * MIB
    async def raw():
        for _ in range(31):
            yield block
    async def consume():
        async for _ in sdk.BoundedStream(raw()):
            pass
    with pytest.raises(sdk.SandboxExecutionError, match='30 MiB'):
        asyncio.run(consume())
    with pytest.raises(ValueError):
        validate_exported_files([('unsafe.sh', b'')], 32*MIB)
    assert len(validate_exported_files([('large.txt', block*31)], 32*MIB)[0]['data']) == 31*MIB
    with pytest.raises(sdk.SandboxExecutionError):
        validate_exported_files([('a.txt', block*8)]*3, 23*MIB)


def test_live_sandbox_limits_apply_when_a_slot_is_granted():
    from avatar.core.resource_budget import SandboxBudget
    from avatar.sandbox.limits import SandboxConcurrencyLimiter

    async def run():
        from contextlib import AsyncExitStack
        old = SandboxBudget(concurrency=1)
        larger = SandboxBudget(per_user=2, storage_mib=128)
        limiter = SandboxConcurrencyLimiter(old)
        async with AsyncExitStack() as slots:
            for n in range(40):
                assert await asyncio.wait_for(slots.enter_async_context(limiter.acquire(str(n))), 1) == old
            queued = limiter.acquire('0')
            waiting = asyncio.create_task(queued.__aenter__())
            await asyncio.sleep(0)
            assert not waiting.done()
            limiter.configure(larger)
            assert await asyncio.wait_for(waiting, 1) == larger
            await queued.__aexit__(None, None, None)
        assert not limiter.accounts

    asyncio.run(run())


def test_opensandbox_sdk_contract_and_error_outcomes(tmp_path, monkeypatch):
    from hashlib import sha256
    import base64
    import json
    import httpx
    from avatar.core.config import Settings
    from avatar.sandbox import opensandbox_backend as sdk
    from avatar.sandbox.backend import SandboxExecutionError, SandboxUnavailable
    from opensandbox.exceptions import SandboxConnectionException

    settings = Settings(data_dir=tmp_path, sandbox_enabled=True, sandbox_api_key='fixture', sandbox_pool_enabled=False)
    backend = sdk.OpenSandboxBackend(settings)
    sent, boxes, events = [], [], []
    disposed = []
    discard = backend.pool.discard
    def observe_discard(box, *, completed=False):
        disposed.append(completed)
        return discard(box, completed=completed)
    monkeypatch.setattr(backend.pool, 'discard', observe_discard)
    staging_users = []
    user_workspace = sdk.user_workspace
    def stage(root, user):
        staging_users.append(user)
        return user_workspace(root, user)
    monkeypatch.setattr(sdk, 'user_workspace', stage)
    waiting = asyncio.Event()
    mode = 'success'
    output = bytearray(b'v1')
    result = SimpleNamespace(exit_code=0, error=None)

    async def create(image, **options):
        sent.append(options)
        if mode == 'offline':
            raise SandboxConnectionException('refused')

        async def run(argv, *, handlers):
            if argv[3] == 'guard':
                await handlers.on_stdout(SimpleNamespace(text=f'avatar-report-v1 {5120 * 1024**2}'))
            else:
                assert events[-1] == 'authorize'
                if mode == 'api-unknown':
                    raise sdk.SandboxApiException('unknown status')
                if mode in ('lost', 'oom'):
                    raise SandboxConnectionException('lost')
                if mode == 'oversize':
                    await handlers.on_stdout(SimpleNamespace(text='x'*(1024**2+1)))
                if mode == 'wait':
                    waiting.set()
                    await asyncio.Event().wait()
                assert argv[3] == 'run-report'
                await handlers.on_stdout(SimpleNamespace(text='6\n'))
                listing = []
                if mode in ('delta','corrupt-file'):
                    row = ['result.txt', len(output), sha256(output).hexdigest()]
                    if mode == 'corrupt-file':
                        row[2] = '0' * 64
                    if output == b'v1':
                        row.append(base64.b64encode(output).decode())
                    listing.append(row)
                if mode != 'missing-frame':
                    await handlers.on_stdout(SimpleNamespace(text=f'\nAVATAR-REPORT-{argv[5]} '+json.dumps(listing)+'\n'))
            return result

        async def write(entries):
            assert all(e.mode == 400 and e.path.startswith(sdk.DISK) for e in entries)
            events.append('write')
            writes.extend(e.path for e in entries)

        async def download(path):
            assert path == '/workspace/outputs/result.txt'
            async def contents():
                yield bytes(output)
            return contents()

        writes = []
        box = SimpleNamespace(commands=SimpleNamespace(run=run), writes=writes,
                              files=SimpleNamespace(write_files=write, read_bytes_stream=download),
                              get_info=AsyncMock(return_value=SimpleNamespace(status=SimpleNamespace(
                                  reason='OOMKilled' if mode == 'oom' else '', message=''))),
                              kill=AsyncMock(), close=AsyncMock())
        boxes.append(box)
        return box

    monkeypatch.setattr(sdk.Sandbox, 'create', create)

    async def invoke(timeout=10):
        return await backend.execute('../account', {'task.py': b'print(6)'}, 'task.py', [],
                                     timeout=timeout, authorize=lambda: events.append('authorize'))

    async def check():
        nonlocal mode
        assert (await invoke())['stdout'] == ['6']
        assert staging_users == []
        policy = sent[0]['network_policy']
        assert policy.default_action == 'deny' and policy.egress == []
        assert sent[0]['resource'] == {'cpu': '1', 'memory': '512Mi', 'ephemeral-storage': '5120Mi'}
        assert 'volumes' not in sent[0] and 'DATABASE_URL' not in sent[0]['env']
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
        mode = 'oom'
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
            if expected == [b'v2']:
                output[:] = b'v2'
            await session.sync_inputs({'step.py': b'pass', 'inputs/a': b'original'})
            step = await session.run_python('step.py', [], authorize=authorize)
            assert step['stdout'] == ['6'] and [f['data'] for f in step['files']] == expected
        assert boxes[-1].writes.count(sdk.DISK + 'inputs/a') == 1
        assert len(set(boxes[-1].writes)) == 4
        assert staging_users == ['account']  # Only the streamed v2 output needed disk staging.
        original = b'original'
        verified = sdk.VerifiedInput(len(original), lambda sink: sink.write(original), sha256(original).hexdigest())
        await session.sync_inputs({'inputs/new': verified})
        await session.sync_inputs({'inputs/new': verified})
        assert staging_users == ['account','account'] and boxes[-1].writes.count(sdk.DISK+'inputs/new') == 1
        assert not list(settings.sandbox_data_dir.glob('workspaces/*/run-*'))
        await session.aclose()
        assert not backend.tasks and not backend.limiter.accounts
        probe = SimpleNamespace(connection_config=backend.connection(), id='f44047f0-7f65-4151-8d46-768424acd53e')
        response_status = 204
        def control(request):
            assert request.headers['OPEN-SANDBOX-API-KEY'] == 'fixture'
            return httpx.Response(response_status)
        backend.control = httpx.AsyncClient(transport=httpx.MockTransport(control))
        for response_status,message in ((401,'权限'),(403,'权限'),(404,'过期'),(409,'冲突'),(413,'大小')):
            with pytest.raises(SandboxExecutionError,match=message):
                await backend._control_put(probe,'avatar-code/nonce/python',content=b'sample')
        response_status = 404
        with pytest.raises(httpx.HTTPStatusError):
            await backend._control_put(probe,'avatar-lease',json={})
        await backend.aclose()
        assert disposed == [True] + [False] * 9
        assert len(boxes) == 10 and all(box.kill.await_count == box.close.await_count == 1 for box in boxes)

    asyncio.run(check())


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
            assert not {'read_material','send_material','read_step_receipt'} & set(active)
            yield _react_probe_receipt(_react_probe_call('search','search_materials',{'query':'资料'}))
        elif len(requests)==2:
            assert active[:len(requests[0])]==requests[0]
            assert {'read_material','send_material','read_step_receipt'} <= set(active)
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
    from avatar.conversation.loop.entry_tools import bind_entry_tools, EntryToolContext, SessionFileAccess
    from avatar.conversation.loop.store import MemoryRunStore

    app, client, _ = context
    chat = app.state.chat
    actor = client.get('/api/auth/me').json()['user']
    session = chat.session(actor['id'], 'assistant')
    data = io.BytesIO()
    pages = [Image.new('RGB', (40, 40), color) for color in ('red','blue','green','yellow','purple','gray')]
    pages[0].save(data, format='PDF', save_all=True, append_images=pages[1:])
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
        report = json.loads(await config['_execute_entry_tool']('read_session_file', {'file_id':file['id'], 'page':2}))
        assert report['has_content'] and report['image_page'] == 2 and report['image_order'] == 2
        assert 'image_input' not in report and 'sandbox' not in report
        assert len(config['_image_inputs']) == 2 and config['_image_inputs'][1] != first
        resumed = await bind()
        assert resumed['_image_inputs'] == config['_image_inputs']
        for page in range(3, 7):
            receipt = json.loads(await config['_execute_entry_tool']('read_session_file', {'file_id':file['id'], 'page':page}))
            assert receipt['image_page'] == page and receipt['image_order'] == min(page, 5)
        assert len(config['_image_inputs']) == 5 and config['_image_inputs'][0] == first
        store.merge({'session_image_ids':[file['id']]})
        assert (await bind())['_image_inputs'] == [first]
        text_only = await bind(False)
        assert not text_only.get('_image_inputs')
        chat.chat_files.reference_enabled(actor['id'], session['id'], file['id'], False)
        with pytest.raises(HTTPException) as revoked:
            await bind()
        assert revoked.value.status_code == 409

    asyncio.run(read())


def test_town_scan_reads_first_page_without_a_sandbox(tmp_path):
    import hashlib
    from PIL import Image
    from avatar.conversation.loop.town import TemporarySessionFiles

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


def test_sandbox_metadata_pins_workspace_inode_and_recognizes_dead_notification(tmp_path):
    import ctypes
    import errno
    import os
    import stat
    from sandbox.runner_metadata import MetadataService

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
