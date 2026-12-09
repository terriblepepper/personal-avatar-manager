# 模块说明：ACS 固定表单契约与生成器，分离用户内容、平台维护字段和正式身份；不触发 Registry 或 CA 请求。
import ipaddress
import uuid
from collections.abc import Iterable
from urllib.parse import urlsplit
from pydantic import BaseModel, ConfigDict, Field
from acps_sdk.acs.models import AgentCapabilitySpec
from wit import __version__ as wit_version
from avatar.core.config import public_url
from avatar.core.db import now
from avatar.contracts.acs import (
    VERSION_PATTERN, AcsDomainRegistration, AcsInput, AcsProviderInput, AcsSkillInput, checked_url, mime_modes,
)
from avatar.contracts.profile_fields import public_profile
from avatar.core.revisions import ModifiedAt

# 职责：定义无副作用的未保存表单预览请求。
# 输入：acs_input 为固定字段内容，last_modified_at 为此前读取的资料修改日期。
# 结果与约束：请求不可指定其他账户或修改系统字段；服务器只读取本人资料并返回候选文档；可预览修改后的姓名，但不能将姓名标为私密。
class AcsPreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    acs_input: AcsInput
    last_modified_at: ModifiedAt
    profile_name: str | None = Field(default=None, max_length=80)
    name_visibility: str | None = Field(default=None, pattern=r"^public$")
    profile_avatar_name: str | None = Field(default=None,max_length=120)
    profile_bio: str | None = Field(default=None,max_length=2000)
    profile_organization: str | None = Field(default=None,max_length=200)
    bio_visibility: str | None = Field(default=None,pattern=r"^(public|private)$")
    organization_visibility: str | None = Field(default=None,pattern=r"^(public|private)$")


def generated_description(profile):
    name = public_profile(profile).get('name') or '该用户'
    return f'作为{name}的分身，能根据{name}的资料和语言习惯回答问题。'


def default_input(profile):
    public = public_profile(profile)
    owner = public.get('name') or '该用户'
    modes = ['text/plain', 'application/json', 'text/markdown']
    return AcsInput(name=public.get('avatar_name') or f'{owner}的分身', template_owner=owner,
                    description=generated_description(profile),
                    provider=AcsProviderInput(organization=public.get('organization') or '', name=public.get('name') or ''),
                    skills=[AcsSkillInput(id='personal-profile.introduction.qa', name='个人介绍问答',
                                         description=f'{owner}能够根据已审核公开资料回答个人背景、经历和研究方向等问题。',
                                         tags=['个人介绍', '问答'], examples=['请介绍一下你自己'],
                                         input_modes=modes, output_modes=modes)])


def resolve_input(stored, profile):
    defaults = default_input(profile)
    if not stored:
        return defaults
    content = AcsInput.model_validate(stored)
    owner = content.template_owner or defaults.template_owner
    prefix = owner + '能够'
    name = content.name or defaults.name
    description = content.description
    if not description or description in (
        f'作为{owner}的分身，能根据{owner}的资料和语言习惯回答问题。',
        f'作为（{owner}）的分身，你需要根据个人资料库以（{owner}）的视角回答提问。',
    ):
        description = defaults.description
    skills = []
    for skill in content.skills:
        suffix = skill.description.removeprefix(prefix).strip()
        value = defaults.template_owner + '能够' + suffix if suffix else ''
        if len(suffix) > 2000:
            from fastapi import HTTPException
            raise HTTPException(422, '技能描述正文最多 2000 个字符')
        skills.append(skill.model_copy(update={'description': value}))
    return content.model_copy(update={'template_owner': defaults.template_owner, 'name': name,
                                      'description': description, 'skills': skills})


def endpoint_alt_names(urls_or_hosts: Iterable[str]) -> dict[str, list[str]]:
    """Canonical certificate identities in endpoint order."""
    result = {'dns': [], 'ip': []}
    for value in urls_or_hosts:
        try:
            kind, name = 'ip', str(ipaddress.ip_address(value))
        except ValueError:
            host = urlsplit(value if '://' in value else f'//{value}').hostname
            if not host:
                raise ValueError('证书 SAN 地址缺少主机名') from None
            try:
                kind, name = 'ip', str(ipaddress.ip_address(host))
            except ValueError:
                kind, name = 'dns', host.lower().rstrip('.')
        if name not in result[kind]:
            result[kind].append(name)
    return result


def same_endpoint_identity(document, previous):
    current, old = document.get('endPoints', []), previous.get('endPoints', [])
    # Ordering affects discovery priority, while the signed endpoint identities stay the same.
    same_routes = current == old or len(current) == len(old) == 2 and current == old[::-1]
    return same_routes and document.get('certificate', {}).get('altNames') == previous.get('certificate', {}).get('altNames')


# 职责：根据表单与平台状态生成示例结构的完整 ACS 候选。
# 输入：content 为 AcsInput，user_id 为内部账户 ID，base_url 为平台设置地址，aic 与时间由平台提供。
# 结果与约束：未正式注册时 active=false、协议端点为空；不复制示例身份、不包含 Key 或私密资料，保留证书申请元数据但不签发证书。
def build_acs(content, user_id, base_url, aic='', modified=None, *, web_app_url=None):
    parsed = urlsplit(base_url)
    hostname = parsed.hostname
    if parsed.scheme not in ('http', 'https') or not hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('系统对外访问 URL 无效，请管理员检查平台设置')
    from datetime import datetime, timezone, timedelta
    modified_at = modified if isinstance(modified, datetime) else datetime.fromisoformat(modified or now())
    timestamp = modified_at.astimezone(timezone(timedelta(hours=8))).isoformat()
    document = {
        'aic': aic, 'active': False, 'lastModifiedTime': timestamp, 'protocolVersion': '02.02',
        'name': content.name, 'description': content.description, 'version': content.version,
        'provider': {'countryCode': content.provider.country_code, 'organization': content.provider.organization,
                     'department': content.provider.department, 'name': content.provider.name, 'url': content.provider.url,
                     'license': content.provider.license, 'email': content.provider.email,
                     'domainRegistrations': [{'domain': row.domain, 'registrationNumber': row.registration_number,
                                              'registrationType': row.registration_type} for row in content.provider.domain_registrations]},
        'securitySchemes': {'mtls': {'type': 'mutualTLS', 'description': 'mTLS 双向身份认证。'}},
        'endPoints': [], 'capabilities': {'streaming': False, 'notification': False, 'messageQueue': []},
        'defaultInputModes': content.default_input_modes, 'defaultOutputModes': content.default_output_modes,
        'skills': [{'id': skill.id, 'name': skill.name, 'description': skill.description, 'version': skill.version,
                    'tags': skill.tags, 'examples': skill.examples, 'inputModes': skill.input_modes, 'outputModes': skill.output_modes}
                   for skill in content.skills],
        'entityUserId': user_id,
        'entityMeta': {'location': content.location, 'environment': '1.0.0', 'userRelation': 'personal-avatar',
                       'aipRole': 'partner', 'framework': 'wit-framework', 'frameworkVersion': wit_version,
                       'serviceMode': 'personal-avatar-qa'},
        'certificate': {'altNames': endpoint_alt_names([hostname]), 'requestedValidity': 49},
    }
    if web_app_url is None:
        web_app_url = base_url.rstrip('/') + '/'
    if web_app_url:
        document['webAppUrl'] = web_app_url
    document['iconUrl'] = content.icon_url
    document['documentationUrl'] = content.documentation_url
    # 使用已安装 SDK 校验标准字段；保留示例中的 certificate 和 domainRegistrations 扩展，不因 SDK 忽略扩展而删除。
    AgentCapabilitySpec.model_validate(document)
    return document


# 职责：读取管理员保存的服务地址，提供统一候选生成配置。
# 输入：db 为已有连接，默认值使用本系统实际对外地址。
# 结果与约束：不根据浏览器 Host 拼接部署地址，不访问 Registry、CA 或目标 URL。
def public_base_url(db, *, fallback=None):
    from avatar.protocols.repository import configured_public_origin

    return configured_public_origin(db) or (public_url() if fallback is None else fallback)
