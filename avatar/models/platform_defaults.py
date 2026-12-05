"""Platform-owned model configuration and changes to inherited settings."""
import json

from fastapi import HTTPException

from avatar.core.database_access import service_database_access
from avatar.core.db import dump, event
from avatar.core.revisions import next_modified_at
from avatar.models.model_config import complete, public_config

ACCOUNT_CONFIGS = {'llm': ('model_settings', 'model_config'), 'embedding': ('embedding_settings', 'config')}


def saved(db, kind):
    row = db.execute('SELECT config,updated_at FROM platform_model_defaults WHERE kind=?', (kind,)).fetchone()
    return (json.loads(row['config']), row['updated_at']) if row else ({}, None)


def current(db, kind):
    config, _ = saved(db, kind)
    return config if complete(config) else {}


def account_configs(db, kind, user_id):
    table, column = ACCOUNT_CONFIGS[kind]
    row = db.execute(f"""SELECT m.{column},m.updated_at,p.config FROM (VALUES (?::text)) AS owner(id)
        LEFT JOIN {table} m ON m.user_id=owner.id
        LEFT JOIN platform_model_defaults p ON p.kind=?""", (user_id, kind)).fetchone()
    config = json.loads(row[0]) if row[0] else {}
    default = json.loads(row[2]) if row[2] else {}
    return config, row[1], default if complete(default) else {}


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


def write(db, kind, previous, config, stamp, on_change):
    if config:
        db.execute("""INSERT INTO platform_model_defaults(kind,config,updated_at) VALUES(?,?,?)
            ON CONFLICT(kind) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at""",
                   (kind, dump(config), stamp))
    else:
        db.execute('DELETE FROM platform_model_defaults WHERE kind=?', (kind,))
    if previous == config:
        return

    # The schema-wide write transaction serializes inheritance changes with account writes.
    # Users without indexed files or an active Soul have no derived data to refresh.
    embedding = kind == 'embedding'
    table, column = ACCOUNT_CONFIGS[kind]
    owners = db.execute(f"""SELECT u.id FROM users u LEFT JOIN {table} m ON m.user_id=u.id
        WHERE NOT avatar_model_config_complete(m.{column}) AND
          (EXISTS (SELECT 1 FROM file_rag_documents d WHERE d.user_id=u.id)
           OR EXISTS (SELECT 1 FROM active_souls s WHERE s.user_id=u.id))""").fetchall()
    key_changed = embedding and previous.get('encrypted_key') != config.get('encrypted_key')
    for owner in owners:
        on_change(db, owner[0], previous, config, embedding=embedding, embedding_key_changed=key_changed)


@service_database_access()
def save(database, actor, kind, config, baseline, on_change, *, expected=None, chat_key=None, admin_roles):
    with database.connect(write=True) as db:
        actor_role = db.execute('SELECT role FROM users WHERE id=?', (actor['id'],)).fetchone()
        if not actor_role or actor_role[0] not in admin_roles:
            raise HTTPException(403, '需要管理员权限')
        previous, stamp = saved(db, kind)
        if (config and stamp != baseline) or (expected is not None and stamp != expected):
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试')
        if chat_key is not None and current(db, 'llm').get('encrypted_key') != chat_key:
            raise HTTPException(409, '平台聊天 Key 已变化，请刷新后重试')
        if not config and not stamp:
            return admin_view({}, None, kind)
        updated = next_modified_at(stamp or '') if config else None
        write(db, kind, previous, config, updated, on_change)
        event(db, None, actor['username'], '保存平台默认模型' if config else '停用平台默认模型',
              kind, actor_id=actor['id'])
    return admin_view(config, updated, kind)
