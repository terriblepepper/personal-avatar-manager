"""Typed layouts and legacy business keys for the third user-data migration."""

MIGRATION = 'user-data-account-records-v3'
WRITE_VIEW_PREFIX = 'account_record_'

FIELDS = {
    'entity_port': 'bigint', 'old_aic': 'text', 'new_aic': 'text',
    'identity_job_id': 'text', 'identity_job_attempts': 'bigint', 'identity_job_status': 'text', 'actor': 'text', 'action': 'text',
    'expected_aic': 'text', 'remote_aic': 'text', 'next_attempt_at': 'double precision',
    'preview_token_hash': 'text', 'preview_actor_id': 'text', 'preview_subject': 'text',
    'allow_empty_transfer': 'bigint', 'issuer': 'text', 'fingerprint': 'text', 'expires': 'double precision',
    'receipt_scope': 'text', 'receipt_request_id': 'text', 'receipt_task_id': 'text',
    'peer_user_id': 'text', 'material_path': 'text', 'visibility': 'text',
    'pending_input_id': 'bigint', 'input_task_id': 'text', 'input_request_id': 'text',
    'input_message': 'text', 'applied': 'bigint', 'skill_commands': 'text', 'removed_skills': 'text',
}

RECORDS = {
    'avatar_entity_ports': (-15, 'entity_port', {}, 'entity_port BETWEEN 1024 AND 65535'),
    'avatar_identity_changes': (None, 'old_aic new_aic created_at', {}, ''),
    'avatar_identity_jobs': (None, 'identity_job_id actor action expected_aic identity_job_status error identity_job_attempts next_attempt_at created_at updated_at remote_aic',
                             {'error': "''", 'attempts': '0', 'next_attempt_at': '0', 'remote_aic': "''"}, ''),
    'identity_migration_previews': (None, 'preview_token_hash preview_actor_id preview_subject allow_empty_transfer issuer fingerprint expires', {}, ''),
    'agent_dialogue_controls': (None, 'receipt_task_id receipt_request_id', {}, ''),
    'agent_request_receipts': (None, 'receipt_scope receipt_request_id fingerprint receipt_task_id', {}, ''),
    'agent_peer_auto_accept': (None, 'peer_user_id', {}, 'user_id <> peer_user_id'),
    'material_folders': (None, 'material_path caption visibility', {'caption': "''"}, ''),
    'agent_pending_inputs': (None, 'pending_input_id input_task_id input_request_id input_message applied skill_commands removed_skills',
                             {'id': "nextval('agent_pending_inputs_id_seq')", 'applied': '0',
                              'skill_commands': "''", 'removed_skills': "'[]'"}, ''),
}

COLUMN_NAMES = {
    'entity_port': 'port', 'identity_job_id': 'id', 'identity_job_status': 'status',
    'identity_job_attempts': 'attempts',
    'preview_token_hash': 'token_hash', 'preview_actor_id': 'actor_id', 'preview_subject': 'subject',
    'receipt_scope': 'scope', 'receipt_request_id': 'request_id', 'receipt_task_id': 'task_id',
    'material_path': 'path', 'pending_input_id': 'id', 'input_task_id': 'task_id',
    'input_request_id': 'request_id', 'input_message': 'message',
}

# The preceding business columns keep their position for positional SQL and compatibility.
OWNER_OFFSET = {'avatar_identity_changes': 2, 'avatar_identity_jobs': 1,
                'identity_migration_previews': 2, 'agent_pending_inputs': 2,
                'agent_dialogue_controls': 1}

DIALOGUE_ID = {'receipt_task_id': 'dialogue_id'}

CASCADE_OWNER = ('agent_peer_auto_accept', 'material_folders')

GLOBAL_KEYS = {
    'avatar_entity_ports': {'avatar_entity_ports': 'entity_port'},
    'avatar_identity_changes': {'avatar_identity_changes': 'old_aic', 'avatar_identity_changes_new': 'new_aic'},
    'avatar_identity_jobs': {'avatar_identity_jobs': 'identity_job_id'},
    'identity_migration_previews': {'identity_migration_previews': 'preview_token_hash'},
    'agent_pending_inputs': {'agent_pending_inputs': 'pending_input_id'},
}
