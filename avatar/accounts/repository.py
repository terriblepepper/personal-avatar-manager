"""Account persistence and reference checks."""


from avatar.contracts.db import AccountScope, ServiceScope, StatementSpec
from avatar.core.db import now


_ADVANCE_ONBOARDING = StatementSpec('account.advance_onboarding', """UPDATE users SET onboarding_stage=%s
    WHERE id=%s AND role='user'
      AND (onboarding_stage='welcome' OR (onboarding_stage='tour' AND %s='done'))""")
_READ_ONBOARDING = StatementSpec(
    'account.read_onboarding', 'SELECT onboarding_stage, role FROM users WHERE id=%s',
)
_REVOKE_SESSION = StatementSpec(
    'account.revoke_session', 'DELETE FROM account_sessions WHERE token=%s AND user_id=%s',
)

_READ_SESSION = StatementSpec('account.read_session', """SELECT
    u.id,u.username,u.role,u.is_root::int AS is_root,u.person_type,u.student_id,u.teacher_id,
    u.account_status,u.account_reason,u.email,u.phone,u.onboarding_stage,s.csrf,s.access_scope,s.auth_method,
    i.subject,i.username AS identity_name,i.verified_at,
    CASE WHEN %s THEN avatar_auth_profile_draft(u.id) END AS draft
    FROM account_sessions s JOIN users u ON u.id=s.user_id
    LEFT JOIN LATERAL (
        SELECT subject,username,verified_at FROM (
            SELECT linked.subject,linked.username,linked.verified_at,0 AS priority
            FROM account_oidc_links linked WHERE linked.user_id=u.id AND linked.issuer=%s
            UNION ALL SELECT primary_identity.subject,primary_identity.username,primary_identity.verified_at,1
            FROM account_oidc_identities primary_identity WHERE primary_identity.user_id=u.id
        ) choices ORDER BY priority LIMIT 1
    ) i ON NOT u.is_root
    WHERE s.token=%s AND s.expires_at>to_timestamp(%s)""")
_CREATE_LOCAL_ACCOUNT = StatementSpec('account.create_local', """INSERT INTO users
    (id,username,password,role,created_at,person_type,student_id,email,phone,onboarding_stage)
    VALUES (%s,%s,%s,'user',CURRENT_TIMESTAMP,%s,%s,%s,%s,'welcome')""")
_CREATE_ROOT = StatementSpec('account.create_root', """INSERT INTO users
    (id,username,password,role,created_at,is_root) VALUES (%s,'admin',%s,'admin',CURRENT_TIMESTAMP,TRUE)""")
_LOOKUP_LOGIN_SQL = """SELECT u.* FROM users u WHERE u.id=(
    SELECT id FROM (
        SELECT id,0 AS priority FROM users WHERE username=%s
        UNION ALL SELECT id,1 FROM users WHERE email=%s AND email<>''
        UNION ALL SELECT id,1 FROM users WHERE phone=%s AND phone<>''
    ) candidates ORDER BY priority,id LIMIT 1
)"""
_LOOKUP_LOGIN = StatementSpec('account.lookup_login', _LOOKUP_LOGIN_SQL)
_LOCK_LOGIN = StatementSpec('account.lock_login', _LOOKUP_LOGIN_SQL + ' FOR UPDATE')
_CONTACT_ALIAS_LOCK = StatementSpec('account.contact_alias_lock',
    "SELECT pg_advisory_xact_lock(hashtextextended(current_schema()||':contact:'||%s,0))")
_RATE_LIMIT = StatementSpec('account.rate_limit', """SELECT attempts,extract(epoch FROM expires_at) AS reset_at
    FROM account_auth_rate_limits WHERE limit_kind=%s AND limit_key=%s AND expires_at>to_timestamp(%s)
      AND user_id IS NOT DISTINCT FROM %s""")
_SAVE_RATE_LIMIT = StatementSpec('account.save_rate_limit', """INSERT INTO account_auth_rate_limits
    (limit_kind,limit_key,attempts,expires_at,user_id) VALUES (%s,%s,%s,to_timestamp(%s),%s)
    ON CONFLICT (limit_kind,limit_key) DO UPDATE SET attempts=excluded.attempts,
        expires_at=excluded.expires_at,user_id=excluded.user_id""")
_CLEAR_RATE_LIMIT = StatementSpec('account.clear_rate_limit', """DELETE FROM account_auth_rate_limits
    WHERE limit_kind=%s AND limit_key=%s AND (user_id IS NULL OR user_id=%s)""")
_REPLACE_PASSWORD = StatementSpec('account.replace_password', 'UPDATE users SET password=%s WHERE id=%s')
_REVOKE_ENTRY_TOKENS = StatementSpec('account.revoke_entry_tokens', """UPDATE account_platform_entry_tokens
    SET used_at=CURRENT_TIMESTAMP WHERE issued_for_user_id=%s AND used_at IS NULL""")
_CLEAR_ACCOUNT_LIMITS = StatementSpec('account.clear_owner_limits', """DELETE FROM account_auth_rate_limits
    WHERE limit_kind='login_limits' AND (user_id=%s OR (user_id IS NULL AND limit_key LIKE %s))""")
_ISSUE_SESSION = StatementSpec('account.issue_session', """INSERT INTO account_sessions
    (token,user_id,csrf,expires_at,access_scope,auth_method) VALUES (%s,%s,%s,to_timestamp(%s),%s,%s)""")
_ACCOUNT_ACTOR = StatementSpec('account.actor', '''SELECT id,username,role,is_root::int AS is_root,
    person_type,account_status,onboarding_stage FROM users WHERE id=%s''')
_SESSION_ACCOUNT = StatementSpec('account.session_account', """SELECT id,username,role,is_root::int AS is_root,
    person_type,student_id,teacher_id,account_status,account_reason,email,phone,onboarding_stage
    FROM users WHERE id=%s""")
_SESSION_IDENTITY = StatementSpec('account.session_identity', """SELECT subject,username,verified_at
    FROM account_oidc_identities WHERE user_id=%s""")
_AUTH_EXPIRED = tuple(StatementSpec('account.prune_' + table, f"""WITH expired AS (
    SELECT {keys} FROM {table} WHERE expires_at<=CURRENT_TIMESTAMP
    ORDER BY expires_at LIMIT 500 FOR UPDATE SKIP LOCKED
)
DELETE FROM {table} entry USING expired WHERE {match}""") for table, keys, match in (
    ('account_sessions', 'token', 'entry.token=expired.token'),
    ('account_auth_rate_limits', 'limit_kind,limit_key',
     '(entry.limit_kind,entry.limit_key)=(expired.limit_kind,expired.limit_key)'),
    ('account_oidc_login_states', 'state_hash', 'entry.state_hash=expired.state_hash'),
    ('account_platform_entry_tokens', 'token_hash', 'entry.token_hash=expired.token_hash'),
    ('account_identity_migration_previews', 'token_hash', 'entry.token_hash=expired.token_hash'),
))
_ENTRY_FIELDS = """SELECT token_hash,platform,account_id,issued_for_user_id,used_at,
    extract(epoch FROM expires_at) AS expires FROM account_platform_entry_tokens WHERE token_hash=%s"""
_ENTRY = StatementSpec('account.platform_entry', _ENTRY_FIELDS)
_LOCK_ENTRY = StatementSpec('account.lock_platform_entry', _ENTRY_FIELDS + ' FOR UPDATE')
_PLATFORM_OWNER = StatementSpec('account.platform_owner', """SELECT user_id FROM account_platform_bindings
    WHERE platform=%s AND account_id=%s""")
_PLATFORM_BINDINGS = StatementSpec('account.platform_bindings', """SELECT platform,account_id,created_at
    FROM account_platform_bindings WHERE user_id=%s ORDER BY platform""")
_PLATFORM_LINK_EXISTS = StatementSpec('account.platform_link_exists', """SELECT account_id FROM account_platform_bindings
    WHERE platform=%s AND user_id=%s""")
_ISSUE_ENTRY = StatementSpec('account.issue_entry', """INSERT INTO account_platform_entry_tokens
    (token_hash,platform,account_id,issued_for_user_id,expires_at)
    VALUES (%s,%s,%s,%s,to_timestamp(%s))""")
_CREATE_PLATFORM_LINK = StatementSpec('account.create_platform_binding', """INSERT INTO account_platform_bindings
    (platform,account_id,user_id,created_at) VALUES (%s,%s,%s,CURRENT_TIMESTAMP)""")
_CONSUME_ENTRY = StatementSpec('account.consume_entry', """UPDATE account_platform_entry_tokens
    SET used_at=clock_timestamp(),bound_user_id=%s
    WHERE token_hash=%s AND used_at IS NULL AND expires_at>clock_timestamp()""")
_ISSUE_OIDC_STATE = StatementSpec('account.issue_oidc_state', """INSERT INTO account_oidc_login_states
    (state_hash,browser_hash,verifier,nonce,person_type,return_to,platform_token,expires_at)
    VALUES (%s,%s,%s,%s,'student',%s,%s,to_timestamp(%s))""")
_LOCK_OIDC_STATE = StatementSpec('account.lock_oidc_state', """SELECT *,extract(epoch FROM expires_at) AS expires
    FROM account_oidc_login_states WHERE state_hash=%s FOR UPDATE""")
_DELETE_OIDC_STATE = StatementSpec('account.consume_oidc_state', 'DELETE FROM account_oidc_login_states WHERE state_hash=%s')
_OIDC_SUBJECT = StatementSpec('account.oidc_subject', """SELECT user_id,false AS linked
    FROM account_oidc_identities WHERE issuer=%s AND subject=%s
    UNION ALL SELECT user_id,true FROM account_oidc_links WHERE issuer=%s AND subject=%s
    ORDER BY linked LIMIT 1""")
_LOCK_OIDC_ACCOUNT = StatementSpec('account.lock_oidc_account', """SELECT id,is_root,account_status FROM users
    WHERE id=%s FOR UPDATE""")
_VERIFY_OIDC_PRIMARY = StatementSpec('account.verify_primary_oidc', """UPDATE account_oidc_identities
    SET username=%s,verified_at=CURRENT_TIMESTAMP WHERE issuer=%s AND subject=%s AND user_id=%s""")
_VERIFY_OIDC_LINK = StatementSpec('account.verify_linked_oidc', """UPDATE account_oidc_links
    SET username=%s,verified_at=CURRENT_TIMESTAMP WHERE issuer=%s AND subject=%s AND user_id=%s""")
_NEW_LOGIN_DEVICE = StatementSpec('account.new_login_device', """INSERT INTO account_login_devices
    (user_id,device_hash,os,browser,webview,ip,first_seen,last_seen)
    VALUES (%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) ON CONFLICT(user_id,device_hash) DO NOTHING""")
_UPDATE_LOGIN_DEVICE = StatementSpec('account.update_login_device', """UPDATE account_login_devices
    SET os=%s,browser=%s,webview=%s,ip=%s,last_seen=CURRENT_TIMESTAMP WHERE user_id=%s AND device_hash=%s""")

_CONTACT_CONFLICT = StatementSpec('account.contact_conflict', """SELECT
    EXISTS (SELECT FROM users WHERE email=%s AND email<>'' AND id<>%s)
        OR EXISTS (SELECT FROM users WHERE phone=%s AND phone<>'' AND id<>%s) AS conflicting""")
_PHONE_USERNAME_CONFLICT = StatementSpec('account.phone_username_conflict', """SELECT EXISTS (
    SELECT FROM users WHERE username=ANY(%s::text[]) AND id<>%s
) AS conflicting""")
_USERNAME_PHONE_CONFLICT = StatementSpec('account.username_phone_conflict', """SELECT EXISTS (
    SELECT FROM users WHERE phone=%s AND phone<>''
) AS conflicting""")
_USER_PASSWORD = StatementSpec('account.user_password', 'SELECT password FROM users WHERE id=%s')
_CURRENT_CREDENTIAL = StatementSpec('account.current_credential', """SELECT id FROM users
    WHERE id=%s AND password=%s AND account_status='active' FOR UPDATE""")
_UPDATE_CONTACTS = StatementSpec('account.update_contacts', 'UPDATE users SET email=%s,phone=%s WHERE id=%s')
_USER_BY_HASH = StatementSpec('account.by_owner_hash', 'SELECT id FROM users WHERE owner_hash=%s')
_USER_ID = StatementSpec('account.lookup_id', 'SELECT id FROM users WHERE id=%s')
_OIDC_OWNER = StatementSpec('account.oidc_owner', """SELECT user_id
    FROM account_oidc_identities WHERE issuer=%s AND subject=%s
    UNION SELECT user_id FROM account_oidc_links WHERE issuer=%s AND subject=%s""")

_PERSON_TYPE = StatementSpec('account.person_type', 'SELECT person_type FROM users WHERE id=%s')
_SET_STUDENT_ID = StatementSpec('account.set_student_id', 'UPDATE users SET student_id=%s WHERE id=%s')
_SET_PERSON_TYPE = StatementSpec('account.set_person_type', 'UPDATE users SET person_type=%s WHERE id=%s')
_ROLE = StatementSpec('account.role', 'SELECT role FROM users WHERE id=%s')
_USERNAMES = StatementSpec('account.usernames', 'SELECT id,username FROM avatar_usernames(%s::text[])')
_ENQUEUE_PROVISION = StatementSpec('account.enqueue_provision', """INSERT INTO account_provision_jobs
    (id,submission_id,user_id,status,updated_at) VALUES (%s,%s,%s,'queued',%s)""")
_PROVISION_JOB = StatementSpec('account.provision_job', """SELECT * FROM account_provision_jobs WHERE id=%s""")
_LOCK_PROVISION_JOB = StatementSpec('account.lock_provision_job', _PROVISION_JOB.sql + ' FOR UPDATE')
_LOCK_COMPLETED_PROVISION_JOBS = StatementSpec('account.lock_completed_provision_jobs',
    """SELECT id FROM account_provision_jobs WHERE id=ANY(%s::text[]) AND status='done' ORDER BY id FOR UPDATE""")
_PROVISION_ACTIVE = StatementSpec('account.provision_active', """SELECT id FROM account_provision_jobs
    WHERE user_id=%s AND status IN ('queued','running','waiting') LIMIT 1""")
_RETRY_PROVISION = StatementSpec('account.retry_provision', """UPDATE account_provision_jobs
    SET status='queued',error='',updated_at=%s WHERE id=%s AND user_id=%s""")
_QUEUE_DEPTH = StatementSpec('account.provision_queue_depth', """SELECT
    count(*) FILTER (WHERE status='queued') AS queued,
    count(*) FILTER (WHERE status='running') AS running
    FROM account_provision_jobs WHERE status IN ('queued','running')""")
_ROOT_ACTOR = StatementSpec('account.root_actor', "SELECT id,username FROM users WHERE is_root")
_INSERT_OPERATOR = StatementSpec('account.insert_operator', """INSERT INTO users
    (id,username,password,role,created_at) VALUES (%s,%s,%s,'admin',CURRENT_TIMESTAMP)""")
_LOCK_USERNAME = StatementSpec('account.lock_username', """SELECT id,is_root FROM users
    WHERE username=%s FOR UPDATE""")
_PRIMARY_OIDC = StatementSpec('account.primary_oidc', 'SELECT issuer,subject FROM account_oidc_identities WHERE user_id=%s')
_ASSOCIATE_OIDC = StatementSpec('account.associate_oidc', """INSERT INTO account_oidc_identities
    (issuer,subject,user_id) VALUES (%s,%s,%s)""")
_REVOKE_SESSIONS = StatementSpec('account.revoke_all_sessions', 'DELETE FROM account_sessions WHERE user_id=%s')


def has_root_account(connection):
    return connection.execute('SELECT EXISTS(SELECT FROM users WHERE is_root)').fetchone()[0]


def provision_queue_depth(session):
    return {'provision': session.query_one(_QUEUE_DEPTH)}


class AccountRepository:
    def __init__(self, database):
        self.database = database

    @staticmethod
    def create_local_account(db, user_id, username, password_hash, person_type, student_id, email, phone):
        db.execute(_CREATE_LOCAL_ACCOUNT, (user_id, username, password_hash, person_type,
                                          student_id or None, email, phone or None))

    @staticmethod
    def create_root(db, user_id, password_hash):
        db.execute(_CREATE_ROOT, (user_id, password_hash))

    @staticmethod
    def lookup_login(db, username, identifier, *, lock=False):
        return db.query_one(_LOCK_LOGIN if lock else _LOOKUP_LOGIN, (username, identifier, identifier))

    @staticmethod
    def lock_contact_aliases(db, aliases):
        for alias in sorted({value for value in aliases if value}):
            db.query_one(_CONTACT_ALIAS_LOCK, (alias,))

    @staticmethod
    def rate_limit(db, kind, key, current, owner=None):
        return db.query_one(_RATE_LIMIT, (kind, key, current, owner))

    @staticmethod
    def save_rate_limit(db, kind, key, attempts, reset, owner=None):
        db.execute(_SAVE_RATE_LIMIT, (kind, key, attempts, reset, owner))

    @staticmethod
    def clear_rate_limit(db, kind, key, owner):
        db.execute(_CLEAR_RATE_LIMIT, (kind, key, owner))

    # 职责：在调用方事务内更新密码并撤销旧认证凭据。
    # 输入：db 为写事务连接，user_id 为目标账户，password_hash 为事务外计算的新密码哈希。
    # 结果与约束：存入新哈希，删除该用户全部会话，消费未使用的已绑定入口，并清理按账户限流记录；不单独提交事务。
    @staticmethod
    def replace_password(db, user_id, password_hash):
        db.execute(_REPLACE_PASSWORD, (password_hash, user_id))
        db.execute(_REVOKE_SESSIONS, (user_id,))
        db.execute(_REVOKE_ENTRY_TOKENS, (user_id,))
        db.execute(_CLEAR_ACCOUNT_LIMITS, (user_id, '%:' + user_id))

    @staticmethod
    def revoke_entry_tokens(db, user_id):
        db.execute(_REVOKE_ENTRY_TOKENS, (user_id,))

    @staticmethod
    def actor(db, user_id):
        return db.query_one(_ACCOUNT_ACTOR, (user_id,))

    @staticmethod
    def session_account(db, user_id):
        return db.query_one(_SESSION_ACCOUNT, (user_id,))

    @staticmethod
    def session_identity(db, user_id):
        return db.query_one(_SESSION_IDENTITY, (user_id,))

    @staticmethod
    def issue_session(db, token_hash, user_id, csrf, expires, access_scope, auth_method):
        db.execute(_ISSUE_SESSION, (token_hash, user_id, csrf, expires, access_scope, auth_method))

    def prune_expired_auth(self):
        for statement in _AUTH_EXPIRED:
            with self.database.write(ServiceScope('Prune expired authentication records')) as session:
                session.execute(statement)

    @staticmethod
    def person_type(db, user_id):
        row = db.query_one(_PERSON_TYPE, (user_id,))
        return row['person_type'] if row else None

    @staticmethod
    def set_student_id(db, user_id, student_id):
        db.execute(_SET_STUDENT_ID, (student_id or None, user_id))

    @staticmethod
    def set_person_type(db, user_id, person_type):
        db.execute(_SET_PERSON_TYPE, (person_type, user_id))

    @staticmethod
    def role(db, user_id):
        row = db.query_one(_ROLE, (user_id,))
        return row['role'] if row else None

    @staticmethod
    def usernames(db, user_ids):
        return {row['id']: row['username'] for row in db.query_all(_USERNAMES, (user_ids,))} if user_ids else {}

    @staticmethod
    def enqueue_provisioning(db, identifier, submission_id, user_id):
        db.execute(_ENQUEUE_PROVISION, (identifier, submission_id, user_id, now()))

    @staticmethod
    def provision_job(db, identifier, *, lock=False):
        return db.query_one(_LOCK_PROVISION_JOB if lock else _PROVISION_JOB, (identifier,))

    @staticmethod
    def lock_completed_provision_jobs(db, identifiers):
        return db.query_all(_LOCK_COMPLETED_PROVISION_JOBS, (identifiers,))

    @staticmethod
    def provisioning_active(db, user_id):
        return db.query_one(_PROVISION_ACTIVE, (user_id,)) is not None

    @staticmethod
    def retry_provisioning(db, identifier, user_id):
        db.execute(_RETRY_PROVISION, (now(), identifier, user_id))

    @staticmethod
    def root_actor(db):
        return db.query_one(_ROOT_ACTOR)

    @staticmethod
    def insert_operator(db, user_id, username, password_hash):
        db.execute(_INSERT_OPERATOR, (user_id, username, password_hash))

    @staticmethod
    def username_for_update(db, username):
        return db.query_one(_LOCK_USERNAME, (username,))

    @staticmethod
    def primary_oidc(db, user_id):
        return db.query_one(_PRIMARY_OIDC, (user_id,))

    @staticmethod
    def associate_oidc(db, issuer, subject, user_id):
        db.execute(_ASSOCIATE_OIDC, (issuer, subject, user_id))

    @staticmethod
    def revoke_sessions(db, user_id):
        db.execute(_REVOKE_SESSIONS, (user_id,))

    def advance_onboarding(self, user_id, stage):
        with self.database.write(AccountScope(user_id)) as session:
            session.execute(_ADVANCE_ONBOARDING, (stage, user_id, stage))
            return session.query_one(_READ_ONBOARDING, (user_id,))

    def revoke_session(self, user_id, token_hash):
        with self.database.write(AccountScope(user_id)) as session:
            session.execute(_REVOKE_SESSION, (token_hash, user_id))

    def read_authenticated_session(self, token_hash, current_time, issuer, include_profile):
        with self.database.read(ServiceScope('Authenticate session cookie')) as db:
            return db.query_one(_READ_SESSION, (include_profile, issuer, token_hash, current_time))

    @staticmethod
    def platform_entry(db, token_hash, *, lock=False):
        return db.query_one(_LOCK_ENTRY if lock else _ENTRY, (token_hash,))

    @staticmethod
    def platform_owner(db, platform, account_id):
        return db.query_one(_PLATFORM_OWNER, (platform, account_id))

    @staticmethod
    def platform_bindings(db, user_id):
        return db.query_all(_PLATFORM_BINDINGS, (user_id,))

    @staticmethod
    def platform_link_exists(db, platform, user_id):
        return db.query_one(_PLATFORM_LINK_EXISTS, (platform, user_id)) is not None

    @staticmethod
    def issue_entry(db, token_hash, platform, account_id, user_id, expires):
        db.execute(_ISSUE_ENTRY, (token_hash, platform, account_id, user_id, expires))

    @staticmethod
    def create_platform_link(db, platform, account_id, user_id):
        db.execute(_CREATE_PLATFORM_LINK, (platform, account_id, user_id))

    @staticmethod
    def consume_entry(db, token_hash, user_id):
        return db.execute(_CONSUME_ENTRY, (user_id, token_hash)) == 1

    @staticmethod
    def issue_oidc_state(db, state_hash, browser_hash, verifier, nonce, return_to, platform_token, expires):
        db.execute(_ISSUE_OIDC_STATE, (state_hash, browser_hash, verifier, nonce, return_to, platform_token, expires))

    @staticmethod
    def lock_oidc_state(db, state_hash):
        return db.query_one(_LOCK_OIDC_STATE, (state_hash,))

    @staticmethod
    def consume_oidc_state(db, state_hash):
        db.execute(_DELETE_OIDC_STATE, (state_hash,))

    @staticmethod
    def oidc_subject(db, issuer, subject):
        return db.query_one(_OIDC_SUBJECT, (issuer, subject, issuer, subject))

    @staticmethod
    def lock_oidc_account(db, user_id):
        return db.query_one(_LOCK_OIDC_ACCOUNT, (user_id,))

    @staticmethod
    def mark_oidc_verified(db, issuer, subject, user_id, username, *, linked=False):
        db.execute(_VERIFY_OIDC_LINK if linked else _VERIFY_OIDC_PRIMARY, (username, issuer, subject, user_id))

    @staticmethod
    def record_login_device(db, user_id, device):
        fields = tuple(device[key] for key in ('os','browser','webview','ip'))
        if db.execute(_NEW_LOGIN_DEVICE, (user_id, device['hash'], *fields)):
            return True
        db.execute(_UPDATE_LOGIN_DEVICE, (*fields, user_id, device['hash']))
        return False

    @staticmethod
    def contact_conflict(db, user_id, email, phone):
        return db.query_one(_CONTACT_CONFLICT, (email, user_id, phone or None, user_id))['conflicting']

    @staticmethod
    def phone_username_conflict(db, user_id, aliases):
        return db.query_one(_PHONE_USERNAME_CONFLICT, (aliases, user_id))['conflicting']

    @staticmethod
    def username_phone_conflict(db, alias):
        return db.query_one(_USERNAME_PHONE_CONFLICT, (alias,))['conflicting']

    @staticmethod
    def password(db, user_id):
        return db.query_one(_USER_PASSWORD, (user_id,))

    @staticmethod
    def current_credential(db, user_id, stored):
        return db.query_one(_CURRENT_CREDENTIAL, (user_id, stored))

    @staticmethod
    def update_contacts(db, user_id, email, phone):
        db.execute(_UPDATE_CONTACTS, (email, phone or None, user_id))

    @staticmethod
    def by_owner_hash(db, owner_hash):
        row = db.query_one(_USER_BY_HASH, (owner_hash,))
        return row['id'] if row else None

    @staticmethod
    def lookup_id(db, user_id):
        row = db.query_one(_USER_ID, (user_id,))
        return row['id'] if row else None

    def oidc_owner(self, issuer, subject):
        with self.database.read(ServiceScope('Resolve verified OIDC identity')) as session:
            rows = session.query_all(_OIDC_OWNER, (issuer, subject, issuer, subject))
        return rows[0]['user_id'] if len(rows) == 1 else None
