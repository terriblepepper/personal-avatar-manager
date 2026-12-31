# 模块说明：公开目录与旧助手子会话存储；内部旧名称用于兼容历史子会话，与真实叮当平台通信分离。
"""Public directory search and legacy child-session storage; model tools choose intent."""
import re
import unicodedata
import uuid
from typing import Literal

from pydantic import ConfigDict, Field

from avatar.contracts.db import AccountScope
from avatar.contracts.directory import (
    AvatarDirectoryQuery,
    DIRECTORY_FILTER_GUIDANCE,
    format_directory_reply,
    match_directory,
)
from avatar.contracts.tool_arguments import ToolArguments
from avatar.conversation import assistant_repository
from avatar.core.db import dump
from avatar.profiles.repository import ProfileRepository


class QueryArguments(ToolArguments):
    """目录与旧助手目标选择共用的公开搜索输入。"""
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    query: str = Field(default='', max_length=200)


class CatalogArguments(QueryArguments):
    """公开目录保留每页十条，支持姓氏、性别、所属教师团队与分页偏移。"""
    surname: str = Field(default='', max_length=10)
    gender: Literal['', '男', '女', '其他', '不愿透露'] = ''
    teacher_team: str = Field(default='', max_length=60)
    person_type: Literal['', 'student', 'teacher'] = ''
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


LIST_AVATARS = {
    'name': 'list_avatars',
    'description': '查询平台公开分身目录。' + DIRECTORY_FILTER_GUIDANCE + ' 留空浏览全部公开分身。',
    'parameters': CatalogArguments.model_json_schema(),
}


# 职责：统一分身名称和用户输入的匹配格式。
# 输入：text 为名称、AIC 或消息字符串。
# 结果与约束：执行 NFKC、大小写折叠及首尾去空白，返回用于规则检索的字符串。
def normalized(text):
    return unicodedata.normalize('NFKC', text).casefold().strip()


# 职责：维护模型工具调用可用的公开目标目录。
# 输入：助手模块名称与 Web 一致；历史 platform=dingdang 标识仅用于兼容已存会话，不代表真实平台接入。
# 结果与约束：只检索已激活账户的公开分身别名，支持指定、追问、返回及多目标澄清。
class AvatarAssistantRouter:
    # 职责：保存目标目录与子会话所用数据库。
    # 输入：database 为应用共享存储，data_dictionaries 可提供启用团队列表。
    # 结果与约束：不在构造时加载目标，避免缓存已变更的审核资料。
    def __init__(self, database, *, data_dictionaries=None):
        self.database = database
        self.data_dictionaries = data_dictionaries

    def _directory_rows(self):
        return ProfileRepository(self.database).directory_catalog(include_demo=True)

    def _enabled_teams(self):
        if self.data_dictionaries is None:
            return ()
        return tuple(self.data_dictionaries.enabled_options('teacher_team'))

    # 职责：生成当前可调度分身及其公开别名集合。
    # 输入：从 agents 与已激活 users 查询，使用 public_profile 过滤身份资料。
    # 结果与约束：返回含 AIC、显示名、规范化别名及内部行的目标列表；无公开名称的目标不参与名称调度。
    def catalog(self, db=None, *, target_aic=None):
        rows = ProfileRepository(self.database).assistant_catalog(target_aic)
        result = []
        for row in rows:
            public = row['profile']
            aliases = {normalized(public[k]) for k in ('name', 'avatar_name', 'preferred_name') if public.get(k)}
            if not aliases:
                continue
            result.append({
                'row': row,
                'aliases': aliases,
                'aic': row['aic'],
                'name': public.get('avatar_name') or public.get('name') or public.get('preferred_name'),
            })
        return result

    # 目录查询只执行已由模型选定的工具，统一复用领域匹配与自然语言模板。
    def catalog_reply(self, query='', offset=0, *, surname='', gender='', teacher_team='', person_type=''):
        query_obj = AvatarDirectoryQuery(
            query=query,
            surname=surname,
            gender=gender,
            teacher_team=teacher_team,
            person_type=person_type,
            offset=offset,
            limit=10,
        )
        match = match_directory(self._directory_rows(), query_obj, enabled_teams=self._enabled_teams())
        return format_directory_reply(
            match.items,
            match.total,
            query_obj,
            offset=match.offset,
            limit=match.limit,
            resolved_team=match.resolved_team,
            fuzzy=match.fuzzy,
        )

    # 职责：在公开目录中匹配姓名、别名或 AIC，供助手问答和协商共用。
    # 输入：message 为用户文本，targets 为可选目录子集。
    # 结果与约束：ASCII 使用单词边界；不加载私密别名，不缓存目录。
    def matches(self, message, targets=None):
        text = normalized(message)
        return [
            target for target in (self.catalog() if targets is None else targets)
            if normalized(target['aic']) in text or any(
                bool(re.search(r'(?<![a-z0-9_])' + re.escape(alias) + r'(?![a-z0-9_])', text))
                if alias.isascii() else alias in text for alias in target['aliases']
            )
        ]

    def clear_target(self, caller_id, parent_id):
        with self.database.write(AccountScope(caller_id)) as session:
            assistant_repository.clear_target(session, caller_id, parent_id)

    # 职责：取得父会话中对应调用者和目标的内部子会话。
    # 输入：memory 为记忆服务，caller_id 为已认证调用者，parent 为父会话，target 为已选分身。
    # 结果与约束：稳定 UUID 隔离目标记忆，保存 parent_id 与选中目标；内部 platform 标识阻止经 Web 会话接口直接越权访问。
    def child(self, memory, caller_id, parent, target):
        cid = str(uuid.uuid5(uuid.NAMESPACE_URL, dump(['dingdang', parent['id'], caller_id, target['aic']])))
        # 内部目标子会话使用不同平台作用域，不能通过公开 Web 会话 API 直接访问。
        with self.database.read(AccountScope(caller_id)) as db:
            # Demo 迁移后目标 AIC 改变但原子会话 ID 保留，按完整归属复用旧会话及其记忆。
            cid, exists = assistant_repository.find_child(db, caller_id, parent['id'], target['aic'], cid)
        child = memory.scope(
            caller_id, 'assistant', target['aic'], cid, caller_id=caller_id,
            platform='dingdang', create=not exists, title=target['name'],
        )
        with self.database.write(AccountScope(caller_id)) as db:
            assistant_repository.bind_target(db, caller_id, parent['id'], cid, target['aic'])
        child['parent_id'] = parent['id']
        return child
