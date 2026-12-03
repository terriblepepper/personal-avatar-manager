"""Owner-only lookup and original attachment delivery for a personal conversation."""
import re
from typing import Literal

from fastapi import HTTPException
from pydantic import ConfigDict, Field, model_validator

from avatar.conversation.tools.schemas import ToolArguments
from avatar.conversation.tools.material_search import MaterialDiscovery
from avatar.core.chat_messages import existing_user_table, message_query
from avatar.core.text_budget import AgentText
from avatar.core.execution import run_blocking
from avatar.files.library.delivery import SavedMaterials
from avatar.files.library.public import PublicMaterialRequest
from avatar.rag.query import FileQuery


class FindMaterial(ToolArguments):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    query: AgentText = ''
    folder: str = Field(default='',max_length=512,description='逻辑目录完整路径，留空从根目录查找。文件模式包含子目录。')
    mode: Literal['files','directories'] = 'files'
    sort: Literal['relevance','latest'] = Field(default='relevance',description='需按作品发布日期查找时选 latest，query 只填主题。')
    offset: int = Field(default=0, ge=0, le=2**31-1)


class SearchArguments(FileQuery):
    query: AgentText = ''
    mode: Literal['search', 'files', 'directories'] = 'search'
    sort: Literal['relevance', 'latest'] = 'relevance'
    offset: int = Field(default=0, ge=0, le=2**31-1)

    @model_validator(mode='after')
    def search_required(self):
        if self.mode == 'search' and not self.query:
            raise ValueError('search 模式需要 query')
        if self.mode != 'search' and (self.alternatives or self.file_ids or self.filename or
                self.file_type or self.section or self.page_start or self.page_end or self.source):
            raise ValueError('目录浏览只接受 query、folder、sort 和 offset')
        if self.mode == 'search' and (self.offset or self.sort != 'relevance'):
            raise ValueError('分页和排序仅适用于 files 或 directories 模式')
        return self


def valid_reply(text, ids):
    markers = re.findall(r'(?m)^[ \t]*\[\[attachment:([^\s\[\]]+)\]\][ \t]*$', text)
    protected = r'/api/(?:me/attachments|chat/files|conversations/[^/\s]+/files(?:/|\b)|files/|dialogues/)'
    prose = re.sub(r'(?ms)^ {0,3}([~]{3,}|[\x60]{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*(?:\n|$)', '', text)
    local_uri = r'(?<!\w)(?:(?:sandbox|blob|file):\S|data:[^\s,]*,)'
    return (text.count('[[attachment:') == len(markers) == len(set(markers))
            and set(markers).issubset(ids) and not re.search(protected, text, re.I)
            and not re.search(local_uri, prose, re.I))


DELIVER_MATERIALS = {
    'name': 'deliver_materials',
    'description': '当前请求明确索取原件时，选择已授权的资料 ID 交付，最多五份。回答保存后生效。仅查找或解释时不发送。',
    'parameters': PublicMaterialRequest.model_json_schema(),
}


def delivery_receipt(item):
    return {'id': item['id'], 'filename': item['filename'], 'marker': '[[attachment:' + item['id'] + ']]'}


def recent_deliveries(db, owner, conversation, directory):
    """Use only live originals to resolve references to previous deliveries."""
    table = existing_user_table(db, owner)
    if table is None:
        return []
    rows = message_query(db, table, """SELECT a.id AS file_id,a.filename,a.size FROM chat_message_materials l
        JOIN {messages} m ON m.id=l.message_id JOIN attachments a ON a.id=l.attachment_id
        WHERE m.user_id=? AND m.conversation_id=? AND a.user_id=m.user_id
        ORDER BY m.id DESC,l.position LIMIT 20""", (owner, conversation)).fetchall()
    return list({row['file_id']: {'file_id': row['file_id'], 'filename': row['filename']}
                 for row in rows if directory.available(owner, row['file_id'], row['size'])}.values())


class MaterialDelivery:
    def __init__(self, chat, config):
        self.config = config
        self.library = SavedMaterials(chat.service.attachments, config['_material_owner'])
        self.retrieve = chat.rag.retrieve
        self.discovery = None
        self.prepared = []
        self.visible_ids = set()

    def candidates(self):
        turn = self.config.get('_tool_turn')
        proof = self.config.get('_rag_access')
        current = turn.material.original_ids if turn and proof and proof['scope'][0] == self.library.owner else set()
        return self.visible_ids.union(self.config.get('_recent_material_ids', ()), current)

    def known_original(self, identifier):
        return identifier in self.candidates()

    async def browse(self, request):
        fresh = self.discovery is None
        if fresh:
            documents = await run_blocking(self.library.documents)
            self.discovery = MaterialDiscovery(documents, self.retrieve, refresh=self.library.documents)
        page = await self.discovery.page(request, fresh=fresh)
        self.visible_ids.update(item['file_id'] for item in page['items'])
        return page

    async def execute(self, request):
        identifiers = dict.fromkeys(request.file_ids)
        if any(not self.known_original(identifier) for identifier in identifiers):
            raise ValueError('缺少可发送的资料原件回执，请先用 search_materials 查找。')
        staged = {row['id']: row for row in self.prepared}
        if len(staged.keys() | identifiers.keys()) > 5:
            raise ValueError('每轮附件最多五份。')

        def prepare():
            fresh = {}
            for identifier in identifiers:
                if identifier in staged:
                    continue
                candidate = self.discovery.catalog.get(identifier) if self.discovery else None
                fresh[identifier] = self.library.prepare(
                    identifier, expected_path=candidate['relative_path'] if candidate else None)
            return fresh

        staged.update(await run_blocking(prepare))
        self.prepared[:] = staged.values()
        self.visible_ids.update(identifiers)
        return {'files': [delivery_receipt(staged[identifier]) for identifier in identifiers]}
