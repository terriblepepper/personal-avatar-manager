"""Bind the current actor's authorized retrieval and sandbox to one execution turn."""
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException
from pathlib import Path

from pydantic import Field

from avatar.core.text_budget import AgentText
from avatar.core.execution import run_blocking
from avatar.rag.reading import ReadRequest
from avatar.conversation.tools.material_delivery import SearchArguments
from avatar.contracts.tool_arguments import ToolArguments
from avatar.conversation.avatar_assistant import LIST_AVATARS, CatalogArguments
from avatar.conversation.loop.file_context import load_explicit_files
from avatar.conversation.loop.runtime import SUPPORTED_CHECKPOINTS
from avatar.conversation.loop.types import ToolOutcome
from avatar.conversation.loop.runtime_context import turn_context
from avatar.files.conversation.session_files import SessionFiles
from avatar.files.parsing import PLAIN_TEXT_EXTENSIONS
from avatar.models.context_budget import input_budget
from avatar.models.trace import private_preview
from avatar.sandbox.tool import BashArguments, PythonArguments


class SessionDirectoryRequest(ToolArguments):
    query: AgentText = ''
    offset: int = Field(default=0, ge=0, le=2**31-1)


class SessionFileRequest(ToolArguments):
    file_id: str = Field(min_length=1, max_length=80)
    offset: int = Field(default=0, ge=0, le=2**31-1, description='文本字节偏移或文档页内字符偏移。')
    page: int = Field(default=1, ge=1, le=2**31-1, description='文档页码，按返回的 next.start 续读。')


def is_session_html(item):
    return item.get('content_type') == 'text/html' or item.get('filename', '').lower().endswith(('.htm', '.html'))


@dataclass(frozen=True)
class EntryToolContext:
    owner: str
    aic: str
    session: dict
    files: list
    include_private: bool = False


@dataclass(frozen=True)
class SessionFileAccess:
    conversation: str
    owner: str | None = None
    grants: Callable | None = None


async def bind_entry_tools(chat, context, entry, *, sandbox=None, status=None, directory_reply=None,
                           progress=None, session_access=None, temporary_files=None, snapshot=None):
    """Keep grants and source revisions in Python; only schemas and sanitized results reach the LLM."""
    config, key, system, history = context
    owner, aic, session, files = entry.owner, entry.aic, entry.session, entry.files
    include_private = entry.include_private
    scope = (owner, aic, session, files, include_private)
    store = config.get('_run_store')
    turn = turn_context(config)
    if snapshot is None:
        snapshot = turn.checkpoint
    state = snapshot if snapshot is not None else await run_blocking(store.load) if store else {}
    turn.checkpoint = state if store else None
    current_schema = state.get('schema_version') in SUPPORTED_CHECKPOINTS
    saved = state.get('entry_material', {})
    sources = list(saved.get('sources', ())) if current_schema else []
    revisions = {tuple(identity): revision for identity, revision in saved.get('revisions', ())}
    if revisions:
        config.update(_rag_access={'originals':True,'scope':scope,'revisions':list(revisions.items())}, _material_sources=sources)
        await run_blocking(chat.rag.validate, context)
    turn.material.keys.update(revisions if current_schema else ())
    outputs = config.setdefault('_generated_files', [])
    session_files = temporary_files

    def explicit_image_order(identifier, page):
        return next((item['image_order'] for item in config.get('_explicit_session_files', ())
                     if item.get('id') == identifier and item.get('image_page', 1) == page and item.get('image_order')), None)


    previous_reads = state.get('session_file_reads', state.get('generated_reads', {}))
    source_checks = state.get('session_source_checks', {})
    if not current_schema:
        source_checks = {**source_checks, **previous_reads}
        previous_reads = {}
    if session_access is not None:
        session_files = SessionFiles(chat.chat_files, session_access.owner or owner, session_access.conversation, previous_reads,
                                    grants=session_access.grants, sandbox_ids=[f['id'] for f in (*files,*config.get('_agent_saved_files',()))], outputs=outputs,
                                    staged_reads=state.get('staged_html_reads') if current_schema else None,
                                    source_checks=source_checks)
        config.update(_session_file_scope=session_access.conversation, _load_session_source=session_files.html,
                      _session_read_proofs=session_files.proofs,
                      _validate_session_files_in=session_files.validate_in)
        await run_blocking(session_files.validate)
        if files:
            originals,images = await run_blocking(load_explicit_files,session_files,files,config,sandbox=sandbox is not None)
            config['_explicit_session_files'] = originals
            if images:
                config['_explicit_image_inputs'] = images
                config['_image_inputs'] = (images+list(config.get('_image_inputs',())))[:5]
            if store:
                await run_blocking(store.merge,{'session_file_reads':dict(session_files.proofs)})
    elif temporary_files is not None:
        config['_load_session_source'] = session_files.html
    elif previous_reads or source_checks:
        raise HTTPException(409, '此前读取的原件已失去会话授权')

    if session_files is not None:
        for item in state.get('files', ()):
            if item.get('html_mode'):
                session_files.staged_reads.setdefault(item['id'], item['sha256'])
        turn.session_files = session_files
        known_files = files or outputs or config.get('_agent_saved_files')
        if not known_files:
            if temporary_files is not None:
                directory = await run_blocking(session_files.discover, '', 0)
            else:
                directory = await run_blocking(session_files.files.discover, session_files.owner,
                    session_files.conversation, '', 0, grants=session_files.grants)
            known_files = directory['items']
        config['_has_session_files'] = bool(known_files)

    refs = list(state.get('tool_media_refs', ()))
    if current_schema and 'tool_media_refs' not in state:
        for source in state.get('session_image_ids', ()):
            identifier, page = (source, 1) if isinstance(source, str) else source
            refs.append({'name':'read_session_file', 'arguments':{'file_id':identifier, 'page':page}})
        refs.extend({'name':'read_material', 'arguments':args} for args in state.get('material_media', ()))
    explicit_media = {'images': config.get('_image_inputs', ()), 'audio':config.get('_audio_inputs', ())}
    media_step = state.get('tool_media_step', state.get('step', 0))
    for ref in refs:
        if ref['name'] == 'read_session_file':
            if not config.get('vision_enabled'):
                continue
            request = SessionFileRequest.model_validate(ref['arguments'])
            if not session_files or (session_access is not None and request.file_id not in session_files.proofs):
                raise HTTPException(409, '此前的视觉原件授权已改变')
            result = await run_blocking(session_files.read, request.file_id, request.offset, request.page,
                                        sandbox=sandbox is not None, vision=True)
            if not (image := result.get('image_input')):
                raise HTTPException(409, '此前读取的文件画面已不可用')
            turn.media.add({'images':[image]}, ref, step=media_step, explicit=explicit_media)
        elif ref['name'] == 'read_material':
            request = ReadRequest.model_validate(ref['arguments'])
            observation = await chat.rag.read_tool(
                scope, request, vision=bool(config.get('vision_enabled')),
                audio=bool(config.get('audio_enabled')) and config.get('api_format') in ('openai', 'gemini'))
            if any(revisions.get(tuple(key)) != revision for key, revision in observation.revisions):
                raise HTTPException(409, '此前读取的资料媒体已改变')
            turn.media.add({'images':observation.images,'audio':observation.audio}, ref,
                           step=media_step, explicit=explicit_media)

    def tool(name, description, schema, execute, *, parameters=None):
        turn.register({'name':name, 'description':description,
                       'parameters':schema.model_json_schema() if parameters is None else parameters},
                      schema, execute)

    def remember_files():
        if store:
            turn.file_reads = {'session_file_reads':dict(session_files.proofs),
                               'staged_html_reads':dict(session_files.staged_reads)}

    async def list_files(request):
        result = await run_blocking(session_files.discover, request.query, request.offset)
        remember_files()
        return result

    async def read_file(request):
        room = config.get('_session_page_bytes')
        if room is None:
            room = max(4, (input_budget(config)*3-512)//2)
        capacity = len(config.get('_image_inputs', ())) < 5 or explicit_image_order(request.file_id, request.page)
        result = await run_blocking(session_files.read, request.file_id, request.offset, request.page,
                                    sandbox=sandbox is not None, limit=min(room, 256*1024),
                                    vision=bool(config.get('vision_enabled') and capacity))
        if config.get('vision_enabled') and not capacity and (result['content_type'].startswith('image/')
                or result['filename'].lower().endswith(('.pdf','.doc','.docx'))):
            result['notice'] = '本次已有五张显式图片，请缩小范围'
        media = None
        if image := result.pop('image_input', None):
            explicit = config.get('_image_inputs', ())
            if image in explicit:
                result['image_order'] = explicit.index(image) + 1
            else:
                media = {'images':[image]}
        remember_files()
        return ToolOutcome(result, media=media)

    def observe(observation):
        def apply():
            for identity, revision in observation.revisions:
                if identity in revisions and revisions[identity] != revision:
                    raise HTTPException(409, '资料或权限已变化，请重新提问')
                revisions[identity] = revision
            for source in observation.sources:
                if source not in sources:
                    sources.append(source)
            proof = {'originals':True, 'scope':scope, 'revisions':list(revisions.items())}
            config.update(_rag_access=proof, _material_sources=sources)
            turn.material.record(sources, revisions)
        media = {'images':observation.images, 'audio':observation.audio} if observation.images or observation.audio else None
        return ToolOutcome({**observation.content, 'sources':observation.sources}, media=media, apply=apply)

    async def search(request):
        if request.mode == 'search':
            return observe(await chat.rag.search_tool(scope, request))
        if turn.browse_materials is not None:
            return await turn.browse_materials(request)
        return observe(await chat.rag.browse_tool(scope, request))

    async def read_material(request):
        return observe(await chat.rag.read_tool(
            scope, request, vision=bool(config.get('vision_enabled')),
            audio=bool(config.get('audio_enabled')) and config.get('api_format') in ('openai', 'gemini')))

    tool('search_materials', '检索授权资料正文与文件 ID。用 files 查找原件、directories 浏览目录，offset 分页。',
         SearchArguments, search)
    tool('read_material', '按 file_id 读取授权原件的正文、图片或音视频片段。按 next 续读，search 定位正文。',
         ReadRequest, read_material)
    if session_files:
        tool('list_session_files', '分页查找本会话授权的文件。query 可留空。', SessionDirectoryRequest, list_files)
        tool('read_session_file', '按文件 ID 与游标读取本会话授权原件。', SessionFileRequest, read_file)
    if directory_reply:
        async def list_avatars(request):
            filters = {
                key: getattr(request, key)
                for key in ('surname', 'gender', 'teacher_team', 'person_type')
                if getattr(request, key)
            }
            if filters:
                reply = await run_blocking(directory_reply, request.query, request.offset, **filters)
            else:
                reply = await run_blocking(directory_reply, request.query, request.offset)
            return '平台公开目录查询结果（请使用简洁自然的中文回答用户，不要原样粘贴内部 JSON）：\n' + reply
        turn.register(LIST_AVATARS, CatalogArguments, list_avatars)
    if status:
        async def application_status(_):
            return await run_blocking(status)
        tool('application_status', '查看本人的分身申请与审核状态。', ToolArguments, application_status)

    executor = None
    if sandbox:
        def should_promote(item):
            suffix = Path(item['filename']).suffix.lower()
            return suffix in {'.csv', '.tsv'} or (
                not (item.get('content_type') or '').startswith('text/') and suffix not in PLAIN_TEXT_EXTENSIONS)

        turn.promote_sandbox = any(map(should_promote, files))
        executor = sandbox(session_files.sandbox_inputs if session_files else dict)
        config['_close_sandbox_session'] = executor.aclose
        config['_sandbox_source_preview'] = lambda source: private_preview(source, key)
        tool('run_bash', '在本任务独占的离线工作区使用受限 Bash 整理文件、查询和打包。与 run_python 共用工作文件。交付物写入 outputs/。',
             BashArguments, executor.execute, parameters=executor.arguments_schema(BashArguments))
        tool('run_python', '在隔离环境执行 Python 源码并返回回执。用已授权文件 ID 提供输入，生成文件写入 outputs/。支持 NumPy、pandas、Matplotlib、Pillow 和 pypdf。',
             PythonArguments, executor.execute, parameters=executor.arguments_schema())

    if state.get('sandbox') or config.get('_agent_checkpoint', {}).get('sandbox_attempted'):
        if executor is None:
            raise HTTPException(409, '此前沙箱权限已撤回，未恢复其结果')
        await executor.restore()

    def validate():
        if session_files:
            session_files.validate()
        if revisions:
            chat.rag.validate(context)
        if validate_sandbox := config.get('_validate_sandbox'):
            validate_sandbox()

    config['_validate_entry_results'] = validate
    return context
