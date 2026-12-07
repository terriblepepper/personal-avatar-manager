"""Physical PostgreSQL schema for the accounts domain."""

from avatar.core.schema_access import RelationAccess
from avatar.core.schema_registry import SchemaDefinition


SCHEMA = SchemaDefinition(
    table_names=(
        'users',
        'avatar_account_key_seed',
        'account_sessions',
        'account_oidc_identities',
        'account_oidc_links',
        'account_platform_bindings',
        'account_platform_entry_tokens',
        'account_provision_jobs',
        'account_auth_rate_limits',
        'account_oidc_login_states',
        'account_login_devices',
        'account_identity_migration_previews',
    ),
    setup=(
        '''DO $encoding$
        BEGIN
            IF current_setting('server_encoding') <> 'UTF8' THEN
                RAISE EXCEPTION 'Account hash storage requires a UTF8 database';
            END IF;
        END
        $encoding$''',
        """CREATE TYPE provision_status AS ENUM ('queued', 'waiting', 'running', 'done', 'failed')""",
    ),
    tables=(
        """CREATE TABLE avatar_account_key_seed (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            secret UUID NOT NULL DEFAULT gen_random_uuid()
        )""",
        """CREATE TABLE users (
            id TEXT NOT NULL,
            username TEXT NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            is_root BOOLEAN NOT NULL DEFAULT FALSE,
            person_type TEXT NOT NULL DEFAULT 'student',
            student_id TEXT,
            teacher_id TEXT,
            account_status TEXT NOT NULL DEFAULT 'active',
            account_reason TEXT NOT NULL DEFAULT '',
            email TEXT,
            phone TEXT,
            onboarding_stage TEXT NOT NULL DEFAULT 'done',
            owner_hash CHAR(64) GENERATED ALWAYS AS (encode(sha256(decode(replace(id,chr(92),repeat(chr(92),2)),'escape')),'hex')) STORED,
            PRIMARY KEY (id),
            UNIQUE (username),
            UNIQUE (owner_hash),
            UNIQUE (id, owner_hash),
            CHECK (id <> '' AND id <> '__system__')
        )""",
        """CREATE TABLE account_sessions (
            token TEXT NOT NULL,
            user_id TEXT,
            csrf TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            auth_method TEXT NOT NULL DEFAULT 'local',
            access_scope TEXT NOT NULL DEFAULT 'full',
            PRIMARY KEY (token)
        )""",
        """CREATE TABLE account_oidc_identities (
            issuer TEXT NOT NULL,
            subject TEXT NOT NULL,
            user_id TEXT NOT NULL,
            phone TEXT,
            verified_at TIMESTAMPTZ,
            username TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (issuer, subject),
            UNIQUE (user_id)
        )""",
        """CREATE TABLE account_oidc_links (
            issuer TEXT NOT NULL,
            subject TEXT NOT NULL,
            user_id TEXT NOT NULL,
            username TEXT NOT NULL DEFAULT '',
            town_principal_id TEXT,
            evidence TEXT NOT NULL,
            verified_at TIMESTAMPTZ,
            PRIMARY KEY (issuer, subject),
            UNIQUE (user_id, issuer)
        )""",
        """CREATE TABLE account_platform_bindings (
            platform TEXT NOT NULL,
            account_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (platform, account_id),
            UNIQUE (platform, user_id)
        )""",
        """CREATE TABLE account_platform_entry_tokens (
            token_hash TEXT NOT NULL,
            platform TEXT NOT NULL,
            account_id TEXT NOT NULL,
            issued_for_user_id TEXT,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at TIMESTAMPTZ,
            bound_user_id TEXT,
            PRIMARY KEY (token_hash)
        )""",
        """CREATE TABLE account_provision_jobs (
            id TEXT NOT NULL,
            submission_id TEXT NOT NULL,
            status provision_status NOT NULL,
            attempts BIGINT NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL,
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT to_timestamp(0),
            registration_phase TEXT NOT NULL DEFAULT 'queued',
            user_id TEXT,
            PRIMARY KEY (id),
            UNIQUE (submission_id)
        )""",
        """CREATE TABLE account_auth_rate_limits (
            limit_kind TEXT NOT NULL,
            limit_key TEXT NOT NULL,
            attempts BIGINT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            user_id TEXT,
            PRIMARY KEY (limit_kind, limit_key),
            CHECK (limit_kind IN ('login_limits','recovery_limits')),
            CHECK (attempts >= 0)
        )""",
        """CREATE TABLE account_oidc_login_states (
            state_hash TEXT NOT NULL,
            browser_hash TEXT NOT NULL,
            verifier TEXT NOT NULL,
            nonce TEXT NOT NULL,
            person_type TEXT NOT NULL,
            return_to TEXT NOT NULL,
            platform_token TEXT,
            expires_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (state_hash)
        )""",
        """CREATE TABLE account_login_devices (
            user_id TEXT NOT NULL,
            device_hash TEXT NOT NULL,
            os TEXT NOT NULL,
            browser TEXT NOT NULL,
            webview TEXT NOT NULL,
            ip TEXT NOT NULL,
            first_seen TIMESTAMPTZ NOT NULL,
            last_seen TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (user_id, device_hash)
        )""",
        """CREATE TABLE account_identity_migration_previews (
            token_hash TEXT NOT NULL,
            actor_id TEXT,
            user_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            allow_empty_transfer BOOLEAN NOT NULL,
            issuer TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (token_hash)
        )""",
    ),
    indexes=(
        """CREATE UNIQUE INDEX users_email ON users (email) WHERE email IS NOT NULL AND email <> ''""",
        """CREATE UNIQUE INDEX users_phone ON users (phone) WHERE phone IS NOT NULL AND phone <> ''""",
        """CREATE UNIQUE INDEX users_single_root ON users (is_root) WHERE is_root""",
        """CREATE INDEX account_sessions_expiry ON account_sessions (expires_at)""",
        """CREATE INDEX account_sessions_owner ON account_sessions (user_id)""",
        """CREATE UNIQUE INDEX account_oidc_identities_phone ON account_oidc_identities (phone) WHERE phone IS NOT NULL AND phone <> ''""",
        """CREATE INDEX account_platform_entry_tokens_expiry ON account_platform_entry_tokens (expires_at)""",
        """CREATE INDEX account_platform_entry_tokens_owner ON account_platform_entry_tokens ((COALESCE(bound_user_id, issued_for_user_id)))""",
        """CREATE INDEX account_provision_jobs_queue ON account_provision_jobs (next_attempt_at, updated_at, id) WHERE status IN ('queued','waiting')""",
        """CREATE INDEX account_provision_jobs_owner ON account_provision_jobs (user_id, updated_at DESC)""",
        """CREATE INDEX account_provision_jobs_running_owner ON account_provision_jobs (user_id) WHERE status='running'""",
        """CREATE INDEX account_auth_rate_limits_expiry ON account_auth_rate_limits (expires_at)""",
        """CREATE INDEX account_oidc_login_states_expiry ON account_oidc_login_states (expires_at)""",
        """CREATE INDEX account_identity_migration_previews_expiry ON account_identity_migration_previews (expires_at)""",
        """CREATE INDEX account_identity_migration_previews_owner_time ON account_identity_migration_previews (user_id, created_at DESC)""",
    ),
    foreign_keys=(
        """ALTER TABLE account_sessions ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_oidc_identities ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_oidc_links ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_platform_bindings ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_platform_entry_tokens ADD FOREIGN KEY (bound_user_id) REFERENCES users(id) ON DELETE SET NULL""",
        """ALTER TABLE account_platform_entry_tokens ADD FOREIGN KEY (issued_for_user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_provision_jobs ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_provision_jobs ADD FOREIGN KEY (submission_id) REFERENCES profile_submissions(id) ON DELETE CASCADE""",
        """ALTER TABLE account_provision_jobs ADD FOREIGN KEY (user_id, submission_id) REFERENCES profile_submissions(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE account_auth_rate_limits ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_login_devices ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_identity_migration_previews ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE account_identity_migration_previews ADD FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL""",
    ),
)


ACCESS = (
    RelationAccess('users', owner_column='id', runtime_write=False, select_columns=('id', 'username', 'role', 'created_at', 'is_root', 'person_type', 'account_status', 'onboarding_stage'), update_using="id=NULLIF(current_setting('avatar.user_id',true),'')", update_columns=('onboarding_stage', 'student_id', 'person_type')),
    RelationAccess('avatar_account_key_seed', service_access=False),
    RelationAccess('account_sessions', owner_column='user_id', runtime_write=False, delete_using="user_id=NULLIF(current_setting('avatar.user_id',true),'')"),
    RelationAccess('account_oidc_identities', owner_column='user_id', runtime_write=False),
    RelationAccess('account_oidc_links', owner_column='user_id', runtime_write=False),
    RelationAccess('account_platform_bindings', owner_column='user_id', runtime_write=False),
    RelationAccess('account_platform_entry_tokens'),
    RelationAccess('account_provision_jobs', owner_column='user_id', runtime_write=False),
    RelationAccess('account_auth_rate_limits'),
    RelationAccess('account_oidc_login_states'),
    RelationAccess('account_login_devices', owner_column='user_id', runtime_write=True),
    RelationAccess('account_identity_migration_previews'),
)


DISPATCH_TRIGGERS = (
    ('topology_account', 'users', 'UPDATE OF account_status', """
        IF OLD.account_status IS DISTINCT FROM NEW.account_status THEN
            PERFORM avatar_emit('work', 'topology');
        END IF;
    """),
    ('topology_oidc', 'account_oidc_identities', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('work', 'topology');
    """),
    ('topology_link', 'account_oidc_links', 'INSERT OR UPDATE OR DELETE', """
        PERFORM avatar_emit('work', 'topology');
    """),
    ('provision', 'account_provision_jobs', 'INSERT OR UPDATE OF status,next_attempt_at,registration_phase', """
        IF NEW.status IN ('queued','waiting') THEN PERFORM avatar_emit('work', 'provision'); END IF;
        PERFORM avatar_emit('overview', NEW.user_id);
    """),
)
