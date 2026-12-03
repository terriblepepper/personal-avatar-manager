"""Bind present conversation capabilities to atomic ReAct tools."""
from pydantic import BaseModel, ConfigDict

from avatar.conversation.collaboration.intent import CONTACT_AVATAR, ContactArguments
from avatar.conversation.collaboration.tools import ARGUMENTS
from avatar.conversation.loop.completion import FinishGate
from avatar.conversation.loop.context import READ_STEP_RECEIPT, ReceiptArguments
from avatar.conversation.loop.drafts import APPEND_HTML_DRAFT, AppendHtmlDraft
from avatar.conversation.loop.entry_tools import is_session_html
from avatar.conversation.loop.registry import ToolRegistry
from avatar.conversation.loop.runtime_context import turn_context
from avatar.conversation.loop.types import ToolOutcome
from avatar.conversation.tools.builtin import CURRENT_TIME, beijing_time
from avatar.conversation.tools.html import CREATE_HTML, WebPage
from avatar.conversation.tools.html_revision import EDIT_HTML, EditHtml, expand_revision
from avatar.conversation.tools.material_delivery import DELIVER_MATERIALS
from avatar.files.library.public import PublicMaterialRequest
from avatar.core.execution import AskUser, run_blocking


class EmptyArguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


def bind_tools(chat, config, question, validate, trace, context, drafts, delivery, policy):
    registry = ToolRegistry(validate, trace)
    gate = FinishGate(config, policy, delivery, drafts)
    turn = turn_context(config)

    async def clock(_):
        return beijing_time()
    registry.add(CURRENT_TIME, clock, EmptyArguments, parallel=True)
    registry.add(READ_STEP_RECEIPT, context.read_receipt, ReceiptArguments, disclosure='state', parallel=True,
                 when=lambda: bool(context.receipt_refs))

    def has_public_targets():
        return turn.public_visible is not None and bool(turn.public_visible or turn.material.original_ids)

    def has_material_targets():
        return bool(turn.material.keys or config.get('_recent_material_ids')
                    or config.get('_material_sources') or delivery and delivery.visible_ids or has_public_targets())

    def has_session_files():
        return bool(config.get('_has_session_files') or config.get('_explicit_session_files')
                    or config.get('_agent_saved_files') or config.get('_generated_files'))

    def has_session_html():
        staged = any(is_session_html(item) and item.get('html_mode') for item in config.get('_generated_files', ()))
        return staged or bool(turn.session_files and turn.session_files.has_read_html())

    state_tools = {'read_material': has_material_targets, 'read_session_file': has_session_files,
                   'list_session_files': has_session_files, 'deliver_materials': has_public_targets}
    summaries = {'run_python':'沙箱计算、分析和绘图', 'run_bash':'受限 Bash 文件处理与命令编排'}

    def register_entry(definition, parameters, handler):
        name = definition['name']
        when = state_tools.get(name)
        summary = summaries.get(name, '')
        promoted = name in ('run_bash', 'run_python') and turn.promote_sandbox
        disclosure = 'state' if when else 'deferred' if summary and not promoted else 'core'
        registry.add(definition, handler, parameters,
                     checkpoint=name in ('run_python', 'run_bash', 'deliver_materials'),
                     disclosure=disclosure, summary=summary, when=when,
                     parallel=name in ('list_avatars', 'application_status', 'search_materials', 'read_material'),
                     invalidates_seen=('list_session_files',) if name in ('run_python', 'run_bash') else ())

    for tool in turn.tools.values():
        register_entry(tool.definition, tool.parameters, tool.execute)
    for definition in config.get('_entry_tools', ()):
        async def handler(args, name=definition['name']):
            return await config['_execute_entry_tool'](name, args)
        if definition['name'] not in turn.tools:
            register_entry(definition, None, handler)

    async def terminal(args, definition):
        name = definition['name']
        minimum = definition['parameters'].get('properties', {}).get('content', {}).get('minLength', 0)
        if len(args.content)<minimum:
            return ToolOutcome.error('请在 content 中提供对最新补充的实际回复，再结束任务。')
        action = {'name':name, 'arguments':args.model_dump()}
        if error := gate.check(args.content, action):
            return ToolOutcome.error(error)
        return ToolOutcome({'status':'confirmed'}, action=action)

    for definition in config.get('_tools', ()):
        name = definition['name']
        if name in ARGUMENTS:
            async def action(args, definition=definition):
                return await terminal(args, definition)
            registry.add(definition, action, ARGUMENTS[name], control=True)

    if config.get('_allow_user_questions', True) and not policy.require_terminal_tool:
        async def ask(args):
            pending = args.pending()
            return ToolOutcome({'status':'waiting_for_user','question_id':pending['id']},
                               action={'name':'ask_user','arguments':pending})
        registry.add({'name':'ask_user', 'description':'仅在任务缺少必要信息时发起一个具体提问，可附最多三个建议。',
                      'parameters':AskUser.model_json_schema()}, ask, AskUser, control=True)

    if config.get('_html_enabled'):
        def stage(result):
            artifact = result.get('artifact', result)
            if artifact.get('sha256') and turn.session_files:
                turn.session_files.staged_reads[artifact['id']] = artifact['sha256']
            return result

        async def create(args):
            return stage(await drafts.artifact(args.model_dump()))

        async def edit(args):
            expanded = await run_blocking(expand_revision, args, config['_load_session_source'])
            return stage(await drafts.artifact(expanded))

        async def append(args):
            return stage(await drafts.append(args.model_dump()))

        registry.add(CREATE_HTML, create, WebPage, checkpoint=True, invalidates_seen=('list_session_files',), long_timeout=True,
                     disclosure='core' if policy.require_html else 'deferred', summary='生成网页或 HTML 动画')
        if config.get('_load_session_source'):
            registry.add(EDIT_HTML, edit, EditHtml, checkpoint=True, disclosure='state', when=has_session_html,
                         invalidates_seen=('list_session_files',), long_timeout=True)
        registry.add(APPEND_HTML_DRAFT, append, AppendHtmlDraft, checkpoint=True, disclosure='state',
                     when=lambda: bool(drafts.active), invalidates_seen=('list_session_files',), long_timeout=True)

    if delivery:
        def has_send_targets():
            return bool(delivery.candidates())

        registry.add(DELIVER_MATERIALS, delivery.execute, PublicMaterialRequest, checkpoint=True, disclosure='state',
                     when=has_send_targets)
        turn.browse_materials = delivery.browse
        if conversation := config.get('_personal_conversation'):
            async def contact(args):
                document = await run_blocking(chat.dialogues.intent.loop_draft, config['_material_owner'],
                                              conversation, question, args.model_dump(), config.get('_generated_files', ()))
                return ToolOutcome({'status':'awaiting_owner_confirmation'},
                                   action={'name':'contact_avatar','arguments':document})
            registry.add(CONTACT_AVATAR, contact, ContactArguments, control=True,
                         disclosure='deferred', summary='起草分身消息或任务')

    return registry, gate
