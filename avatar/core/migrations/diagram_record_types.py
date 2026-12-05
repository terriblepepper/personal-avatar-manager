"""Typed diagram records and their compatibility projection."""

MIGRATION = 'user-data-conversation-diagrams-v16'
TABLE = 'conversation_diagrams'
COLUMNS = {f'diagram_{name}': name for name in
           'id conversation_id cache_key source svg png blocked height created_at updated_at promoted_id expires_at'.split()}
FIELDS = dict.fromkeys(COLUMNS, 'text') | {'diagram_png': 'bytea', 'diagram_blocked': 'bigint', 'diagram_height': 'bigint'}
NULLABLE = {'diagram_promoted_id', 'diagram_expires_at'}
RECORDS = {TABLE: (None, ' '.join(COLUMNS), {'blocked': '0'}, '')}
