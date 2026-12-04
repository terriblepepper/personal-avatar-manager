"""Version 7 layouts for personal AIP task history."""

MIGRATION = 'user-data-aip-records-v7'
REGISTRY = 'avatar_aip_task_keys'
TASKS = 'avatar_aip_tasks'
COMMANDS = 'avatar_aip_task_commands'
RECEIPTS = 'avatar_direct_receipts'
FIELDS = {'aip_number': 'bigint', 'aip_deadline': 'double precision', 'aip_direct_peer': 'text',
          'aip_direct_skill': 'text', 'aip_settled': 'boolean', 'aip_audit_until': 'double precision'}
NULLABLE = frozenset(('aip_deadline', 'aip_direct_peer', 'aip_direct_skill'))
SCOPE = 'wire_local_aic wire_peer_aic wire_group_id wire_session_id wire_task_id'
RECORDS = {
    TASKS: (None, SCOPE + ' wire_command_id wire_document aip_deadline aip_number aip_direct_peer aip_direct_skill',
            {}, "wire_group_id IS NOT NULL AND wire_task_id IS NOT NULL AND wire_document IS NOT NULL"),
    COMMANDS: (None, SCOPE + ' wire_command_id aip_number', {},
               "wire_group_id IS NOT NULL AND wire_task_id IS NOT NULL"),
    RECEIPTS: (None, 'aip_number wire_local_aic wire_peer_aic wire_group_id wire_command_id wire_fingerprint '
               'wire_document wire_operation aip_settled wire_outcome aip_audit_until',
               {'settled': 'true', 'audit_until': '0'},
               "wire_group_id IS NOT NULL AND wire_document IS NOT NULL AND wire_fingerprint IS NOT NULL"),
}
COLUMN_NAMES = {field: field.removeprefix('wire_').removeprefix('aip_')
                for _, fields, _, _ in RECORDS.values() for field in fields.split()}
COLUMN_NAMES['aip_number'] = 'task_number'
