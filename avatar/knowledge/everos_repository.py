"""Isolated PostgreSQL queue, archive and published search for the EverOS bridge."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import math
import re
from time import time_ns

from psycopg.types.json import Jsonb

from avatar.contracts.db import StatementSpec


_EPOCH = datetime.fromtimestamp(0, UTC)
_VECTOR_FIELDS = ('kind,record_id,entry_id,md_path,content_sha256,group_name,title,summary,'
                  'content,tokens,metadata,embedding,subject_embedding')
_PUBLIC_FIELDS = 'kind,record_id,entry_id,md_path,content_sha256,group_name,title,summary,content,tokens,metadata'
_SCOPE = 'user_id=%s AND owner_hash=%s AND index_signature=%s AND project_id=%s'
_ARCHIVE_SCOPE = 'user_id=%s AND owner_hash=%s AND index_signature=%s'


@dataclass(frozen=True, slots=True)
class EverOSScope:
    user_id: str
    index_signature: str
    owner_hash: str = field(init=False)

    def __post_init__(self):
        if not self.user_id or not re.fullmatch(r'[a-f0-9]{24}', self.index_signature):
            raise ValueError('Invalid EverOS storage scope')
        object.__setattr__(self, 'owner_hash', sha256(self.user_id.encode()).hexdigest())

    def params(self, project):
        return self.user_id, self.owner_hash, self.index_signature, project


def _archive_params(scope):
    return scope.user_id, scope.owner_hash, scope.index_signature


def _archive_table(table):
    if not re.fullmatch(r'[a-z][a-z0-9_]{0,62}', table):
        raise ValueError('Invalid archive table')


def _stamp(value=None):
    if value in ('', None):
        return None
    if isinstance(value, datetime):
        return value
    result = datetime.fromisoformat(value)
    return result if result.tzinfo else result.replace(tzinfo=UTC)


_QUEUE_UPSERT = StatementSpec('everos_queue_upsert', """
    WITH mark AS (
        SELECT coalesce(max(lsn),0) AS lsn FROM everos_queue
        WHERE user_id=%s AND owner_hash=%s AND index_signature=%s
    ), incoming AS (
        SELECT item,ordinality FROM jsonb_array_elements(%s::jsonb) WITH ORDINALITY AS x(item,ordinality)
    )
    INSERT INTO everos_queue(user_id,owner_hash,index_signature,project_id,md_path,kind,change_type,
                             lsn,mtime,status,first_seen_at,last_changed_at,lease_until,updated_at)
    SELECT %s,%s,%s,%s,item->>'md_path',item->>'kind',item->>'change_type',mark.lsn+ordinality,
           (item->>'mtime')::double precision,'pending',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,%s,CURRENT_TIMESTAMP
    FROM incoming CROSS JOIN mark
    ON CONFLICT(user_id,owner_hash,index_signature,project_id,md_path) DO UPDATE SET
      kind=excluded.kind,change_type=excluded.change_type,lsn=excluded.lsn,mtime=excluded.mtime,
      status='pending',retryable=NULL,retry_count=0,error='',last_changed_at=excluded.last_changed_at,
      last_attempt_at=NULL,lease_until=excluded.lease_until,updated_at=excluded.updated_at
    WHERE everos_queue.mtime IS DISTINCT FROM excluded.mtime
       OR everos_queue.change_type IS DISTINCT FROM excluded.change_type
""")


def queue_upsert(db, scope, project, rows):
    if not rows:
        return 0
    entries = {row['md_path']: {'md_path': row['md_path'], 'kind': row['kind'],
               'change_type': row.get('change_type', 'modified'), 'mtime': float(row.get('mtime', 0))}
               for row in rows}
    return db.execute(_QUEUE_UPSERT, (*_archive_params(scope), Jsonb(list(entries.values())), *scope.params(project), _EPOCH))


def queue_sync(db, scope, project, rows, *, resume=False):
    changed = queue_upsert(db, scope, project, rows)
    read = StatementSpec('everos_queue_missing', f"""
        SELECT md_path,kind FROM everos_queue
        WHERE {_SCOPE} AND change_type!='deleted' AND NOT (md_path=ANY(%s::text[]))
    """)
    missing = db.query_all(read, (*scope.params(project), [row['md_path'] for row in rows]))
    changed += queue_upsert(db, scope, project, [{**row, 'mtime': 0, 'change_type': 'deleted'} for row in missing])
    reset = StatementSpec('everos_queue_retry', f"""
        UPDATE everos_queue SET status='pending',error='',lease_until=%s,updated_at=CURRENT_TIMESTAMP
        WHERE {_SCOPE} AND status='failed' AND retryable
    """)
    db.execute(reset, (_EPOCH, *scope.params(project)))
    if resume:
        reset_stopped = StatementSpec('everos_queue_resume', f"""
            UPDATE everos_queue SET status='pending',lease_until=%s
            WHERE {_SCOPE} AND status='processing'
        """)
        db.execute(reset_stopped, (_EPOCH, *scope.params(project)))
    return changed


_QUEUE_IMPORT = StatementSpec('everos_queue_import', """
    INSERT INTO everos_queue(user_id,owner_hash,index_signature,project_id,md_path,kind,change_type,
        lsn,mtime,status,retryable,retry_count,error,first_seen_at,last_changed_at,last_attempt_at,lease_until,updated_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
    ON CONFLICT(user_id,owner_hash,index_signature,project_id,md_path) DO UPDATE SET
      kind=excluded.kind,change_type=excluded.change_type,lsn=excluded.lsn,mtime=excluded.mtime,
      status=excluded.status,retryable=excluded.retryable,retry_count=excluded.retry_count,
      error=excluded.error,first_seen_at=excluded.first_seen_at,last_changed_at=excluded.last_changed_at,
      last_attempt_at=excluded.last_attempt_at,lease_until=excluded.lease_until,updated_at=excluded.updated_at
""")


def import_queue_rows(db, scope, project, rows):
    values = []
    for row in rows:
        status = row.get('status', 'pending')
        if status == 'processing':
            status = 'pending'
        if status not in ('pending', 'done', 'failed'):
            raise ValueError('Invalid EverOS queue status')
        values.append((*scope.params(project), row['md_path'], row['kind'], row.get('change_type', 'modified'),
                       int(row.get('lsn', 0)), float(row['mtime']), status, row.get('retryable'),
                       int(row.get('retry_count', 0)), str(row.get('error', ''))[:1000],
                       _stamp(row.get('first_seen_at')), _stamp(row.get('last_changed_at')),
                       _stamp(row.get('last_attempt_at')), _EPOCH))
    return db.executemany(_QUEUE_IMPORT, values)


_QUEUE_CLAIM = StatementSpec('everos_queue_claim', f"""
    WITH picked AS (
        SELECT user_id,owner_hash,index_signature,project_id,md_path FROM everos_queue
        WHERE {_SCOPE} AND (status='pending' OR (status='processing' AND lease_until<CURRENT_TIMESTAMP))
        ORDER BY lsn,md_path LIMIT %s FOR UPDATE SKIP LOCKED
    )
    UPDATE everos_queue q SET status='processing',last_attempt_at=CURRENT_TIMESTAMP,
        lease_until=CURRENT_TIMESTAMP + interval '5 minutes',updated_at=CURRENT_TIMESTAMP
    FROM picked p WHERE (q.user_id,q.owner_hash,q.index_signature,q.project_id,q.md_path)
                        =(p.user_id,p.owner_hash,p.index_signature,p.project_id,p.md_path)
    RETURNING q.md_path,q.kind,q.change_type,q.retry_count,q.mtime
""")


def queue_claim(db, scope, project, limit=50):
    return db.query_all(_QUEUE_CLAIM, (*scope.params(project), max(1,min(int(limit),500))))


_QUEUE_COMPLETE = StatementSpec('everos_queue_complete', f"""
    UPDATE everos_queue SET status=%s,retryable=%s,retry_count=%s,error=%s,lease_until=%s,
        updated_at=CURRENT_TIMESTAMP WHERE {_SCOPE} AND md_path=%s
""")


def queue_complete(db, scope, project, rows):
    db.executemany(_QUEUE_COMPLETE, [
        (row.get('status', 'done'), row.get('retryable'), int(row.get('retry_count', 0)),
         str(row.get('error', ''))[:1000], _EPOCH, *scope.params(project), row['md_path'])
        for row in rows
    ])


def _embedding(value):
    if value is None:
        return None
    result = [float(item) for item in value]
    if not result or any(not math.isfinite(item) for item in result):
        raise ValueError('Invalid EverOS vector')
    return result


def _record_values(record):
    return (record['kind'], record['record_id'], record.get('entry_id', ''), record.get('md_path', ''),
            record.get('content_sha256', ''), record.get('group', ''), record.get('title', ''),
            record.get('summary', ''), record['content'], record.get('tokens', ''),
            Jsonb(record.get('metadata', {})), _embedding(record.get('embedding')),
            _embedding(record.get('subject_embedding')))


_ARCHIVE_ROWS = StatementSpec('everos_archive_rows', """
    INSERT INTO everos_archive_rows(user_id,owner_hash,index_signature,source_table,source_row_id,row_data,source_schema,digest)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT(user_id,owner_hash,index_signature,source_table,source_row_id) DO UPDATE SET
      row_data=excluded.row_data,source_schema=excluded.source_schema,digest=excluded.digest
""")


def archive_rows(db, scope, table, rows, source_schema=''):
    import json

    _archive_table(table)
    values = []
    for row in rows:
        value = row.get('row_data', {})
        digest = row.get('digest') or sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        values.append((*_archive_params(scope), table, str(row['source_row_id']), Jsonb(value), source_schema, digest))
    return db.executemany(_ARCHIVE_ROWS, values)


_ARCHIVE_BLOB = StatementSpec('everos_archive_blob', """
    INSERT INTO everos_archive_blobs(user_id,owner_hash,index_signature,kind,record_id,media_type,payload,digest)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT(user_id,owner_hash,index_signature,kind,record_id) DO UPDATE SET
      media_type=excluded.media_type,payload=excluded.payload,digest=excluded.digest
""")
_LOAD_BLOB = StatementSpec('everos_load_blob', f"""
    SELECT media_type,payload,digest FROM everos_archive_blobs WHERE {_ARCHIVE_SCOPE} AND kind=%s AND record_id=%s
""")


def archive_blob(db, scope, kind, record_id, payload, media_type='application/octet-stream'):
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError('Archive payload must be bytes')
    raw = bytes(payload)
    db.execute(_ARCHIVE_BLOB, (*_archive_params(scope), kind, record_id, media_type, raw, sha256(raw).hexdigest()))
    return len(raw)


def load_blob(db, scope, kind, record_id):
    row = db.query_one(_LOAD_BLOB, (*_archive_params(scope), kind, record_id))
    if row is None:
        return None
    payload = bytes(row['payload'])
    if sha256(payload).hexdigest() != row['digest']:
        raise ValueError('Archive blob digest mismatch')
    return {**row, 'payload': payload}


def archive_source(db, scope, table, source_schema, source_count, digest):
    _archive_table(table)
    db.execute(_ARCHIVE_ROWS, (*_archive_params(scope), table, '__source__',
                              Jsonb({'source_count': int(source_count), 'digest': digest}), source_schema, digest))


_HAS_EPISODES = StatementSpec('everos_has_episodes', f"""
    SELECT EXISTS (
      SELECT 1 FROM everos_vectors WHERE {_SCOPE}
      AND kind='episode' AND (cardinality(embedding)>0 OR cardinality(subject_embedding)>0)
    ) AS found
""")


def has_episode_vectors(db, scope, project):
    return db.query_one(_HAS_EPISODES, scope.params(project))['found']


def existing_vectors(db, scope, project, md_path=None, *, include_embeddings=True):
    selected = _VECTOR_FIELDS if include_embeddings else _PUBLIC_FIELDS
    suffix = '' if md_path is None else ' AND md_path=%s'
    spec = StatementSpec('everos_existing_vectors', f"""
        SELECT {selected} FROM everos_vectors WHERE {_SCOPE}{suffix}
        ORDER BY md_path,record_id
    """)
    return db.query_all(spec, (*scope.params(project), md_path) if suffix else scope.params(project))


_COPY_VECTORS = StatementSpec('everos_copy_vectors', f"""
    INSERT INTO everos_vectors(user_id,owner_hash,index_signature,project_id,{_VECTOR_FIELDS},updated_at)
    SELECT user_id,owner_hash,index_signature,%s,{_VECTOR_FIELDS},CURRENT_TIMESTAMP
    FROM everos_vectors WHERE {_SCOPE}
    ON CONFLICT(user_id,owner_hash,index_signature,project_id,record_id) DO UPDATE SET
      kind=excluded.kind,entry_id=excluded.entry_id,md_path=excluded.md_path,content_sha256=excluded.content_sha256,
      group_name=excluded.group_name,title=excluded.title,summary=excluded.summary,content=excluded.content,
      tokens=excluded.tokens,metadata=excluded.metadata,embedding=excluded.embedding,
      subject_embedding=excluded.subject_embedding,updated_at=excluded.updated_at
""")
_DELETE_FILE = StatementSpec('everos_delete_file', f'DELETE FROM everos_vectors WHERE {_SCOPE} AND md_path=%s')
_INSERT_VECTORS = StatementSpec('everos_insert_vectors', f"""
    INSERT INTO everos_vectors(user_id,owner_hash,index_signature,project_id,{_VECTOR_FIELDS},updated_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::real[],%s::real[],CURRENT_TIMESTAMP)
""")


def copy_vectors(db, scope, source, target):
    return db.execute(_COPY_VECTORS, (target, *scope.params(source)))


def upsert_file_vectors(db, scope, project, md_path, records):
    db.execute(_DELETE_FILE, (*scope.params(project), md_path))
    return db.executemany(_INSERT_VECTORS, [(*scope.params(project), *_record_values(record)) for record in records])


def delete_file_vectors(db, scope, project, md_path):
    return db.execute(_DELETE_FILE, (*scope.params(project), md_path))


def _generation(value):
    if not re.fullmatch(r'[a-f0-9]{32}', value):
        raise ValueError('Invalid vector generation')


_DELETE_STAGE = StatementSpec('everos_clear_stage', f'DELETE FROM everos_vector_stage WHERE {_SCOPE}')
_DELETE_VECTORS = StatementSpec('everos_delete_vectors', f'DELETE FROM everos_vectors WHERE {_SCOPE}')
_WRITE_STAGE = StatementSpec('everos_write_stage', f"""
    INSERT INTO everos_vector_stage(user_id,owner_hash,index_signature,project_id,generation,{_VECTOR_FIELDS})
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::real[],%s::real[])
""")


def vector_begin(db, scope, project, generation):
    _generation(generation)
    db.execute(_DELETE_STAGE, scope.params(project))


def vector_chunk(db, scope, project, generation, records):
    _generation(generation)
    return db.executemany(_WRITE_STAGE, [
        (*scope.params(project), generation, *_record_values(record)) for record in records
    ])


def _commit(db, scope, project, generation, md_path=None):
    _generation(generation)
    params = scope.params(project)
    publish_file = md_path is not None
    delete = _DELETE_FILE if publish_file else _DELETE_VECTORS
    db.execute(delete, (*params, md_path) if publish_file else params)
    suffix = ' AND md_path=%s' if publish_file else ''
    statement = StatementSpec('everos_publish_stage', f"""
        INSERT INTO everos_vectors(user_id,owner_hash,index_signature,project_id,{_VECTOR_FIELDS},updated_at)
        SELECT user_id,owner_hash,index_signature,project_id,{_VECTOR_FIELDS},CURRENT_TIMESTAMP
        FROM everos_vector_stage WHERE {_SCOPE} AND generation=%s{suffix}
    """)
    copied = db.execute(statement, (*params, generation, md_path) if publish_file else (*params, generation))
    db.execute(_DELETE_STAGE, params)
    return copied


def vector_commit_file(db, scope, project, generation, md_path):
    return _commit(db, scope, project, generation, md_path)


def vector_commit(db, scope, project, generation):
    return _commit(db, scope, project, generation)


def replace_vectors(db, scope, project, records):
    generation = time_ns().to_bytes(16,'big').hex()[-32:]
    vector_begin(db, scope, project, generation)
    for start in range(0, len(records), 32):
        vector_chunk(db, scope, project, generation, records[start:start+32])
    return vector_commit(db, scope, project, generation)


def _query_terms(query, query_tokens):
    if not query_tokens:
        query_tokens = re.findall(r'[a-z0-9_]+|[\u4e00-\u9fff]', str(query).casefold())
    unique = dict.fromkeys(term.casefold() for term in query_tokens if isinstance(term, str))
    terms = [term for term in unique if re.fullmatch(r'[a-z0-9_\u4e00-\u9fff]{1,64}', term)]
    return ' | '.join(terms[:64])


def search_vectors(db, scope, project, query, method='keyword', embedding=None, limit=6, include_profile=False, query_tokens=None):
    if method not in ('keyword', 'hybrid', 'vector'):
        raise ValueError('Invalid EverOS search method')
    limit = max(1, min(int(limit), 50))
    terms = _query_terms(query, query_tokens)
    condition = _SCOPE if include_profile else _SCOPE + " AND kind!='user_profile'"
    keyword = []
    vector = []
    if terms and method != 'vector':
        statement = StatementSpec('everos_keyword_search', f"""
            SELECT {_PUBLIC_FIELDS}, ts_rank_cd(tsv, to_tsquery('simple', %s)) AS score
            FROM everos_vectors WHERE {condition} AND tsv @@ to_tsquery('simple', %s)
            ORDER BY score DESC,record_id LIMIT %s
        """)
        keyword = db.query_all(statement, (terms, *scope.params(project), terms, limit))
    if embedding is not None and method != 'keyword':
        statement = StatementSpec('everos_dense_search', f"""
            SELECT {_PUBLIC_FIELDS}, ranks.score
            FROM everos_vectors v
            CROSS JOIN (SELECT %s::real[] AS vector) query
            CROSS JOIN LATERAL (
                SELECT max(scores.score) AS score
                FROM (VALUES (v.embedding), (v.subject_embedding)) candidate(vector)
                CROSS JOIN LATERAL (
                    SELECT COALESCE(sum(a::double precision * b) / NULLIF(sqrt(
                        sum(a::double precision * a) * sum(b::double precision * b)),0),0) AS score
                    FROM unnest(candidate.vector, query.vector) parts(a,b)
                ) scores
                WHERE cardinality(candidate.vector)=cardinality(query.vector)
            ) ranks
            WHERE {condition} AND ranks.score>=0
            ORDER BY ranks.score DESC,record_id LIMIT %s
        """)
        vector = db.query_all(statement, (_embedding(embedding), *scope.params(project), limit))
    if method != 'hybrid':
        return [_public_row(row) for row in (keyword if method == 'keyword' else vector)]
    scores = {}
    for rows in (keyword, vector):
        for rank, row in enumerate(rows, 1):
            score, _ = scores.get(row['record_id'], (0.0, None))
            scores[row['record_id']] = (score + 1/(60+rank), row)
    ranked = sorted(scores.values(), key=lambda entry: (-entry[0], entry[1]['record_id']))[:limit]
    return [_public_row({**row, 'score': score}) for score, row in ranked]


def _public_row(row):
    return {**row, 'metadata': row.get('metadata') or {}}


_PROFILE = StatementSpec('everos_profile', f"""
    SELECT {_PUBLIC_FIELDS},updated_at FROM everos_vectors WHERE {_SCOPE} AND kind='user_profile'
    ORDER BY updated_at DESC,record_id LIMIT 1
""")


def get_profile(db, scope, project):
    row = db.query_one(_PROFILE, scope.params(project))
    if row is not None:
        return _public_row({**row, 'updated_at': row['updated_at'].astimezone(UTC).isoformat()})


_PROJECTS = StatementSpec('everos_owner_projects', """
    SELECT project_id FROM everos_queue WHERE user_id=%s AND owner_hash=%s
    UNION SELECT project_id FROM everos_vectors WHERE user_id=%s AND owner_hash=%s
    UNION SELECT project_id FROM everos_vector_stage WHERE user_id=%s AND owner_hash=%s
""")
_DELETE_PROJECT = tuple(
    StatementSpec(f'everos_delete_project_{table}', f'DELETE FROM {table} WHERE user_id=%s AND owner_hash=%s AND project_id=%s')
    for table in ('everos_queue', 'everos_vectors', 'everos_vector_stage')
)


def project_keys(db, user_id, owner_hash):
    return {row['project_id'] for row in db.query_all(_PROJECTS, (user_id, owner_hash) * 3)}


def delete_project(db, user_id, owner_hash, project):
    for statement in _DELETE_PROJECT:
        db.execute(statement, (user_id, owner_hash, project))
