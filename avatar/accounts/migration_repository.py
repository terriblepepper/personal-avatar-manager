"""Native account identity migration queries and foreign-reference checks."""
from psycopg.sql import Identifier

from avatar.contracts.db import StatementSpec


_ROOT = StatementSpec('account.migration_root', 'SELECT role,is_root FROM users WHERE id=%s')
_ACCOUNT = StatementSpec('account.migration_account', """SELECT id,username,role,is_root,person_type,phone,account_status
    FROM users WHERE id=%s""")
_ACCOUNT_FKS = StatementSpec('account.migration_foreign_keys', """SELECT DISTINCT
        n.nspname AS schema,r.relname AS relation,a.attname AS owner_column
    FROM pg_constraint f JOIN pg_class r ON r.oid=f.conrelid
    JOIN pg_namespace n ON n.oid=r.relnamespace
    CROSS JOIN LATERAL unnest(f.conkey,f.confkey) AS pair(foreign_column,primary_column)
    JOIN pg_attribute a ON a.attrelid=f.conrelid AND a.attnum=pair.foreign_column
    JOIN pg_attribute p ON p.attrelid=f.confrelid AND p.attnum=pair.primary_column
    WHERE f.contype='f' AND f.conparentid=0 AND f.confrelid='users'::regclass AND p.attname='id'
    ORDER BY 1,2,3""")
_OWNED_DISPOSABLE = frozenset({
    ('account_oidc_identities','user_id'), ('account_sessions','user_id'), ('account_login_devices','user_id'),
    ('profiles','user_id'), ('chat_conversations','user_id'), ('chat_conversations','caller_user_id'),
    ('attachment_collections','user_id'), ('account_identity_migration_previews','user_id'),
    ('account_auth_rate_limits','user_id'),
    ('audit_events','owner_user_id'), ('audit_events','actor_id'),
})
# Only the explicitly transferrable bootstrap records are exempt from the discovered catalog checks.
_ACTIVITY = StatementSpec('account.migration_activity', """WITH owner AS (SELECT %s::text AS id)
    SELECT p.submissions,p.account_reviews,f.files,c.conversations,m.model_settings,m.model_calls,
      (SELECT count(*) FROM account_platform_bindings WHERE user_id=owner.id) AS platform_bindings,
      s.skills,f.chat_files,c.messages,f.files_modified_at,m.model_modified_at,s.skills_modified_at,
      c.dialogues,c.dialogues_modified_at
    FROM owner
    CROSS JOIN LATERAL avatar_profile_migration_state(owner.id) p
    CROSS JOIN LATERAL avatar_files_migration_state(owner.id) f
    CROSS JOIN LATERAL avatar_conversation_migration_state(owner.id) c
    CROSS JOIN LATERAL avatar_models_migration_state(owner.id) m
    CROSS JOIN LATERAL avatar_skills_migration_state(owner.id) s""", prepare=False)
_PROFILE = StatementSpec('account.migration_profile', 'SELECT profile FROM avatar_profile_migration_state(%s)')
_AVATAR = StatementSpec('account.migration_avatar', 'SELECT avatar FROM avatar_profile_migration_state(%s)')
_PRIMARY = StatementSpec('account.migration_identity', """SELECT issuer,subject,username,phone,verified_at::text
    FROM account_oidc_identities WHERE user_id=%s""")
_LINK = StatementSpec('account.migration_link', """SELECT issuer,subject,username,NULL AS phone,verified_at::text
    FROM account_oidc_links WHERE user_id=%s AND issuer=%s""")
_LINKS = StatementSpec('account.migration_links', 'SELECT 1 FROM account_oidc_links WHERE user_id=%s LIMIT 1')
_JOBS = StatementSpec('account.migration_job_exists', 'SELECT has_jobs FROM avatar_conversation_migration_state(%s)')
_FOLDERS = StatementSpec('account.migration_folder_exists', 'SELECT has_folders FROM avatar_files_migration_state(%s)')
_SAVED_CHAT = StatementSpec('account.migration_conversations', """SELECT *,lease_until<>to_timestamp(0) AS has_lease
    FROM avatar_migration_conversations(%s)""")
_CHAT_CHILD = StatementSpec('account.migration_child_chat', 'SELECT avatar_migration_child_chat(%s::text[]) AS present')
_CHAT_CALLER = StatementSpec('account.migration_caller', 'SELECT avatar_migration_external_caller(%s) AS present')
_OTHER_EVENT = StatementSpec('account.migration_other_event',
                            'SELECT has_other_events FROM avatar_profile_migration_state(%s)')
_OPEN_LEASE = StatementSpec('account.migration_open_lease',
                           'SELECT has_open_lease FROM avatar_conversation_migration_state(%s)')
_IDENTITIES = StatementSpec('account.migration_identities', """SELECT
    user_id,issuer,subject,username,verified_at::text,false AS linked
    FROM account_oidc_identities WHERE user_id=ANY(%s::text[])
    UNION ALL SELECT user_id,issuer,subject,username,verified_at::text,true
    FROM account_oidc_links WHERE user_id=ANY(%s::text[]) AND issuer=%s""")
_OCCUPANTS = StatementSpec('account.migration_occupants', """SELECT user_id FROM account_oidc_identities
    WHERE issuer=%s AND subject=%s
    UNION SELECT user_id FROM account_oidc_links WHERE issuer=%s AND subject=%s""")
_MATCHED = StatementSpec('account.migration_confirmed_username', """SELECT subject FROM account_oidc_identities
    WHERE issuer=%s AND username=%s AND verified_at IS NOT NULL
    UNION SELECT subject FROM account_oidc_links WHERE issuer=%s AND username=%s AND verified_at IS NOT NULL""")
_EXACT = StatementSpec('account.migration_confirmed_subject', """SELECT verified_at FROM account_oidc_identities
    WHERE issuer=%s AND subject=%s""")
_SAVE_PREVIEW = StatementSpec('account.migration_save_preview', """INSERT INTO account_identity_migration_previews
    (token_hash,actor_id,user_id,subject,allow_empty_transfer,issuer,fingerprint,expires_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s))""")
_PREVIEW = StatementSpec('account.migration_lock_preview', """SELECT *,extract(epoch FROM expires_at) AS expires
    FROM account_identity_migration_previews WHERE token_hash=%s FOR UPDATE""")
_LOCK_ACCOUNTS = StatementSpec('account.migration_lock_accounts', """SELECT id FROM users
    WHERE id=ANY(%s::text[]) ORDER BY id FOR UPDATE""")
_DELETE_PREVIEW = StatementSpec('account.migration_consume_preview', """DELETE FROM account_identity_migration_previews
    WHERE token_hash=%s""")
_DELETE_IDENTITY = StatementSpec('account.migration_delete_primary', 'DELETE FROM account_oidc_identities WHERE user_id=%s')
_CREATE_LINK = StatementSpec('account.migration_create_link', """INSERT INTO account_oidc_links
    (issuer,subject,user_id,username,evidence) VALUES (%s,%s,%s,%s,%s)""")
_TRANSFER_PRIMARY = StatementSpec('account.migration_transfer_primary', """UPDATE account_oidc_identities
    SET user_id=%s,phone=NULL,verified_at=NULL WHERE user_id=%s""")
_TRANSFER_DEVICES = StatementSpec('account.migration_transfer_devices', """INSERT INTO account_login_devices
    (user_id,device_hash,os,browser,webview,ip,first_seen,last_seen)
    SELECT %s,device_hash,os,browser,webview,ip,first_seen,last_seen FROM account_login_devices WHERE user_id=%s
    ON CONFLICT(user_id,device_hash) DO NOTHING""")
_TRANSFER_EVENTS = StatementSpec('account.migration_transfer_events', 'SELECT avatar_transfer_placeholder_audit(%s,%s)')
_DELETE_PLACEHOLDER = StatementSpec('account.migration_delete_placeholder', 'DELETE FROM users WHERE id=%s')


class IdentityMigrationRepository:
    @staticmethod
    def root(db, user_id):
        return db.query_one(_ROOT, (user_id,))

    @staticmethod
    def account(db, user_id):
        return db.query_one(_ACCOUNT, (user_id,))

    @staticmethod
    def activity(db, user_id):
        return db.query_one(_ACTIVITY, (user_id,))

    @staticmethod
    def profile(db, user_id):
        return db.query_one(_PROFILE, (user_id,))['profile']

    @staticmethod
    def avatar(db, user_id):
        return db.query_one(_AVATAR, (user_id,))['avatar']

    @staticmethod
    def primary_identity(db, user_id):
        return db.query_one(_PRIMARY, (user_id,))

    @staticmethod
    def linked_identity(db, user_id, issuer):
        return db.query_one(_LINK, (user_id, issuer))

    @staticmethod
    def has_links(db, user_id):
        return db.query_one(_LINKS, (user_id,)) is not None

    @staticmethod
    def has_jobs(db, user_id):
        return db.query_one(_JOBS, (user_id,))['has_jobs']

    @staticmethod
    def has_folders(db, user_id):
        return db.query_one(_FOLDERS, (user_id,))['has_folders']

    @staticmethod
    def conversations(db, user_id):
        return db.query_all(_SAVED_CHAT, (user_id,))

    @staticmethod
    def has_child_chat(db, conversation_ids):
        return db.query_one(_CHAT_CHILD, (conversation_ids,))['present']

    @staticmethod
    def called_by_placeholder(db, user_id):
        return db.query_one(_CHAT_CALLER, (user_id,))['present']

    @staticmethod
    def has_other_events(db, user_id):
        return db.query_one(_OTHER_EVENT, (user_id,))['has_other_events']

    @staticmethod
    def has_open_lease(db, user_id):
        return db.query_one(_OPEN_LEASE, (user_id,))['has_open_lease']

    @staticmethod
    def identities(db, user_ids, issuer):
        return db.query_all(_IDENTITIES, (user_ids, user_ids, issuer))

    @staticmethod
    def occupants(db, issuer, subject):
        return db.query_all(_OCCUPANTS, (issuer, subject, issuer, subject))

    @staticmethod
    def confirmed_username(db, issuer, username):
        return db.query_all(_MATCHED, (issuer, username, issuer, username))

    @staticmethod
    def confirmed_subject(db, issuer, subject):
        return db.query_one(_EXACT, (issuer, subject))

    @staticmethod
    def save_preview(db, key, actor, target, subject, allow_transfer, issuer, fingerprint, expires):
        db.execute(_SAVE_PREVIEW, (key, actor, target, subject, allow_transfer, issuer, fingerprint, expires))

    @staticmethod
    def lock_preview(db, key):
        return db.query_one(_PREVIEW, (key,))

    @staticmethod
    def lock_accounts(db, user_ids):
        db.query_all(_LOCK_ACCOUNTS, (list(user_ids),))

    @staticmethod
    def consume_preview(db, key):
        db.execute(_DELETE_PREVIEW, (key,))

    @staticmethod
    def delete_primary_identity(db, user_id):
        db.execute(_DELETE_IDENTITY, (user_id,))

    @staticmethod
    def create_link(db, issuer, subject, user_id, reason, *, username=''):
        db.execute(_CREATE_LINK, (issuer, subject, user_id, username, reason))

    @staticmethod
    def transfer_primary_identity(db, source, target):
        db.execute(_TRANSFER_PRIMARY, (target, source))

    @staticmethod
    def transfer_placeholder_records(db, source, target):
        db.execute(_TRANSFER_DEVICES, (target, source))
        db.query_one(_TRANSFER_EVENTS, (source, target))
        db.execute(_DELETE_PLACEHOLDER, (source,))

    @staticmethod
    def has_other_references(db, user_id):
        checks = []
        for reference in db.query_all(_ACCOUNT_FKS):
            relation, column = reference['relation'], reference['owner_column']
            if (relation, column) in _OWNED_DISPOSABLE:
                continue
            table = Identifier(reference['schema'], relation).as_string()
            key = Identifier(column).as_string()
            checks.append(f'EXISTS (SELECT FROM {table} WHERE {key}=%s)')
        if not checks:
            return False
        statement = StatementSpec('account.disallowed_migration_references',
                                  'SELECT ' + ' OR '.join(checks) + ' AS present', prepare=False)
        return db.query_one(statement, [user_id] * len(checks))['present']
