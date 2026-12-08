"""Model configuration, usage and account cache statements."""
from datetime import UTC, datetime
import json

from avatar.contracts.db import StatementSpec


_ACCOUNT_SETTINGS = StatementSpec('account_model_configuration', """SELECT config,updated_at,is_complete
    FROM account_model_settings WHERE user_id=%s AND kind=%s""")
_UPSERT_ACCOUNT = StatementSpec('upsert_account_model_configuration', """INSERT INTO account_model_settings
    (user_id,kind,config,updated_at,has_encrypted_key,is_complete) VALUES(%s,%s,%s,%s,%s,%s)
    ON CONFLICT(user_id,kind) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at,
    has_encrypted_key=excluded.has_encrypted_key,is_complete=excluded.is_complete,
    version=account_model_settings.version+1""")
_DELETE_ACCOUNT = StatementSpec('delete_account_model_configuration',
    'DELETE FROM account_model_settings WHERE user_id=%s AND kind=%s')
_REFRESH_ACCOUNT = StatementSpec('refresh_account_model_configuration', """UPDATE account_model_settings
    SET config=%s,has_encrypted_key=%s,is_complete=%s,version=version+1
    WHERE user_id=%s AND kind=%s""")
_WITH_DEFAULT = StatementSpec('account_model_configuration_with_default', """SELECT m.config,m.updated_at,
    avatar_platform_model_reference(owner.id,owner.kind) AS fallback
    FROM (VALUES (%s::text,%s::text)) AS owner(id,kind)
    LEFT JOIN account_model_settings m ON m.user_id=owner.id AND m.kind=owner.kind""")
_AUTHORIZED_TARGET = StatementSpec('account_model_configuration_authorized_target',
    'SELECT avatar_peer_metadata_allowed(%s,false) AS allowed')
_DEFAULT_REFERENCE = StatementSpec('platform_model_for_authorized_account',
    'SELECT avatar_platform_model_reference(%s,%s) AS config')
_INHERITING = StatementSpec('accounts_inheriting_platform_model', """SELECT owner.id
    FROM unnest(%s::text[]) AS owner(id)
    WHERE NOT EXISTS(SELECT FROM account_model_settings m
        WHERE m.user_id=owner.id AND m.kind=%s AND m.is_complete)""")
_DEFAULT = StatementSpec('platform_model_default', 'SELECT config,updated_at,version,is_complete FROM platform_model_defaults WHERE kind=%s')
_UPSERT_DEFAULT = StatementSpec('upsert_platform_model_default', """INSERT INTO platform_model_defaults
    (kind,config,updated_at,has_encrypted_key,is_complete) VALUES(%s,%s,%s,%s,%s)
    ON CONFLICT(kind) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at,
    has_encrypted_key=excluded.has_encrypted_key,is_complete=excluded.is_complete,
    version=platform_model_defaults.version+1""")
_DELETE_DEFAULT = StatementSpec('delete_platform_model_default', 'DELETE FROM platform_model_defaults WHERE kind=%s')
_EMBEDDING_CONFIGURED = StatementSpec('embedding_configured', 'SELECT avatar_embedding_configured(%s) AS configured')
_ENCRYPTED_MODEL_EXISTS = StatementSpec('encrypted_model_configuration', """SELECT EXISTS(
    SELECT FROM account_model_settings WHERE has_encrypted_key
    UNION ALL SELECT FROM platform_model_defaults WHERE has_encrypted_key) AS found""")
_CONFIG_PROBES = StatementSpec('model_configurations_to_probe', """SELECT user_id AS owner,config,
    NULL::timestamptz AS updated_at FROM account_model_settings WHERE is_complete
    UNION ALL SELECT kind,config,updated_at FROM platform_model_defaults WHERE is_complete""")
_USAGE = StatementSpec('insert_model_usage', """INSERT INTO model_calls
    (user_id,provider,model,usage,created_at,purpose,caller_id,caller_user_id,conversation_id)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""")
_CACHE_READ = StatementSpec('model_cache_entries', """SELECT digest,value,last_used_at FROM model_artifact_cache
    WHERE user_id=%s AND kind=%s AND signature=%s AND digest=ANY(%s::text[])""")
_CACHE_TOUCH = StatementSpec('touch_stale_model_cache_entries', """UPDATE model_artifact_cache c
    SET last_used_at=sample.stamp
    FROM unnest(%s::text[],%s::text[],%s::text[],%s::timestamptz[]) AS sample(kind,signature,digest,stamp)
    WHERE c.user_id=%s AND (c.kind,c.signature,c.digest)=(sample.kind,sample.signature,sample.digest)
      AND c.last_used_at<sample.stamp-interval '1 hour'""")
CACHE_UPSERT = StatementSpec('upsert_model_cache_entries', """INSERT INTO model_artifact_cache
    (user_id,kind,signature,digest,source_hash,value,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT(user_id,kind,signature,digest) DO UPDATE SET
    source_hash=excluded.source_hash,value=excluded.value,updated_at=excluded.updated_at,
    last_used_at=excluded.last_used_at""")
_CACHE_SIZE = StatementSpec('model_cache_budget', """SELECT count(*) AS items,coalesce(sum(byte_size),0) AS bytes
    FROM model_artifact_cache WHERE user_id=%s""")
_CACHE_TRIM = StatementSpec('trim_old_model_cache_entries', """WITH ranked AS (
    SELECT kind,signature,digest,row_number() OVER recent AS position,sum(byte_size) OVER recent AS used_bytes
    FROM model_artifact_cache WHERE user_id=%s
    WINDOW recent AS (ORDER BY last_used_at DESC,kind,signature,digest ROWS UNBOUNDED PRECEDING))
    DELETE FROM model_artifact_cache c USING ranked r
    WHERE c.user_id=%s AND (c.kind,c.signature,c.digest)=(r.kind,r.signature,r.digest)
      AND (r.position>%s OR r.used_bytes>%s)""")
_CAPABILITY = StatementSpec('model_capability_cache_value', """SELECT value FROM model_artifact_cache
    WHERE user_id=%s AND kind='capabilities' AND signature=%s AND digest=%s""")
_CAPABILITIES_TRIM = StatementSpec('trim_model_capabilities', """DELETE FROM model_artifact_cache c USING (
    SELECT signature,digest FROM model_artifact_cache WHERE user_id=%s AND kind='capabilities'
    ORDER BY updated_at DESC,signature,digest OFFSET 4000) stale
    WHERE c.user_id=%s AND c.kind='capabilities' AND (c.signature,c.digest)=(stale.signature,stale.digest)""")


def _flags(config):
    value = json.loads(config)
    return bool(value.get('encrypted_key')), all(value.get(field) for field in ('model', 'base_url', 'encrypted_key'))


def _revision(row):
    if row and isinstance(row['updated_at'], datetime):
        row['updated_at'] = row['updated_at'].astimezone(UTC).isoformat(timespec='microseconds')
    return row


def account_configuration(db, kind, user_id):
    return _revision(db.query_one(_ACCOUNT_SETTINGS, (user_id, kind)))


def save_account_configuration(db, kind, user_id, config, stamp):
    db.execute(_UPSERT_ACCOUNT, (user_id, kind, config, stamp, *_flags(config)))


def delete_account_configuration(db, kind, user_id):
    db.execute(_DELETE_ACCOUNT, (user_id, kind))


def refresh_account_configuration(db, kind, user_id, config):
    db.execute(_REFRESH_ACCOUNT, (config, *_flags(config), user_id, kind))


def account_with_default(db, kind, user_id):
    return _revision(db.query_one(_WITH_DEFAULT, (user_id, kind)))


def inheriting_accounts(db, kind, dependent_owners):
    return db.query_all(_INHERITING, (sorted(dependent_owners), kind))


def default_reference(db, owner, kind):
    row = db.query_one(_DEFAULT_REFERENCE, (owner, kind))
    return json.loads(row['config']) if row and row['config'] else {}


def default_configuration(db, kind):
    return _revision(db.query_one(_DEFAULT, (kind,)))


def save_default_configuration(db, kind, config, stamp):
    db.execute(_UPSERT_DEFAULT, (kind, config, stamp, *_flags(config)))


def delete_default_configuration(db, kind):
    db.execute(_DELETE_DEFAULT, (kind,))


def embedding_configured(db, user_id):
    return bool(db.query_one(_EMBEDDING_CONFIGURED, (user_id,))['configured'])


def encrypted_model_exists(db):
    return db.query_one(_ENCRYPTED_MODEL_EXISTS)['found']


def configurations_for_probe(db):
    return [_revision(row) for row in db.query_all(_CONFIG_PROBES)]


def target_model_allowed(db, owner):
    return db.query_one(_AUTHORIZED_TARGET, (owner,))['allowed']


def add_usage(db, owner, provider, model, usage, stamp, purpose, caller_id, caller_user_id, conversation_id):
    db.execute(_USAGE, ('__system__' if owner is None else owner, provider, model, usage, stamp, purpose,
                        caller_id, caller_user_id, conversation_id))


def cache_entries(db, user_id, kind, signature, digests):
    return db.query_all(_CACHE_READ, (user_id, kind, signature, digests))


def store_cache_entries(db, rows):
    db.executemany(CACHE_UPSERT, rows)


def cache_over_budget(db, user_id, max_items, max_bytes):
    budget = db.query_one(_CACHE_SIZE, (user_id,))
    return budget['items'] > max_items or budget['bytes'] > max_bytes


def trim_cache(db, user_id, max_items, max_bytes, recent):
    if recent:
        kinds, signatures, digests, stamps = map(list, zip(*recent, strict=True))
        db.execute(_CACHE_TOUCH, (kinds, signatures, digests, stamps, user_id))
    db.execute(_CACHE_TRIM, (user_id, user_id, max_items, max_bytes))


def capability(db, user_id, signature, digest):
    return db.query_one(_CAPABILITY, (user_id, signature, digest))


def trim_capabilities(db, user_id):
    db.execute(_CAPABILITIES_TRIM, (user_id, user_id))


def model_source_revisions(db, user_id):
    statement = StatementSpec('account_model_source_fences', 'SELECT * FROM avatar_model_fences(ARRAY[%s]::text[])')
    return db.query_one(statement, (user_id,))


def delete_parse_cache(db, owner, missing_hashes):
    if missing_hashes:
        statement = StatementSpec('delete_parse_cache_for_deleted_files', """DELETE FROM model_artifact_cache
            WHERE user_id=%s AND kind='parse' AND source_hash=ANY(%s::text[])""")
        db.execute(statement, (owner, missing_hashes))
