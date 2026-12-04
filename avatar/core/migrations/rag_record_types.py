"""Partition layouts for published file search records."""

from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX

MIGRATION = 'user-data-rag-search-v9'
LEXICAL = 'rag_lexical_records'
VECTORS = 'rag_vector_records'
FIELDS = {'rag_text': 'text', 'rag_lexical_metadata': 'text', 'rag_tokens': 'text',
          'rag_vector_metadata': 'jsonb', 'rag_embedding': 'real[]'}
VECTOR_CHECK = """array_ndims(rag_embedding)=1 AND cardinality(rag_embedding)>0
    AND array_position(rag_embedding,NULL) IS NULL
    AND NOT rag_embedding && ARRAY['NaN','Infinity','-Infinity']::real[]"""
RECORDS = {
    LEXICAL: (None, 'collection record_id file_id source rag_text rag_lexical_metadata rag_tokens', {}, ''),
    VECTORS: (None, 'collection record_id rag_text rag_vector_metadata rag_embedding', {}, VECTOR_CHECK),
}
COLUMN_NAMES = {
    LEXICAL: {'rag_text': 'text', 'rag_lexical_metadata': 'metadata', 'rag_tokens': 'tokens'},
    VECTORS: {'rag_text': 'document', 'rag_vector_metadata': 'metadata', 'rag_embedding': 'embedding'},
}
WRITE_VIEWS = frozenset(WRITE_VIEW_PREFIX + kind for kind in RECORDS)
