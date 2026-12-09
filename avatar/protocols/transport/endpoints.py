"""个人分身域名及稳定固定端口的 ACS 声明。"""
import ipaddress
import json
from typing import Literal
from urllib.parse import urlsplit
from avatar.accounts.identity_repository import entity_bindings, owns_subject
from avatar.core.platform_settings import DNS_LABEL
from avatar.profiles.hostname_repository import web_app_url_template
from avatar.protocols.identity.web_app import web_app_host
from avatar.profiles.endpoint_repository import available_port, entity_port_counts, entity_ports, reserve_entity_port
from avatar.protocols.errors import RegistrationFailure

# 职责：取得指定内部账户已绑定的 Keycloak 身份，不使用本地用户名冒充 OIDC 用户。
# 仅信任配置 issuer 下的唯一绑定；根管理员无外部身份，不能注册为小镇个人分身。
def entity_oidc_identity(settings, user_id, *, db):
    rows = entity_bindings(db, (user_id,), settings.oidc_issuer.rstrip('/'))
    row = rows[0] if len(rows) == 1 else None
    if not row or not row['subject'] or not row['username']:
        raise RegistrationFailure('个人分身需要先绑定 Keycloak 账户并登录同步用户名')
    return {'keycloakUserId': row['username'], 'keycloakSubject': row['subject'], 'keycloakIssuer': row['issuer']}


# 验证服务器 IP 和端口段；不要求 DNS/hosts，不把客户端输入当作监听地址。
def entity_ingress_config(settings):
    start,end=settings.entity_aip_port,settings.entity_aip_port_end
    try:
        public=urlsplit(settings.system_aip_public_url)
        host=str(ipaddress.ip_address(public.hostname))
        web=urlsplit(settings.oidc_public_url)
        web_port=web.port or (443 if web.scheme=='https' else 80)
    except ValueError:
        raise RegistrationFailure('固定端口模式需要有效的服务器 IP 与 Web 地址') from None
    if not 1024<=start<=end<=65535 or any(start<=p<=end for p in (settings.system_aip_port,web_port)):
        raise RegistrationFailure('个人端口段无效或与 Web/管理入口冲突')
    return start,end,host


def entity_port_pool(settings, *, db):
    template = web_app_url_template(db)
    metadata = {'aip_mode': settings.aip_mode, 'domain': json.loads(template) if template else '',
                'domain_port': settings.aip_domain_bind_port, 'domain_public_port': settings.aip_domain_public_port}
    try:
        start, end, host = entity_ingress_config(settings)
    except RegistrationFailure as exc:
        return {**metadata, 'error': str(exc)}
    return {**metadata, 'mode': 'ports', 'host': host, 'start': start, 'end': end, **entity_port_counts(db)}


def entity_url(host, port):
    authority = '['+host+']' if ':' in host else host
    return f'https://{authority}:{port}/aip/rpc'


def classify_endpoint_mode(endpoint_url: str) -> Literal['ip_port', 'domain']:
    host = urlsplit(endpoint_url).hostname
    if host is None:
        raise ValueError('AIP 端点缺少主机名')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return 'domain'
    return 'ip_port'


def domain_endpoint_url(host: str, public_port: int = 443) -> str:
    host = host.lower()
    labels = host.split('.')
    if (not 1 <= public_port <= 65535 or len(host) > 253 or len(labels) < 2
            or not labels[-1][:1].isalpha() or not all(map(DNS_LABEL.fullmatch, labels))):
        raise ValueError('AIP 域名或端口无效')
    authority = host if public_port == 443 else f'{host}:{public_port}'
    return f'https://{authority}/aip/rpc'


def preview_entity_urls(settings, db, user_ids, pool, *, errors=None):
    """批量投影一页的固定或候选端点，不为预览分配端口。"""
    if not user_ids or not settings.entity_aip_enabled or 'error' in pool:
        return {}
    ports = entity_ports(db, user_ids)
    rows = entity_bindings(db, user_ids, settings.oidc_issuer.rstrip('/'))
    rows = [{**row, 'port': ports.get(row['id'])} for row in rows]
    start, end = pool['start'], pool['end']
    candidate = None
    if any(r['port'] is None and r['subject'] and r['username'] for r in rows):
        candidate = available_port(db, start, end)
    urls = {}
    for row in rows:
        port = row['port']
        if port is None and row['subject'] and row['username']:
            port = candidate
        if port is not None and start <= port <= end:
            urls[row['id']] = entity_url(pool['host'], port)
        elif errors is not None:
            if row['port'] is not None:
                errors[row['id']] = '已有固定端口不在当前范围，需显式迁移'
            elif not row['subject'] or not row['username']:
                errors[row['id']] = '个人分身需要先绑定 Keycloak 账户并登录同步用户名'
            else:
                errors[row['id']] = '个人分身固定端口段已用尽'
    return urls


# 同一账户永久保留端口；事务和 UNIQUE 约束防止并发撞号，不回收其他账户的占位。
def entity_endpoint(settings,user_id,*,db,allocate=True,existing_only=False):
    """existing_only 只返回已预留的固定端口；普通预览仍可计算候选端口。"""
    if not settings.entity_aip_enabled:return None
    start,end,host=entity_ingress_config(settings)
    port = entity_ports(db, (user_id,)).get(user_id)
    if port is not None:
        if not start<=port<=end:raise RegistrationFailure('已有固定端口不在当前范围，需显式迁移')
    elif existing_only:
        return None
    else:
        entity_oidc_identity(settings,user_id,db=db)
        port=available_port(db,start,end)
        if port is None:raise RegistrationFailure('个人分身固定端口段已用尽')
        if allocate:reserve_entity_port(db, user_id, port)
    return {'url':entity_url(host,port),'transport':'JSONRPC','security':[{'mtls':[]}]}


def ordered_entity_endpoints(mode, fixed, domain=None):
    if domain is None:
        return [fixed]
    # Consumers that use only the first ACS endpoint need an enabled listener.
    return [fixed, domain] if mode == 'ip_port' else [domain, fixed]


def entity_endpoints(settings, user_id, *, db, allocate=True, existing_only=False, web_app_url='', require_dual=False):
    if not settings.entity_aip_enabled:
        if require_dual:
            raise RegistrationFailure('个人实体通信端点尚未启用')
        return []
    try:
        host = web_app_host(web_app_url)
        domain = domain_endpoint_url(host, settings.aip_domain_public_port)
        if require_dual:
            template = web_app_url_template(db)
            if not template or host.partition('.')[2] != json.loads(template):
                raise ValueError('分身域名必须是配置根域名的直接子域名')
    except ValueError:
        if require_dual:
            raise RegistrationFailure('注册双端点身份前请先配置根域名并生成有效的分身域名') from None
        domain = ''
    fixed = entity_endpoint(settings, user_id, db=db, allocate=allocate, existing_only=existing_only)
    if fixed is None:
        if require_dual:
            raise RegistrationFailure('注册双端点身份前请先配置个人分身固定端口')
        return []
    domain_endpoint = {**fixed, 'url': domain} if domain else None
    return ordered_entity_endpoints(settings.aip_mode, fixed, domain_endpoint)


def registered_oidc_matches(settings, user_id, metadata, *, db):
    """已签发 ACS 保留原绑定；显式链接新 issuer 不改证书或已审核 ACS。"""
    return owns_subject(db, user_id, metadata.get('keycloakIssuer'), metadata.get('keycloakSubject'))
