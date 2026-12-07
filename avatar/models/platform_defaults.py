"""Platform-owned model configuration and changes to inherited settings."""
import json

from fastapi import HTTPException

from avatar.contracts.db import ServiceScope
from avatar.core.db import dump, event
from avatar.core.revisions import next_modified_at
from avatar.models.model_config import complete, public_config

from avatar.models import repository


def saved(db, kind):
    row = repository.default_configuration(db, kind)
    return (json.loads(row['config']), row['updated_at']) if row else ({}, None)


def get_admin_view(database, kind):
    with database.read(ServiceScope('Inspect administrator model defaults')) as db:
        config, stamp = saved(db, kind)
    return admin_view(config, stamp, kind)


def resolve_input(database, vault, kind, body):
    from avatar.models.capabilities import apply_capabilities
    from avatar.models.embedding import resolve_config

    with database.read(ServiceScope('Validate inherited platform model defaults'), repeatable_read=True) as db:
        previous, stamp = saved(db, kind)
        if kind == 'llm':
            config = vault.resolve(body, previous)
        else:
            chat = current(db, 'llm') if body.use_chat_key else {}
            config = resolve_config(vault, body, previous, chat)
    return apply_capabilities(config, {}, embedding=kind == 'embedding'), stamp


def current(db, kind, *, owner=None):
    if owner is not None:
        return repository.default_reference(db, owner, kind)
    config, _ = saved(db, kind)
    return config if complete(config) else {}


def account_configs(db, kind, user_id):
    row = repository.account_with_default(db, kind, user_id)
    config = json.loads(row['config']) if row['config'] else {}
    default = json.loads(row['fallback']) if row['fallback'] else {}
    return config, row['updated_at'], default if complete(default) else {}


def public_view(config, kind, *, include_endpoint=False):
    if kind == 'llm':
        result = public_config(config)
    else:
        fields = ('provider', 'api_format', 'base_url', 'model', 'dimensions', 'context_tokens',
                  'context_enabled', 'multimodal_enabled', 'capability_status', 'capability_source')
        result = {key: config[key] for key in fields if key in config}
        result['key_configured'] = bool(config.get('encrypted_key'))
    if not include_endpoint:
        result.pop('base_url', None)
    return result


def user_view(kind, config, stamp, default):
    use_custom = complete(config)
    source = 'custom' if use_custom else 'platform_default' if default else 'unconfigured'
    field = 'model_config' if kind == 'llm' else 'config'
    return {field: public_view(config if use_custom else default, kind, include_endpoint=use_custom),
            'source': source, 'updated_at': stamp,
            'platform_default': public_view(default, kind) if default else None}


def admin_view(config, stamp, kind):
    field = 'model_config' if kind == 'llm' else 'config'
    return {field: public_view(config, kind, include_endpoint=True), 'updated_at': stamp,
            'source': 'platform_default' if complete(config) else 'unconfigured'}


def write(db, kind, previous, config, stamp, on_change, *, dependent_owners):
    if config:
        repository.save_default_configuration(db, kind, dump(config), stamp)
    else:
        repository.delete_default_configuration(db, kind)
    if previous == config:
        return

    # The schema-wide write transaction serializes inheritance changes with account writes.
    # Users without indexed files or an active Soul have no derived data to refresh.
    embedding = kind == 'embedding'
    owners = repository.inheriting_accounts(db, kind, dependent_owners(db))
    key_changed = embedding and previous.get('encrypted_key') != config.get('encrypted_key')
    for owner in owners:
        on_change(db, owner['id'], previous, config, embedding=embedding, embedding_key_changed=key_changed)


def save(database, actor, kind, config, baseline, on_change, *, dependent_owners, role_for,
         expected=None, chat_key=None, admin_roles):
    with database.write(ServiceScope('Update verified platform model defaults'), advisory_lock_key=f'model-default:{kind}') as db:
        if role_for(db, actor['id']) not in admin_roles:
            raise HTTPException(403, '需要管理员权限')
        previous, stamp = saved(db, kind)
        if (config and stamp != baseline) or (expected is not None and stamp != expected):
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试')
        if chat_key is not None and current(db, 'llm').get('encrypted_key') != chat_key:
            raise HTTPException(409, '平台聊天 Key 已变化，请刷新后重试')
        if not config and not stamp:
            return admin_view({}, None, kind)
        updated = next_modified_at(stamp or '') if config else None
        write(db, kind, previous, config, updated, on_change, dependent_owners=dependent_owners)
        event(db, None, actor['username'], '保存平台默认模型' if config else '停用平台默认模型',
              kind, actor_id=actor['id'])
    return admin_view(config, updated, kind)
