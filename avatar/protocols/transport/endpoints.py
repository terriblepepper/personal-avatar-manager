"""个人分身独占端口的预留、预览与 ACS 声明。"""
from urllib.parse import urlsplit
from avatar.accounts.identity_repository import entity_bindings, owns_subject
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


def entity_ingress_config(settings):
    return settings.entity_aip_port, settings.entity_aip_port_end, urlsplit(settings.system_aip_public_url).hostname


def entity_port_pool(settings, *, db):
    start, end, host = entity_ingress_config(settings)
    return {'host': host, 'start': start, 'end': end, **entity_port_counts(db)}


def entity_url(host, port):
    authority = '['+host+']' if ':' in host else host
    return f'https://{authority}:{port}/aip/rpc'


def preview_entity_urls(settings, db, user_ids, pool, *, errors=None):
    """批量投影一页的固定或候选端点，不为预览分配端口。"""
    if not user_ids or not settings.entity_aip_enabled:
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
def entity_endpoint(settings, user_id, *, db, allocate=True, required=False):
    if not settings.entity_aip_enabled:
        if required:
            raise RegistrationFailure('个人实体通信端点尚未启用')
        return None
    start, end = settings.entity_aip_port, settings.entity_aip_port_end
    port = entity_ports(db, (user_id,)).get(user_id)
    if port is None:
        entity_oidc_identity(settings, user_id, db=db)
        port = available_port(db, start, end)
        if port is None:
            raise RegistrationFailure('个人分身固定端口段已用尽')
        if allocate:
            reserve_entity_port(db, user_id, port)
    return personal_endpoint(settings, port)


def personal_endpoint(settings, port):
    start, end, host = entity_ingress_config(settings)
    if port is None or not start <= port <= end:
        raise RegistrationFailure('已有固定端口不在当前范围，需显式迁移')
    return {'url': entity_url(host, port), 'transport': 'JSONRPC', 'security': [{'mtls': []}]}


def registered_oidc_matches(settings, user_id, metadata, *, db):
    """已签发 ACS 保留原绑定；显式链接新 issuer 不改证书或已审核 ACS。"""
    return owns_subject(db, user_id, metadata.get('keycloakIssuer'), metadata.get('keycloakSubject'))
