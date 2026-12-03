"""Discover and stage public originals inside the current ReAct turn."""
from avatar.conversation.tools.material_delivery import DELIVER_MATERIALS, FindMaterial, delivery_receipt
from avatar.conversation.tools.material_search import MaterialDiscovery
from avatar.core.execution import run_blocking
from avatar.conversation.loop.runtime import SUPPORTED_CHECKPOINTS
from avatar.files.library.public import PublicMaterialRequest, PublicMaterials


def bind_public_material_tools(chat, config, library, owner, store, state, *,
                               workspace=None, task_id=None):
    if state.get('schema_version') not in SUPPORTED_CHECKPOINTS:
        state = {}
    visible = set(state.get('public_visible', ()))
    exports = list(state.get('public_files', ()))
    discovery = None

    def allowed():
        turn = config.get('_tool_turn')
        return visible | (turn.material.original_ids if turn else set())

    def documents():
        return library.documents(public_only=True)

    async def find(request):
        nonlocal discovery
        if isinstance(request, dict):
            request = FindMaterial.model_validate(request)
        fresh = discovery is None
        if fresh:
            discovery = MaterialDiscovery(await run_blocking(documents), chat.rag.retrieve, refresh=documents)
        result = await discovery.page(request, fresh=fresh)
        found = {item['file_id'] for item in result['items']} - visible
        if found:
            await run_blocking(store.merge, {'public_visible': sorted(visible | found)})
            visible.update(found)
        return result

    public = PublicMaterials(chat)

    async def send(request):
        if isinstance(request, dict):
            request = PublicMaterialRequest.model_validate(request)
        requested = set(request.file_ids)
        if not requested.issubset(allowed()):
            raise ValueError('请先查找公开资料，再选择可见的原件 ID')
        known = {item['public_material_id']: item for item in exports}
        if len(known.keys() | requested) > 5:
            raise ValueError('本轮最多交付五份公开资料原件')
        originals = await run_blocking(public.prepare, owner, request, workspace, task_id,
                                       reserved={item['id'] for item in exports})
        fresh = []
        for item in originals:
            if prior := known.get(item['public_material_id']):
                if any(prior[key] != item[key] for key in ('filename', 'sha256', 'size')):
                    raise ValueError('已准备的资料原件有变化，请重新发起请求')
            else:
                fresh.append(item)
                known[item['public_material_id']] = item
        if fresh:
            await run_blocking(store.merge, {'public_files': [*exports, *fresh]})
            exports.extend(fresh)
        files = [known[identifier] for identifier in dict.fromkeys(request.file_ids)]
        return {'files': list(map(delivery_receipt, files))}

    config['_public_material_ready'] = lambda: bool(allowed())
    config['_react_public_files'] = exports
    config['_browse_materials'] = find
    config.setdefault('_entry_tools', []).append(DELIVER_MATERIALS)
    config.setdefault('_entry_parameters', {})['deliver_materials'] = PublicMaterialRequest
    config.setdefault('_react_handlers', {})['deliver_materials'] = send
    return allowed
