"""Storage layouts and compatibility columns for peer protocol ledgers."""

MIGRATION = 'user-data-wire-records-v5'
FIELDS = {f'wire_{name}': 'text' for name in (
    'local_aic', 'peer_aic', 'command_id', 'fingerprint', 'document', 'session_id',
    'task_id', 'state', 'sent_at', 'group_id', 'result_id', 'operation', 'outcome',
)}
FIELDS.update(wire_result_number='bigint', wire_is_latest='boolean',
              wire_intent_pending='boolean', wire_started='boolean')
COLUMN_NAMES = {field: field.removeprefix('wire_') for field in FIELDS}
NULLABLE = frozenset(('wire_document', 'wire_task_id', 'wire_fingerprint', 'wire_group_id', 'wire_outcome'))


def _record(columns, *, defaults=None, required=()):
    return (None, ' '.join(f'wire_{column}' for column in columns.split()), defaults or {},
            ' AND '.join(f'wire_{column} IS NOT NULL' for column in required))


RECORDS = {
    'agent_wire_receipts': _record('local_aic peer_aic command_id fingerprint document', required=('fingerprint',)),
    'agent_wire_results': _record('command_id local_aic peer_aic session_id task_id state document result_number',
                                  defaults={'result_number': "nextval('avatar_wire_result_number_seq')"},
                                  required=('task_id', 'document')),
    'agent_wire_command_times': _record('local_aic peer_aic command_id sent_at task_id fingerprint'),
    'agent_wire_delegated_results': _record('local_aic peer_aic group_id result_id session_id task_id document is_latest',
                                           required=('group_id', 'task_id', 'document')),
    'agent_wire_audits': _record('local_aic peer_aic command_id task_id session_id group_id operation intent_pending started outcome',
                                defaults={'intent_pending': 'true', 'started': 'false'}, required=('task_id',)),
}
