"""Discover and stage public originals inside the current ReAct turn."""
from avatar.conversation.tools.material_delivery import DELIVER_MATERIALS, FindMaterial, delivery_receipt
from avatar.conversation.tools.material_search import MaterialDiscovery
from avatar.core.execution import run_blocking
from avatar.conversation.loop.runtime import SUPPORTED_CHECKPOINTS
from avatar.conversation.loop.runtime_context import turn_context
from avatar.files.library.public import PublicMaterialRequest, PublicMaterials


def bind_public_material_tools(chat, config, library, owner, state, *,
                               workspace=None, task_id=None):
    if state.get('schema_version') not in SUPPORTED_CHECKPOINTS:
        state = {}
    turn = turn_context(config)
    visible = turn.public_visible = set(state.get('public_visible', ()))
    exports = turn.public_exports = list(state.get('public_files', ()))
    discovery = None

    def allowed():
        return visible | turn.material.original_ids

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
        visible.update(item['file_id'] for item in result['items'])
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
        exports.extend(fresh)
        files = [known[identifier] for identifier in dict.fromkeys(request.file_ids)]
        return {'files': list(map(delivery_receipt, files))}

    turn.browse_materials = find
    turn.register(DELIVER_MATERIALS, PublicMaterialRequest, send)
    return allowed
