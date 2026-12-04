"""Account and authentication layouts for user-data-auth-records-v6."""

MIGRATION = 'user-data-auth-records-v6'
IDENTITY_INDEX = 'avatar_account_ids'
KEY_SEED = 'avatar_account_key_seed'
PRELOGIN = ('login_limits', 'recovery_limits', 'oidc_login_states')

COLUMNS = {
    'users': 'id username password role created_at is_root person_type student_id teacher_id account_status account_reason email phone onboarding_stage',
    'oidc_identities': 'issuer subject user_id phone verified_at username',
    'oidc_identity_links': 'issuer subject user_id username town_principal_id evidence verified_at',
    'platform_bindings': 'platform account_id user_id created_at',
    'platform_entry_tokens': 'token_hash platform account_id issued_for_user_id expires used_at',
    'sessions': 'token user_id csrf expires auth_method access_scope',
    'provision_jobs': 'id submission_id status attempts error updated_at next_attempt_at registration_phase',
}
DEFAULTS = {
    'users': {'is_root': '0', 'person_type': "'student'", 'account_status': "'active'",
              'account_reason': "''", 'onboarding_stage': "'done'"},
    'oidc_identities': {'username': "''"},
    'oidc_identity_links': {'username': "''"},
    'sessions': {'auth_method': "'local'", 'access_scope': "'full'"},
    'provision_jobs': {'attempts': '0', 'error': "''", 'next_attempt_at': '0', 'registration_phase': "'queued'"},
}
TYPES = {'is_root': 'bigint', 'attempts': 'bigint', 'expires': 'double precision', 'next_attempt_at': 'double precision'}
NULLABLE = frozenset('auth_student_id auth_teacher_id auth_email auth_phone auth_verified_at auth_town_principal_id '
                     'auth_issued_for_user_id auth_used_at auth_submission_id auth_bound_user'.split())


def field(table, column):
    if column == 'user_id' or (column == 'id' and table == 'users'):
        return None
    if column == 'created_at':
        return column
    return 'auth_' + ('job_id' if column == 'id' else column)


FIELDS = {storage: TYPES.get(column, 'text') for table, columns in COLUMNS.items() for column in columns.split()
          if (storage := field(table, column)) not in (None, 'created_at')}
FIELDS.update(auth_bound_user='text', auth_limit_kind='text', auth_limit_key='text')
LIMIT_KIND = 'account_auth_limits'
LIMIT_RECORD = (None, 'auth_limit_kind auth_limit_key auth_attempts auth_expires', {},
                "user_id<>'' AND auth_limit_kind IN ('login_limits','recovery_limits')")
PRIVATE_KINDS = frozenset(COLUMNS) | {LIMIT_KIND}
RECORDS = {}
for name, columns in COLUMNS.items():
    fields = [field(name, column) for column in columns.split() if field(name, column)]
    condition = "user_id<>''"
    if name == 'users':
        condition += " AND auth_onboarding_stage IN ('welcome','tour','done')"
    elif name == 'platform_entry_tokens':
        fields.append('auth_bound_user')
        condition = "user_id=coalesce(auth_bound_user,auth_issued_for_user_id,'')"
    elif name in ('sessions', 'provision_jobs'):
        condition = ''
    RECORDS[name] = (-17 if name == 'users' else None, ' '.join(fields), {}, condition)

KEYS = {
    'users': {
        'login-name': 'NEW.auth_username',
        'login-email': 'NEW.auth_email',
        'login-phone': 'NEW.auth_phone',
        'root-account': 'CASE WHEN NEW.auth_is_root=1 THEN true END',
    },
    'oidc_identities': {
        'oidc-subject': 'jsonb_build_array(NEW.auth_issuer,NEW.auth_subject)',
        'oidc-owner': 'NEW.user_id',
        'oidc-verified-phone': 'NEW.auth_phone',
    },
    'oidc_identity_links': {
        'oidc-link-subject': 'jsonb_build_array(NEW.auth_issuer,NEW.auth_subject)',
        'oidc-link-owner': 'jsonb_build_array(NEW.user_id,NEW.auth_issuer)',
    },
    'platform_bindings': {
        'platform-account': 'jsonb_build_array(NEW.auth_platform,NEW.auth_account_id)',
        'platform-owner': 'jsonb_build_array(NEW.auth_platform,NEW.user_id)',
    },
    'platform_entry_tokens': {'entry-token': 'NEW.auth_token_hash'},
    'sessions': {'session-token': 'NEW.auth_token'},
    'provision_jobs': {'provision-id': 'NEW.auth_job_id', 'provision-submission': 'NEW.auth_submission_id'},
}
