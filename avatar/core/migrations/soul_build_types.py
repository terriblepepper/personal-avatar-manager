"""Soul build fields and SQL defaults retained across the partition migration."""

MIGRATION = 'user-data-soul-builds-v15'
TABLE = 'soul_builds'
COLUMNS = {f'build_{name}': name for name in (
    'id prompt asset_ids profile_snapshot profile_revision status progress stage notes document error reviewer '
    'reason created_at updated_at reviewed_at interview_rounds interview observations phase asset_captions '
    'question_plan interview_observations analyzed_answers bank_answers followup_rounds parent_build origin '
    'memory_context memory_fingerprint memory_tree chat_samples rebuild').split()}
COUNTERS = ('progress', 'interview_rounds', 'analyzed_answers', 'followup_rounds', 'rebuild')
FIELDS = dict.fromkeys(COLUMNS, 'text') | {f'build_{name}': 'bigint' for name in COUNTERS}
NULLABLE = {'build_reviewer', 'build_reviewed_at'}
DEFAULTS = (dict.fromkeys(COUNTERS, '0')
            | dict.fromkeys(('error','reason','parent_build','memory_fingerprint'), "''")
            | dict.fromkeys(('notes','interview','observations','question_plan','interview_observations','chat_samples'), "'[]'")
            | dict.fromkeys(('document','asset_captions','bank_answers','memory_context','memory_tree'), "'{}'")
            | {'phase': "'analysis'", 'origin': "'build'"})
RECORDS = {TABLE: (None, ' '.join(COLUMNS), DEFAULTS, '')}
