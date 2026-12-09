"""按管理员页面读取统计、平台 URL 和分身操作列表。"""
import json
import uuid
from urllib.parse import urlsplit

from fastapi import HTTPException

from avatar.accounts.auth import hash_password
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import ServiceScope
from avatar.core.db import dump
from avatar.core.platform_settings import PlatformSettings
from avatar.profiles.provision_repository import audit_profile_event
from avatar.profiles.repository import ProfileRepository
from avatar.models.admin_repository import administrative_capabilities, administrative_llm_configs
from avatar.models.artifact_cache import fingerprint
from avatar.models.capabilities import apply_capabilities, target
from avatar.models.model_config import public_config
from avatar.models.platform_defaults import current as platform_model, public_view


def settings_view(state):
    keys = tuple(PlatformSettings.model_fields)
    rows = state.service.system_settings.settings(keys)
    values = {row['key']: json.loads(row['value']) for row in rows}
    return {'settings': values, 'environment': state.environment, 'mode': getattr(state.service.provider, 'mode', 'demo'),
            'aip_mode': state.settings.aip_mode, 'aip_domain_port': state.settings.aip_domain_bind_port,
            'aip_domain_public_port': state.settings.aip_domain_public_port}


def agent_detail(state, user_id):
    row = ProfileRepository(state.database).administrative_avatar(user_id)
    if row is None:
        raise HTTPException(404, '分身不存在')
    agent = state.service._agent(row, admin=True)
    agent['protocol'] = state.personal_aip.status(row['user_id'])
    agent['staged_identity'] = state.service.identity_registration.staged_entity_metadata(state.settings.data_dir, row['user_id'])
    return agent


def agent_details(state, db, rows):
    """批量读取旧管理记录页展示的完整分身详情，保持单项详情的权限和字段。"""
    owners = [row['user_id'] for row in rows]
    if not owners:
        return []
    configs = {row['user_id']: json.loads(row['model_config']) for row in administrative_llm_configs(db, owners)}
    fallback = public_view(platform_model(db, 'llm'), 'llm') if len(configs) < len(owners) else {}
    keys = [(owner,target(config),fingerprint(config['model'])) for owner,config in configs.items()]
    evidence = {row['user_id']: json.loads(row['value']) for row in administrative_capabilities(db, keys)}
    attachments = state.service.attachments
    files = {}
    for row in attachments.admin_inventory(db, owners):
        item = attachments._summary(row, admin=True)
        files.setdefault(item.pop('user_id'), []).append(item)
    pool = state.service.identity_registration.entity_port_pool(state.settings, db=db) if state.settings.entity_aip_enabled else {}
    errors = {}
    urls = state.service.identity_registration.preview_entity_urls(state.settings, db, owners, pool, errors=errors)
    items = []
    for row in rows:
        uid = row['user_id']
        config = configs.get(uid)
        agent = state.service.decode_agent(row)
        agent.update(model_config=public_config(apply_capabilities(config,evidence.get(uid,{}))) if config else fallback,
                     attachments=files.get(uid,[]), protocol=state.personal_aip.status(uid,
                         endpoint_result=(urls.get(uid), errors.get(uid) or pool.get('error'))),
                     staged_identity=state.service.identity_registration.staged_entity_metadata(state.settings.data_dir,uid))
        items.append(agent)
    return items


def operations(state, search, offset):
    with state.database.read(ServiceScope('Read administrator avatar operations'), repeatable_read=True) as db:
        rows, total, offset = ProfileRepository.administrative_operations(db, search, offset)
        pool = state.service.identity_registration.entity_port_pool(state.settings, db=db)
        endpoints = state.service.identity_registration.preview_entity_urls(state.settings, db, [row['user_id'] for row in rows], pool)
    runtime = state.personal_aip
    pool['online'] = runtime.online_count()
    items = []
    for row in rows:
        uid = row['user_id']
        job = ({'id': row['job_id'], 'action': row['action'], 'status': row['status'], 'error': row['error']}
               if row['job_id'] else None)
        items.append({'user_id': uid, 'username': row['username'], 'aic': row['aic'],
                      'identity_status': row['identity_status'], 'last_modified_at': row['last_modified_at'],
                      'profile': {'avatar_name': row['avatar_name']},
                      'certificate': {'id': row['certificate_id'], 'expires_at': row['expires_at'], 'mode': row['certificate_mode']},
                      'acs_document': {'version': row['acs_version'], 'entityMeta': {'environment': row['environment']}},
                      'protocol': runtime.operation_protocol(uid, endpoints.get(uid)),
                      'staged_identity': state.service.identity_registration.staged_entity_metadata(state.settings.data_dir, uid), 'identity_job': job})
    return {'items': items, 'offset': offset, 'total': total, 'limit': 10, 'entity_port_pool': pool,
            'entity_registration_enabled': state.settings.entity_aip_enabled, 'personal_registration_mode': state.settings.provider,
            'mode': getattr(state.service.provider, 'mode', 'demo')}


def create_operator_admin(database, credentials):
    user_id = str(uuid.uuid4())
    password_hash = hash_password(credentials.password)
    with database.write(ServiceScope('Create administrator from local operator CLI')) as db:
        AccountRepository.insert_operator(db, user_id, credentials.username, password_hash)
        ProfileRepository.initial_draft(db, user_id, dump({'person_type': 'student', 'student_id': ''}))
        audit_profile_event(db, user_id, 'local-operator', '创建管理员账户', credentials.username)
    return user_id


def bind_operator_account(database, username, issuer, subject):
    """由可信运维提供已核验的 Keycloak User ID，仅建立关联，不更改密码、资料或手机号。"""
    parsed = urlsplit(issuer)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not subject or len(subject) > 255):
        raise ValueError('issuer 或 Keycloak User ID 无效')
    with database.write(ServiceScope('Bind verified OIDC identity from local operator CLI')) as db:
        user = AccountRepository.username_for_update(db, username)
        if not user:
            raise ValueError('本地账号不存在')
        if user['is_root']:
            raise ValueError('根管理员保留本地登录，禁止关联 Keycloak')
        user_id = user['id']
        existing = AccountRepository.primary_oidc(db, user_id)
        if existing:
            if (existing['issuer'], existing['subject']) == (issuer, subject):
                return
            raise ValueError('本地账号已有其他统一身份，拒绝覆盖')
        AccountRepository.associate_oidc(db, issuer, subject, user_id)
        AccountRepository.revoke_sessions(db, user_id)
        audit_profile_event(db, user_id, 'local-operator', '核验后关联统一身份')
