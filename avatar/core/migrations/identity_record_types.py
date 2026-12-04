"""Typed layouts for identity, reviews, audit, and task controls."""

MIGRATION = 'user-data-identity-records-v4'
SYSTEM_PARTITION = 'avatar_system_records'

FIELDS = {
    'avatar_aic': 'text', 'avatar_certificate': 'text', 'avatar_profile': 'text',
    'avatar_identity_status': 'text', 'reviewer_id': 'text', 'review_approved': 'bigint',
    'identity_event_id': 'bigint', 'audit_actor_id': 'text', 'audit_detail': 'text',
    'control_task_id': 'text', 'control_status': 'text', 'control_next_attempt': 'double precision',
}

RECORDS = {
    'avatar_records': (-16, 'avatar_aic avatar_certificate avatar_profile last_modified_at created_at updated_at acs_input acs_document avatar_identity_status',
                       {'acs_input': "'{}'", 'acs_document': "'{}'", 'identity_status': "'active'"}, ''),
    'account_reviews': (None, 'identity_event_id reviewer_id review_approved profile_reason created_at', {}, ''),
    'audit_events': (None, 'identity_event_id actor action audit_detail created_at audit_actor_id', {}, ''),
    'agent_protocol_controls': (None, 'control_task_id action control_status control_next_attempt error',
                                {'status': "'queued'", 'next_attempt': '0', 'error': "''"}, ''),
}

COLUMN_NAMES = {
    'avatar_aic': 'aic', 'avatar_certificate': 'certificate', 'avatar_profile': 'profile',
    'avatar_identity_status': 'identity_status', 'reviewer_id': 'reviewer', 'review_approved': 'approved',
    'identity_event_id': 'id', 'audit_actor_id': 'actor_id', 'audit_detail': 'detail',
    'control_task_id': 'task_id', 'control_status': 'status', 'control_next_attempt': 'next_attempt',
}
NULLABLE = frozenset(('reviewer_id', 'audit_actor_id'))
