"""PostgreSQL lexical staging and publication-scoped FTS."""
import json

from avatar.contracts.db import AccountScope, StatementSpec
from avatar.rag.access import read_scope
from avatar.rag.stores.tokenization import tokens


_STAGE = StatementSpec('rag_stage_lexical', """
    INSERT INTO file_rag_vector_stage(user_id,collection,record_id,source,file_id,lexical_text,lexical_metadata,tokens)
    SELECT %s,%s,record_id,source,file_id,text,metadata,tokens
    FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[],%s::text[],%s::text[])
        AS staged(record_id,source,file_id,text,metadata,tokens)
    ON CONFLICT(user_id,collection,record_id) DO UPDATE SET
      lexical_text=excluded.lexical_text,lexical_metadata=excluded.lexical_metadata,
      tokens=excluded.tokens,version=file_rag_vector_stage.version+1
""")
_CONTAINS = StatementSpec('rag_stage_lexical_contains', """
    SELECT count(*) AS found FROM file_rag_vector_stage
    WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[]) AND lexical_text IS NOT NULL
""")
_SEARCH = StatementSpec('rag_lexical_search', """
    SELECT v.node_id AS id,v.lexical_text AS text,v.lexical_metadata,
        -ts_rank_cd(v.tsv,to_tsquery('simple',%s)) AS lexical_score
    FROM file_rag_vectors v
    JOIN file_rag_publications p ON (p.user_id,p.id)=(v.user_id,v.publication_id)
    JOIN file_rag_documents d ON (d.user_id,d.source,d.file_id)=(p.user_id,p.source,p.file_id)
    WHERE v.user_id=%s AND p.collection=%s AND v.node_id=ANY(%s::text[])
      AND (p.source,p.file_id)=(v.source,v.file_id) AND d.active_publication=p.id
      AND p.lexical_ready AND v.tsv @@ to_tsquery('simple',%s)
    ORDER BY lexical_score,v.node_id LIMIT %s
""")


class LexicalStore:
    def __init__(self,database):
        self.database=database

    def stage(self,user_id,collection,records):
        with self.database.write(AccountScope(user_id)) as db:
            self.stage_in(db,user_id,collection,records)

    @staticmethod
    def stage_in(db,user_id,collection,records):
        ids,metadata,texts=records
        sources, files, content, serialized, terms = [], [], [], [], []
        for _,meta,text in zip(ids,metadata,texts,strict=True):
            sources.append(meta['source'])
            files.append(meta['file_id'])
            content.append(text)
            serialized.append(json.dumps(meta,ensure_ascii=False))
            terms.append(' '.join(tokens(meta.get('filename','')+' '+meta.get('section','')+' '+text)))
        return db.execute(_STAGE, (user_id,collection,ids,sources,files,content,serialized,terms))

    def contains(self,user_id,collection,identifiers):
        if not identifiers:
            return False
        with self.database.read(read_scope()) as db:
            return db.query_one(_CONTAINS, (user_id,collection,list(identifiers)))['found']==len(set(identifiers))

    def search(self,user_id,collection,allowed_ids,queries,limit=36):
        if not allowed_ids:
            return []
        found = {}
        with self.database.read(read_scope()) as db:
            for query in queries:
                terms = ' | '.join(dict.fromkeys(tokens(query)[:64]))
                if not terms:
                    continue
                rows = db.query_all(_SEARCH, (terms,user_id,collection,list(allowed_ids),terms,max(1,min(limit,128))))
                for row in rows:
                    row['metadata'] = json.loads(row.pop('lexical_metadata'))
                    found.setdefault(row['id'],row)
        return sorted(found.values(),key=lambda row:(row['lexical_score'],row['id']))[:limit]
