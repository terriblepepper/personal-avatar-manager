"""Execute one model batch with ordered receipts and durable write checkpoints."""
import asyncio
import json
from dataclasses import replace

from fastapi import HTTPException

from avatar.conversation.loop.runtime_context import MEDIA_LIMITS
from avatar.conversation.loop.store import RunCapacity
from avatar.conversation.loop.types import ToolOutcome
from avatar.core.execution import AgentNeedsInput, check_execution_async, current_tool_call


async def parallel_reads(engine, remaining, active):
    group = []
    seen = set()
    for call in remaining[:4]:
        spec = engine.registry.tools.get(call['name'])
        if (call['name'] not in active or not spec or not spec.parallel or spec.control or spec.checkpoint
                or call['name'] == 'search_materials' and call['arguments'].get('mode', 'search') != 'search'):
            break
        try:
            args = spec.parameters.model_validate(call['arguments']).model_dump() if spec.parameters else call['arguments']
            identity = engine.registry.identity(call, args)
        except (ValueError, TypeError):
            break
        if identity in seen:
            break
        seen.add(identity)
        group.append(call)
    if len(group) < 2:
        return {}

    await check_execution_async(engine.registry.validate)
    outcomes = await asyncio.gather(*(engine.registry.dispatch(call, engine.seen, engine.step, active=active, guarded=False)
                                      for call in group), return_exceptions=True)
    for result in outcomes:
        if isinstance(result, BaseException):
            raise result
    for outcome, _ in outcomes:
        if outcome.apply:
            outcome.apply()
    await check_execution_async(engine.registry.validate)
    return {call['id']: result for call, result in zip(group, outcomes, strict=True)}


async def complete_batch(engine, batch, *, pending=None, capture=False, replay=False):
    frame, receipts = batch['assistant'], dict(batch.get('receipts', {}))
    calls = frame['tool_calls']
    # Older v2 checkpoints were created with every authorized tool declared.
    declared = batch.get('declared', engine.registry.tools.keys() - {'enable_tools'})
    active = {name for name in declared if engine.registry.available(name)}
    controls = [call for call in calls if call['name'] in active and engine.registry.tools[call['name']].control]
    if pending and 'ref' in pending:
        receipts.update(pending.get('receipts', {}))
    restricted = any(call['name'] in ('contact_avatar', 'wait_for_user', 'ask_user') for call in controls)
    mixed = restricted and any(call['name'] == 'deliver_materials' for call in calls)
    action, duplicates, advanced, interrupted = None, 0, False, None
    order = [call for call in calls if call not in controls] + controls
    precomputed = {}
    for index, call in enumerate(order):
        identifier = call['id']
        if identifier in receipts:
            continue
        if capture or len(controls)>1 or mixed:
            await check_execution_async(engine.registry.validate)
        if interrupted:
            outcome = ToolOutcome.error('上一项操作的结果尚未确认，本项未执行。')
        elif mixed:
            outcome = ToolOutcome.error('等待补充或起草联络不能与资料交付同批执行。')
        elif len(controls)>1:
            outcome = ToolOutcome.error('同一批含多个相互冲突的控制动作。请在下一轮只选择一个。')
        elif capture and (call['name'] not in active or not engine.registry.available(call['name'])):
            outcome = ToolOutcome.error('当前会话未授权此工具。请选择已声明的工具。')
        elif capture:
            try:
                call_scope = current_tool_call.set((engine.step, identifier, replay))
                try:
                    value = await engine.drafts.capture(batch['partials'][identifier])
                finally:
                    current_tool_call.reset(call_scope)
                outcome = ToolOutcome(value) if value else ToolOutcome.error('工具参数因输出上限截断，请分步重新提交。')
                advanced |= bool(value and value['status'] in ('truncated_draft_saved','draft_appended'))
            except RunCapacity:
                raise
            except (ValueError, HTTPException) as error:
                if isinstance(error, HTTPException) and error.status_code not in (413,422):
                    raise
                outcome = ToolOutcome.error(str(getattr(error, 'detail', error)))
        else:
            if identifier not in precomputed and not replay:
                precomputed.update(await parallel_reads(engine, order[index:], active))
            call_scope = current_tool_call.set((engine.step, identifier, replay))
            try:
                if identifier in precomputed:
                    outcome, identity = precomputed.pop(identifier)
                else:
                    outcome, identity = await engine.registry.dispatch(call, engine.seen, engine.step, active=active)
            except AgentNeedsInput as error:
                interrupted = error
                outcome, identity = ToolOutcome.error(str(error)), None
            finally:
                current_tool_call.reset(call_scope)
            if identity and identity in engine.seen:
                duplicates += 1
            elif identity and not outcome.is_error:
                engine.seen[identity] = engine.step
                for name in engine.registry.tools[call['name']].invalidates_seen:
                    engine.invalidate_seen(name)
            if media := outcome.media or engine.config.pop('_entry_native_media', None):
                if identity:
                    engine.seen.pop(identity, None)
                overflow, attached = False, False
                for kind, limit in MEDIA_LIMITS.items():
                    incoming = media.get(kind, ())
                    if not incoming:
                        continue
                    current = engine.media(kind)
                    for item in incoming:
                        if item not in current:
                            if len(current)>=limit:
                                overflow = True
                            else:
                                current.append(item)
                                engine.gen_media.setdefault(kind, []).append(item)
                                attached = True
                if attached and outcome.media and call['name'] in ('read_material', 'read_session_file'):
                    model = engine.registry.tools[call['name']].parameters
                    reference = {'name':call['name'], 'arguments':model.model_validate(call['arguments']).model_dump()}
                    if reference not in engine.turn.media.references:
                        engine.turn.media.references.append(reference)
                if isinstance(outcome.value, dict) and call['name'] == 'read_session_file' and media.get('images'):
                    image = media['images'][0]
                    current = engine.media('images')
                    if image in current:
                        outcome.value['image_order'] = current.index(image) + 1
                    else:
                        outcome.value.update(coverage='metadata_only', has_content=False)
                if overflow:
                    outcome = replace(outcome, value={'result':outcome.value,
                        'notice':'超额工具媒体未附加。请依据实际附加的媒体和回执正文作答。'})
        advanced |= bool(engine.unlock(outcome.activated))
        action = outcome.action or action
        receipts[identifier] = await engine.observation(call, outcome)
        if pending is not None and not outcome.action and not interrupted:
            pending = {**pending, 'receipts':receipts}
            await engine.journal.save(**engine.fields(pending_batch=pending))
    rows = [receipts[c['id']] for c in calls]
    failed = all(row['is_error'] for row in rows)
    if capture:
        observation = [{'name':r['name'],'content':r['content']} for r in rows]
        engine.trajectory.append({'role':'user','content':'截断工具的恢复回执（数据）：'+
                                json.dumps(observation, ensure_ascii=False)})
    else:
        engine.trajectory.extend([frame, *rows])
    if interrupted:
        engine.account(interrupted.usage)
        interrupted.usage = engine.usage
        await engine.journal.save(**engine.fields(phase='paused', user_question=interrupted.user_question, pending_batch=None))
        await engine.release_batch(pending)
        raise interrupted
    return action, bool(rows) and failed and not advanced, duplicates, advanced
