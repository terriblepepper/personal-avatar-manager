"""Typed profile review records in the account partitions."""

MIGRATION = 'user-data-profile-submissions-v14'
TABLE = 'profile_submissions'
COLUMNS = {f'submission_{name}': name for name in
           'id last_modified_at snapshot status reason reviewer submitted_at reviewed_at acs_input acs_document reuse_signed_acs'.split()}
FIELDS = dict.fromkeys(COLUMNS, 'text') | {'submission_reuse_signed_acs': 'integer'}
NULLABLE = {'submission_reviewer', 'submission_reviewed_at', 'submission_reuse_signed_acs'}
DEFAULTS = {'reason': "''", 'acs_input': "'{}'", 'acs_document': "'{}'"}
RECORDS = {TABLE: (None, ' '.join(COLUMNS), DEFAULTS, '')}
