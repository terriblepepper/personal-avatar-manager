"""Stage document chunks and rank only current authorized publications."""
from collections import Counter, defaultdict
from contextlib import nullcontext
import hashlib
import json

from psycopg.types.json import Jsonb

from avatar.contracts.db import AccountScope, StatementSpec
from avatar.rag.access import read_scope
from avatar.files.formats import TYPES
from avatar.rag.stores.tokenization import tokens


_STAGE_DIMENSION = StatementSpec('rag_stage_dimension', """
    SELECT cardinality(embedding) AS dimension FROM file_rag_vector_stage
    WHERE user_id=%s AND collection=%s AND embedding IS NOT NULL LIMIT 1
""")
_STAGE_VECTORS = StatementSpec('rag_stage_vectors', """
    INSERT INTO file_rag_vector_stage
        (user_id,collection,record_id,source,file_id,vector_document,vector_metadata,embedding)
    SELECT %s,%s,node_id,source,file_id,document,metadata,embedding
    FROM jsonb_to_recordset(%s::jsonb) AS v(
        node_id text,source text,file_id text,document text,metadata jsonb,embedding real[]
    )
    ON CONFLICT(user_id,collection,record_id) DO UPDATE SET
        vector_document=excluded.vector_document,vector_metadata=excluded.vector_metadata,
        embedding=excluded.embedding,version=file_rag_vector_stage.version+1
    WHERE file_rag_vector_stage.embedding IS NULL
""")
_STAGE_DELETE = StatementSpec('rag_stage_delete_vectors', """
    DELETE FROM file_rag_vector_stage
    WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[])
""")
_STAGE_CONTAINS = StatementSpec('rag_stage_contains_vectors', """
    SELECT count(*) AS found FROM file_rag_vector_stage
    WHERE user_id=%s AND collection=%s AND embedding IS NOT NULL AND record_id=ANY(%s::text[])
""")
_COMPLETE = StatementSpec('rag_complete_publications', """
    SELECT n.source,n.file_id
    FROM file_rag_nodes n JOIN file_rag_documents d USING (user_id,source,file_id)
    LEFT JOIN file_rag_vectors v ON v.user_id=n.user_id AND v.publication_id=d.active_publication
        AND v.node_id=n.record_id AND v.source=n.source AND v.file_id=n.file_id
    WHERE n.user_id=%s AND d.status='ready' AND d.collection<>''
    GROUP BY n.source,n.file_id
    HAVING min(n.ordinal)=0 AND max(n.ordinal)=count(*)-1 AND
        bool_and(n.collection=d.collection AND v.embedding IS NOT NULL AND v.lexical_text IS NOT NULL)
""")
_PUBLISHED = """
    FROM file_rag_vectors v
    JOIN file_rag_publications p ON (p.user_id,p.id)=(v.user_id,v.publication_id)
    JOIN file_rag_documents d ON (d.user_id,d.source,d.file_id)=(p.user_id,p.source,p.file_id)
    WHERE v.user_id=%s AND p.collection=%s AND v.node_id=ANY(%s::text[])
      AND (p.source,p.file_id)=(v.source,v.file_id) AND d.active_publication=p.id
      AND d.status IN ('ready','partial') AND p.lexical_ready
"""
_METADATA = "coalesce(v.vector_metadata,v.lexical_metadata::jsonb)"
_TEXT = "coalesce(v.vector_document,v.lexical_text)"


def _metadata_filter(plan):
    clauses, params = [], []
    if plan.file_ids:
        clauses.append('v.file_id=ANY(%s::text[])')
        params.append(plan.file_ids)
    if plan.source:
        clauses.append('v.source=%s')
        params.append(plan.source)
    for key in ('filename', 'section'):
        value = getattr(plan, key)
        if value:
            clauses.append(f"strpos(lower({_METADATA}->>'{key}'),lower(%s))>0")
            params.append(value)
    if plan.file_type:
        allowed = [ext[1:] for ext, mime in TYPES.items()
                   if plan.file_type in (ext[1:], mime.partition('/')[0])]
        clauses.append(f"lower(regexp_replace({_METADATA}->>'filename','^.*[.]',''))=ANY(%s::text[])")
        params.append(allowed)
    page = f"nullif(({_METADATA}->>'page')::integer,0)"
    if plan.page_start:
        clauses.append(page + '>=%s')
        params.append(plan.page_start)
    if plan.page_end:
        clauses.append(page + '<=%s')
        params.append(plan.page_end)
    return ''.join(' AND ' + clause for clause in clauses), params


class PostgresFiles:
    def __init__(self, database):
        self.database = database

    def close(self):
        return None

    @staticmethod
    def pack(source,file_id,filename,rows,vectors,coverage):
        identifiers=[];metadata=[]
        for ordinal,(row,vector) in enumerate(zip(rows,vectors,strict=True)):
            meta={'source':source,'file_id':file_id,'filename':filename,'ordinal':ordinal,
                  'page':row.get('page') or 0,'section':row.get('section',''),'parent':row.get('parent',str(ordinal)),
                  'context':row.get('context',row['text']),'parent_text':row.get('parent_text',row['text']),
                  'modality':row['modality'],'coverage':coverage}
            identifier=hashlib.sha256(json.dumps([row['text'],meta,vector],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
            identifiers.append(identifier);metadata.append({**meta,'record_id':identifier})
        return identifiers,metadata,[row['text'] for row in rows]

    def write(self, user_id, name, records, vectors):
        ids, metadata, documents = records
        if not ids:
            return
        dimension = len(vectors[0])
        if not dimension or any(len(vector) != dimension for vector in vectors):
            raise ValueError('Inconsistent embedding dimension')
        values = [
            {'node_id': key, 'document': text, 'source': meta['source'], 'file_id': meta['file_id'],
             'metadata': meta, 'embedding': list(map(float, vector))}
            for key, meta, text, vector in zip(ids, metadata, documents, vectors, strict=True)
        ]
        with self.database.write(AccountScope(user_id)) as db:
            previous = db.query_one(_STAGE_DIMENSION, (user_id, name))
            if previous is not None and previous['dimension'] != dimension:
                raise ValueError('Embedding dimension differs from existing collection')
            db.execute(_STAGE_VECTORS, (user_id, name, Jsonb(values)))

    @staticmethod
    def delete_in(db, user_id, name, ids):
        if ids:
            db.execute(_STAGE_DELETE, (user_id, name, ids))

    @staticmethod
    def complete_publications(db, owner):
        return {(row['source'], row['file_id']) for row in db.query_all(_COMPLETE, (owner,))}

    def contains(self, user_id, name, ids, connection=None):
        if not name or not ids:
            return False
        with (nullcontext(connection) if connection is not None else self.database.read(read_scope())) as db:
            found = db.query_one(_STAGE_CONTAINS, (user_id, name, list(ids)))['found']
        return found == len(set(ids))

    def search(self, user_id, name, identifiers, queries, vectors, plan, limit=12, *, connection=None):
        if not identifiers:
            return []
        with (nullcontext(connection) if connection is not None else self.database.read(read_scope())) as db:
            return self.search_in(db, user_id, name, identifiers, queries, vectors, plan, limit)

    @staticmethod
    def search_in(db, user_id, name, identifiers, queries, vectors, plan, limit):
        metadata_sql, metadata_params = _metadata_filter(plan)
        base = (user_id, name, list(identifiers), *metadata_params)
        rank_sets = []
        for query in queries:
            terms = ' | '.join(dict.fromkeys(tokens(query)[:64]))
            if not terms:
                continue
            lexical = StatementSpec('rag_rank_passages', f"""
                SELECT v.node_id AS id,v.publication_id,{_TEXT} AS text,{_METADATA} AS metadata,
                    ts_rank_cd(v.tsv,to_tsquery('simple',%s)) AS score
                {_PUBLISHED}{metadata_sql} AND v.tsv @@ to_tsquery('simple',%s)
                ORDER BY score DESC,v.node_id LIMIT 36
            """)
            rank_sets.append(db.query_all(lexical, (terms, *base, terms)))
        by_metadata = _PUBLISHED.replace('    WHERE', """
    CROSS JOIN (SELECT %s::real[] AS vector) query
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(a::double precision * b) / NULLIF(sqrt(
            sum(a::double precision * a) * sum(b::double precision * b)),0),0) AS score
        FROM unnest(v.embedding, query.vector) parts(a,b)
    ) ranks
    WHERE""", 1)
        dense = StatementSpec('rag_rank_vectors', f"""
            SELECT v.node_id AS id,v.publication_id,{_TEXT} AS text,{_METADATA} AS metadata,ranks.score
            {by_metadata}{metadata_sql} AND cardinality(v.embedding)=cardinality(query.vector)
            ORDER BY ranks.score DESC,v.node_id LIMIT 36
        """)
        for vector in vectors:
            rank_sets.append(db.query_all(dense, (list(vector), *base)))
        allowed, scores = {}, defaultdict(float)
        for rank in rank_sets:
            for position,row in enumerate(rank, 1):
                allowed[row['id']] = row
                scores[row['id']] += 1/(60+position)
        if not scores:
            return []
        parents = {(row['publication_id'], row['metadata']['parent']) for row in allowed.values()}
        grouped = StatementSpec('rag_rank_parent_sizes', f"""
            SELECT v.publication_id,{_METADATA}->>'parent' AS parent,count(*) AS count
            {_PUBLISHED}{metadata_sql}
            AND (v.publication_id,{_METADATA}->>'parent') IN (SELECT * FROM unnest(%s::text[],%s::text[]))
            GROUP BY v.publication_id,{_METADATA}->>'parent'
        """)
        publications, parent_ids = map(list, zip(*parents, strict=True))
        sizes = {(item['publication_id'], item['parent']): item['count']
                 for item in db.query_all(grouped, (*base, publications, parent_ids))}
        hits = Counter((row['publication_id'],row['metadata']['parent']) for row in allowed.values())
        chosen, seen_parents, seen = [], set(), set()
        for identifier in sorted(scores, key=scores.get, reverse=True):
            row = allowed[identifier]
            metadata = row['metadata']
            parent = (row['publication_id'], metadata['parent'])
            if parent in seen_parents:
                continue
            seen_parents.add(parent)
            # 同一父块多数子块命中时提升为父块，否则扩展到相邻子块上下文。
            size = sizes.get(parent, 1)
            source = 'parent_text' if size>1 and hits[parent]/size>=.6 else 'context'
            text = metadata[source]
            identity = (metadata['file_id'], text)
            if identity in seen:
                continue
            seen.add(identity)
            chosen.append({'text':text,'metadata':{**metadata,'chunk':metadata['ordinal'],
                'score': scores[identifier], 'matched_text':row['text'],'retrieval':'postgres_fts_rrf'}})
            if len(chosen)>=limit:
                break
        return chosen
