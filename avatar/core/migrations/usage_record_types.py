"""Typed model-usage fields in account and system partitions."""

MIGRATION = 'user-data-model-usage-v10'
TABLE = 'model_calls'
FIELDS = {
    'usage_row_id': 'bigint', 'usage_provider': 'text', 'usage_model': 'text',
    'usage_document': 'text', 'usage_purpose': 'text', 'usage_caller_id': 'text',
    'usage_conversation_id': 'text',
}
LAYOUT = 'usage_row_id usage_provider usage_model usage_document created_at usage_purpose usage_caller_id usage_conversation_id'
NULLABLE = frozenset(('usage_caller_id', 'usage_conversation_id'))
COLUMN_NAMES = {
    'usage_row_id': 'id', 'usage_provider': 'provider', 'usage_model': 'model',
    'usage_document': 'usage', 'usage_purpose': 'purpose', 'usage_caller_id': 'caller_id',
    'usage_conversation_id': 'conversation_id', 'created_at': 'created_at',
}
RECORDS = {TABLE: (None, LAYOUT, {}, '')}
