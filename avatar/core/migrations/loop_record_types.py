"""Typed generation checkpoints and draft fragments."""

from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX

MIGRATION = 'user-data-loop-checkpoints-v13'
RUNS = 'agent_loop_runs'
CHUNKS = 'agent_loop_chunks'
FIELDS = {
    'loop_uuid': 'uuid', 'loop_scope': 'text', 'loop_scope_id': 'text', 'loop_run_id': 'text',
    'loop_writer': 'text', 'loop_revision': 'bigint', 'loop_retired_writers': 'text[]',
    'loop_state': 'jsonb', 'loop_storage_bytes': 'bigint', 'loop_updated_at': 'timestamptz',
    'loop_chat_job': 'text', 'loop_chunk_run': 'uuid', 'loop_draft': 'text',
    'loop_start_byte': 'bigint', 'loop_is_binary': 'boolean', 'loop_content': 'bytea',
}
COLUMN_NAMES = {
    **{name: name.removeprefix('loop_') for name in FIELDS},
    'loop_uuid': 'id', 'loop_chunk_run': 'run',
}
NULLABLE = frozenset(('loop_chat_job',))
RECORDS = {
    RUNS: (None, 'loop_uuid loop_scope loop_scope_id loop_run_id loop_writer loop_revision loop_retired_writers '
           'loop_state loop_storage_bytes loop_updated_at loop_chat_job',
           {'id': 'gen_random_uuid()', 'revision': '1', 'retired_writers': "'{}'::text[]",
            'state': "'{}'::jsonb", 'storage_bytes': '0', 'updated_at': 'now()'},
           "loop_scope IN ('chat','dialogue','protocol') AND loop_storage_bytes>=0 "
           "AND jsonb_typeof(loop_state)='object' AND octet_length(loop_state::text)<=4194304"),
    CHUNKS: (None, 'loop_chunk_run loop_draft loop_start_byte loop_is_binary loop_content', {}, 'loop_start_byte>=0'),
}
WRITE_VIEWS = frozenset(WRITE_VIEW_PREFIX + table for table in RECORDS)
