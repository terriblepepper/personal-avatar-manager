"""Physical column layouts for EverOS records in user partitions."""

from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX

MIGRATION = 'user-data-everos-records-v8'

VECTORS = ('owner_hash index_signature project_id kind record_id entry_id md_path content_sha256 '
           'group_name title summary content tokens metadata embedding subject_embedding')
LAYOUTS = {
    'everos_queue': ('owner_hash index_signature project_id md_path kind change_type lsn mtime status '
                     'retryable retry_count error first_seen_at last_changed_at last_attempt_at lease_until updated_at'),
    'everos_vectors': VECTORS + ' updated_at',
    'everos_archive_rows': 'owner_hash index_signature source_table source_row_id row_data source_schema digest',
    'everos_archive_blobs': 'owner_hash index_signature kind record_id media_type payload digest',
    'everos_vector_stage': VECTORS.replace('project_id', 'project_id generation'),
}
KEYS = {
    'everos_queue': 'owner_hash,index_signature,project_id,md_path',
    'everos_vectors': 'owner_hash,index_signature,project_id,record_id',
    'everos_archive_rows': 'owner_hash,index_signature,source_table,source_row_id',
    'everos_archive_blobs': 'owner_hash,index_signature,kind,record_id',
    'everos_vector_stage': 'owner_hash,index_signature,project_id,generation,record_id',
}
TYPES = {
    'lsn': 'bigint', 'mtime': 'double precision', 'lease_until': 'double precision',
    'updated_at': 'double precision', 'retryable': 'boolean', 'retry_count': 'integer',
    'metadata': 'jsonb', 'embedding': 'real[]', 'subject_embedding': 'real[]',
    'payload': 'bytea', 'row_data': 'jsonb',
}
FIELDS = {'everos_' + field: TYPES.get(field, 'text')
          for layout in LAYOUTS.values() for field in layout.split()}
COLUMN_NAMES = {field: field.removeprefix('everos_') for field in FIELDS}
NULLABLE = frozenset('everos_' + name for name in ('retryable', 'last_attempt_at', 'embedding', 'subject_embedding'))
RECORDS = {kind: (None, ' '.join('everos_' + field for field in layout.split()), {},
                  "everos_owner_hash=encode(sha256(convert_to(user_id,'UTF8')),'hex')")
           for kind, layout in LAYOUTS.items()}
WRITE_VIEWS = frozenset(WRITE_VIEW_PREFIX + kind for kind in RECORDS)
