"""Repository operations for file RAG publication and indexing."""
from avatar.contracts.db import DbSession, StatementSpec


_QUEUE_DEPTH = StatementSpec('rag_queue_depth', """
    SELECT count(*) FILTER (WHERE status='queued') AS queued,
           count(*) FILTER (WHERE status='running') AS running
    FROM file_rag_documents WHERE status IN ('queued','running')
""")
_REFRESH_DESCRIPTION = StatementSpec('rag_refresh_descriptions', """
    UPDATE file_rag_documents SET status='queued',error='',generation=generation+1
    WHERE user_id=%s AND source=%s AND file_id=ANY(%s::text[])
""")


def rag_queue_depth(db: DbSession) -> dict[str, dict[str, int]]:
    return {'index': db.query_one(_QUEUE_DEPTH)}


def refresh_description_in(db: DbSession, user_id, attachment_ids):
    refresh_file_in(db,user_id,'profile',attachment_ids)


def refresh_file_in(db: DbSession, user_id, source, ids):
    if ids:
        db.execute(_REFRESH_DESCRIPTION, (user_id,source,ids))


_INDEXED_OWNERS = StatementSpec('rag_indexed_owners', """
    SELECT DISTINCT user_id FROM file_rag_documents
""")
_ACTIVE_INDEX = StatementSpec('rag_active_index', """
    SELECT p.* FROM file_rag_documents d
    JOIN file_rag_publications p ON (p.user_id,p.source,p.file_id,p.id) =
        (d.user_id,d.source,d.file_id,d.active_publication)
    WHERE d.user_id=%s AND d.source=%s AND d.file_id=%s AND p.revision=%s AND p.signature=%s
""")
_LEASE_STAGE = StatementSpec('rag_lease_stage', """
    INSERT INTO file_rag_gc(user_id,source,file_id,collection,record_id,delete_after)
    SELECT %s,%s,%s,%s,record_id,CURRENT_TIMESTAMP+interval '1 hour'
    FROM unnest(%s::text[]) AS wanted(record_id)
    ON CONFLICT(user_id,collection,record_id) DO UPDATE SET delete_after=excluded.delete_after
""")
_RELEASE_STAGE = StatementSpec('rag_release_stage', """
    UPDATE file_rag_gc SET delete_after=CURRENT_TIMESTAMP
    WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[])
""")
_PUBLISH_CLAIM = StatementSpec('rag_publish_claim', """
    SELECT status,generation FROM file_rag_documents
    WHERE user_id=%s AND source=%s AND file_id=%s FOR UPDATE
""")
_PUBLISH_MANIFEST = StatementSpec('rag_publish_manifest', """
    INSERT INTO file_rag_publications
        (id,user_id,source,file_id,revision,signature,collection,coverage,record_ids,manifest,
         lexical_ready,legacy,created_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,false,CURRENT_TIMESTAMP)
""")
_PUBLISH_VECTORS = StatementSpec('rag_publish_vectors', """
    INSERT INTO file_rag_vectors(user_id,publication_id,node_id,source,file_id,
        lexical_text,lexical_metadata,tokens,vector_document,vector_metadata,embedding)
    SELECT user_id,%s,record_id,source,file_id,lexical_text,lexical_metadata,tokens,
        vector_document,vector_metadata,embedding
    FROM file_rag_vector_stage
    WHERE user_id=%s AND source=%s AND file_id=%s AND collection=%s
      AND record_id=ANY(%s::text[]) AND lexical_text IS NOT NULL AND embedding IS NOT NULL
""")
_DELETE_NODES = StatementSpec('rag_delete_nodes', """
    DELETE FROM file_rag_nodes WHERE user_id=%s AND source=%s AND file_id=%s
""")
_PUBLISH_NODES = StatementSpec('rag_publish_nodes', """
    INSERT INTO file_rag_nodes(user_id,source,file_id,ordinal,collection,record_id)
    SELECT %s,%s,%s,position-1,%s,record_id
    FROM unnest(%s::text[]) WITH ORDINALITY AS wanted(record_id,position)
""")
_FINISH_PUBLICATION = StatementSpec('rag_activate_publication', """
    WITH previous AS MATERIALIZED (
        SELECT user_id,source,file_id,active_publication FROM file_rag_documents
        WHERE user_id=%s AND source=%s AND file_id=%s FOR UPDATE
    ), activated AS (
        UPDATE file_rag_documents d SET status=%s,force_rebuild=false,revision=%s,signature=%s,coverage=%s,
            collection=%s,error='',updated_at=CURRENT_TIMESTAMP,active_publication=%s,lease_until=to_timestamp(0)
        FROM previous p WHERE (d.user_id,d.source,d.file_id)=(p.user_id,p.source,p.file_id)
        RETURNING d.user_id,d.source,d.file_id,d.active_publication
    )
    DELETE FROM file_rag_vectors v USING previous p, activated a
    WHERE (v.user_id,v.publication_id,v.source,v.file_id)=(p.user_id,p.active_publication,p.source,p.file_id)
      AND (a.user_id,a.source,a.file_id)=(p.user_id,p.source,p.file_id)
      AND p.active_publication<>a.active_publication
""")
_DONE_STAGE = StatementSpec('rag_done_stage', """
    DELETE FROM file_rag_gc WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[])
""")
_DROP_STAGE = StatementSpec('rag_drop_stage', """
    DELETE FROM file_rag_vector_stage WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[])
""")
_REQUEUE = StatementSpec('rag_requeue_claim', """
    UPDATE file_rag_documents SET status='queued',error='',lease_until=to_timestamp(0)
    WHERE user_id=%s AND source=%s AND file_id=%s AND status='running' AND generation=%s
""")
_GC_READY = StatementSpec('rag_gc_ready', """
    SELECT user_id,collection,record_id FROM file_rag_gc
    WHERE delete_after<=CURRENT_TIMESTAMP ORDER BY delete_after LIMIT 512
""")
_GC_DROP_STAGE = StatementSpec('rag_gc_drop_stage', """
    WITH expired AS (
        DELETE FROM file_rag_gc WHERE user_id=%s AND collection=%s AND record_id=ANY(%s::text[])
          AND delete_after<=CURRENT_TIMESTAMP RETURNING user_id,collection,record_id
    )
    DELETE FROM file_rag_vector_stage s USING expired e
    WHERE (s.user_id,s.collection,s.record_id)=(e.user_id,e.collection,e.record_id)
""")


def indexed_owners(db: DbSession):
    return [row['user_id'] for row in db.query_all(_INDEXED_OWNERS)]


def active_index(db: DbSession, user_id, source, file_id, revision, signature):
    return db.query_one(_ACTIVE_INDEX, (user_id, source, file_id, revision, signature))


def stage_lease(db: DbSession, user_id, source, file_id, collection, record_ids):
    return db.execute(_LEASE_STAGE, (user_id, source, file_id, collection, record_ids))


def release_stage(db: DbSession, user_id, collection, record_ids):
    if record_ids:
        db.execute(_RELEASE_STAGE, (user_id, collection, record_ids))


def publish_claim(db: DbSession, user_id, source, file_id):
    return db.query_one(_PUBLISH_CLAIM, (user_id, source, file_id))


def requeue_claim(db: DbSession, user_id, source, file_id, generation):
    db.execute(_REQUEUE, (user_id, source, file_id, generation))


def publish_in(db: DbSession, *, publication, user_id, source, file_id, revision, signature, collection,
               coverage, record_ids, manifest):
    import json

    db.execute(_PUBLISH_MANIFEST, (publication,user_id,source,file_id,revision,signature,collection,
                                   coverage,json.dumps(record_ids),json.dumps(manifest,ensure_ascii=False)))
    copied = db.execute(_PUBLISH_VECTORS, (publication,user_id,source,file_id,collection,record_ids))
    if copied != len(record_ids):
        raise IncompleteIndex('待发布索引片段缺失')
    db.execute(_DELETE_NODES, (user_id,source,file_id))
    db.execute(_PUBLISH_NODES, (user_id,source,file_id,collection,record_ids))
    status = 'ready' if manifest.get('complete') is not False else 'partial'
    db.execute(_FINISH_PUBLICATION, (user_id,source,file_id,status,revision,signature,coverage,collection,publication))
    db.execute(_DONE_STAGE, (user_id,collection,record_ids))
    db.execute(_DROP_STAGE, (user_id,collection,record_ids))


class IncompleteIndex(ValueError):
    """A publication could not be committed because staged evidence was incomplete."""


def gc_ready(db: DbSession):
    return db.query_all(_GC_READY)


def gc_drop_stage(db: DbSession, user_id, collection, record_ids):
    db.execute(_GC_DROP_STAGE, (user_id, collection, record_ids))


_INDEX_INPUTS = StatementSpec('rag_index_inputs', """
    SELECT d.source,d.file_id,d.status,d.revision,d.signature,d.error,d.collection,
        ARRAY(SELECT n.record_id FROM file_rag_nodes n
              WHERE (n.user_id,n.source,n.file_id)=(d.user_id,d.source,d.file_id)
                AND d.status='ready' AND n.collection=d.collection ORDER BY n.ordinal) AS record_ids
    FROM unnest(%s::text[],%s::text[]) AS allowed(source,file_id)
    JOIN file_rag_documents d ON (d.source,d.file_id)=(allowed.source,allowed.file_id)
    WHERE d.user_id=%s
""")


def index_inputs(db: DbSession, user_id, documents):
    rows = db.query_all(_INDEX_INPUTS, (
        [row['source'] for row in documents], [row['id'] for row in documents], user_id,
    ))
    return {(row['source'], row['file_id']): row for row in rows}


_CLAIM = StatementSpec('rag_claim', """
    WITH picked AS (
        SELECT user_id,source,file_id FROM file_rag_documents
        WHERE user_id=%s AND source=%s AND file_id=%s AND status='queued'
          AND next_attempt_at<=CURRENT_TIMESTAMP
        FOR UPDATE SKIP LOCKED
    )
    UPDATE file_rag_documents d SET status=%s,error=%s,updated_at=CURRENT_TIMESTAMP,
        lease_until=CASE WHEN %s='running' THEN CURRENT_TIMESTAMP+interval '30 seconds' ELSE to_timestamp(0) END
    FROM picked p WHERE (d.user_id,d.source,d.file_id)=(p.user_id,p.source,p.file_id)
    RETURNING d.generation,d.cache_epoch
""")
_PROGRESS = StatementSpec('rag_index_progress', """
    UPDATE file_rag_documents SET error=%s,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND source=%s AND file_id=%s AND status='running' AND generation=%s
""")
_ERROR = StatementSpec('rag_index_error', """
    UPDATE file_rag_documents SET status='failed',error=%s,updated_at=CURRENT_TIMESTAMP,lease_until=to_timestamp(0)
    WHERE user_id=%s AND source=%s AND file_id=%s AND generation=%s AND status=%s
""")
_REGISTRY_REMOVE = StatementSpec('rag_remove_job', """
    DELETE FROM file_rag_documents WHERE user_id=%s AND source=%s AND file_id=%s
      AND generation=%s AND status=%s
""")
_QUEUED = StatementSpec('rag_queued_head', """
    SELECT source,file_id,user_id FROM file_rag_documents WHERE status='queued'
      AND next_attempt_at<=CURRENT_TIMESTAMP ORDER BY updated_at,file_id LIMIT 1
""")
_RECOVER = StatementSpec('rag_recover_stale', """
    UPDATE file_rag_documents SET status='queued',error='' WHERE status='stale'
""")
_RENEW = StatementSpec('rag_renew_running_leases', """
    UPDATE file_rag_documents SET lease_until=CURRENT_TIMESTAMP+interval '30 seconds'
    WHERE user_id=%s AND source=%s AND file_id=%s AND status='running' AND generation=%s
""")
_EXPIRE = StatementSpec('rag_expire_running_leases', """
    WITH expired AS (
        SELECT user_id,source,file_id FROM file_rag_documents
        WHERE status='running' AND lease_until<CURRENT_TIMESTAMP
        ORDER BY lease_until LIMIT 512 FOR UPDATE SKIP LOCKED
    )
    UPDATE file_rag_documents d SET status='failed',error='索引任务租约中断，结果未确认；不会自动重发收费请求'
    FROM expired e WHERE (d.user_id,d.source,d.file_id)=(e.user_id,e.source,e.file_id)
""")
_CANDIDATES = StatementSpec('rag_fair_candidates', """
    SELECT source,file_id,user_id FROM (
        SELECT d.source,d.file_id,d.user_id,d.updated_at,coalesce(s.last_served,to_timestamp(0)) AS served,
               row_number() OVER(PARTITION BY d.user_id ORDER BY d.updated_at,d.file_id) AS rank
        FROM file_rag_documents d LEFT JOIN rag_schedule_users s ON s.user_id=d.user_id
        WHERE d.status='queued' AND d.next_attempt_at<=CURRENT_TIMESTAMP AND NOT (d.user_id=ANY(%s::text[]))
    ) WHERE rank<=%s ORDER BY rank,served,updated_at,file_id LIMIT %s
""")
_SCHEDULE = StatementSpec('rag_note_served', """
    INSERT INTO rag_schedule_users(user_id,last_served) VALUES(%s,CURRENT_TIMESTAMP)
    ON CONFLICT(user_id) DO UPDATE SET last_served=excluded.last_served
""")
_JOB = StatementSpec('rag_current_job', """
    SELECT status,generation FROM file_rag_documents WHERE user_id=%s AND source=%s AND file_id=%s
""")
_READY_PREFLIGHT = StatementSpec('rag_query_embedding_needed', """
    SELECT 1 FROM file_rag_documents d
    JOIN unnest(%s::text[],%s::text[],%s::text[]) f(source,file_id,revision)
      ON (f.source,f.file_id,f.revision)=(d.source,d.file_id,d.revision)
    WHERE d.user_id=%s AND d.status='ready' AND d.signature=%s AND d.active_publication<>''
    LIMIT 1
""")


def claim(db: DbSession, user_id, source, file_id, status, error=''):
    return db.query_one(_CLAIM, (user_id,source,file_id,status,error,status))


def progress(db: DbSession, error, user_id, source, file_id, generation):
    db.execute(_PROGRESS, (error,user_id,source,file_id,generation))


def index_error(db: DbSession, error, user_id, source, file_id, generation, status='running'):
    db.execute(_ERROR, (error,user_id,source,file_id,generation,status))


def remove_job(db: DbSession, user_id, source, file_id, generation, status):
    db.execute(_REGISTRY_REMOVE, (user_id,source,file_id,generation,status))


def next_index(db: DbSession):
    return db.query_one(_QUEUED)


def recover(db: DbSession):
    db.execute(_RECOVER)


def renew(db: DbSession, jobs):
    db.executemany(_RENEW, jobs)
    db.execute(_EXPIRE)


def candidates(db: DbSession, blocked, workers, capacity):
    return db.query_all(_CANDIDATES, (list(blocked),workers,capacity*workers))


def note_served(db: DbSession, owner):
    db.execute(_SCHEDULE, (owner,))


def current_job(db: DbSession, user_id, source, file_id):
    return db.query_one(_JOB, (user_id,source,file_id))


def embedding_needed(db: DbSession, user_id, source_ids, file_ids, revisions, signature):
    return db.query_one(_READY_PREFLIGHT, (source_ids,file_ids,revisions,user_id,signature)) is not None


_STATUS = StatementSpec('rag_account_index_status', """
    SELECT source,file_id,status,coverage,error,updated_at FROM file_rag_documents WHERE user_id=%s
""")
_INIT_DOCUMENTS = StatementSpec('rag_init_documents', """
    INSERT INTO file_rag_documents(source,file_id,user_id,cache_epoch)
    SELECT %s,file_id,%s,coalesce((SELECT epoch FROM file_rag_epochs WHERE user_id=%s),'')
    FROM unnest(%s::text[]) AS fresh(file_id) ON CONFLICT(user_id,source,file_id) DO NOTHING
""")
_FAILED_ORIGINAL = StatementSpec('rag_mark_original_unavailable', """
    UPDATE file_rag_documents SET status='failed',error='原件缺失或大小已改变',
        lease_until=to_timestamp(0),generation=generation+1,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND source=%s AND file_id=%s
""")
_SYNC_DOCUMENTS = StatementSpec('rag_sync_documents', """
    SELECT source,file_id,status,revision,signature,collection,coverage,force_rebuild
    FROM file_rag_documents WHERE user_id=%s AND status NOT IN ('queued','running')
""")
_DELETE_ABSENT = StatementSpec('rag_delete_absent_documents', """
    DELETE FROM file_rag_documents d USING unnest(%s::text[],%s::text[]) AS gone(source,file_id)
    WHERE d.user_id=%s AND (d.source,d.file_id)=(gone.source,gone.file_id)
""")
_QUEUE_CHANGED = StatementSpec('rag_queue_changed_documents', """
    UPDATE file_rag_documents d SET status='queued',error='',generation=generation+1
    FROM unnest(%s::text[],%s::text[]) AS edited(source,file_id)
    WHERE d.user_id=%s AND (d.source,d.file_id)=(edited.source,edited.file_id)
""")
_EPOCH = StatementSpec('rag_advance_epoch', """
    INSERT INTO file_rag_epochs(user_id,epoch) VALUES(%s,%s)
    ON CONFLICT(user_id) DO UPDATE SET epoch=excluded.epoch
""")
_FORCE = StatementSpec('rag_force_rebuild_documents', """
    UPDATE file_rag_documents SET cache_epoch=%s,force_rebuild=true WHERE user_id=%s
""")
_INVALIDATE = StatementSpec('rag_invalidate_documents', """
    UPDATE file_rag_documents SET status='queued',error='',generation=generation+1 WHERE user_id=%s
""")
_UPDATING = StatementSpec('rag_has_updating_documents', """
    SELECT 1 FROM file_rag_documents WHERE user_id=%s AND status IN ('queued','running') LIMIT 1
""")


def account_status(db: DbSession, owner):
    return {(row['source'], row['file_id']): row for row in db.query_all(_STATUS, (owner,))}


def init_documents(db: DbSession, owner, source, file_ids):
    db.execute(_INIT_DOCUMENTS, (source, owner, owner, file_ids))


def original_unavailable(db: DbSession, owner, source, identifier):
    db.execute(_FAILED_ORIGINAL, (owner,source,identifier))


def sync_documents(db: DbSession, owner):
    return db.query_all(_SYNC_DOCUMENTS, (owner,))


def sync_changed(db: DbSession, owner, absent, changed):
    for statement, records in ((_DELETE_ABSENT, absent), (_QUEUE_CHANGED, changed)):
        if records:
            sources, file_ids = map(list, zip(*records, strict=True))
            db.execute(statement, (sources,file_ids,owner))


def invalidate_documents(db: DbSession, owner, *, epoch=None):
    if epoch is not None:
        db.execute(_EPOCH, (owner,epoch))
        db.execute(_FORCE, (epoch,owner))
    db.execute(_INVALIDATE, (owner,))


def has_updating_documents(db: DbSession, owner):
    return db.query_one(_UPDATING, (owner,)) is not None


_DROP_FILE_RAG = (
    StatementSpec('rag_drop_file_documents', """
        DELETE FROM file_rag_documents WHERE user_id=%s AND source=%s AND file_id=ANY(%s::text[])
    """),
    StatementSpec('rag_drop_file_stage', """
        DELETE FROM file_rag_vector_stage WHERE user_id=%s AND source=%s AND file_id=ANY(%s::text[])
    """),
    StatementSpec('rag_drop_file_gc', """
        DELETE FROM file_rag_gc WHERE user_id=%s AND source=%s AND file_id=ANY(%s::text[])
    """),
)


def register_file_in(db: DbSession, user_id, source, file_id):
    init_documents(db,user_id,source,[file_id])


def drop_files_in(db: DbSession, user_id, source, ids):
    if ids:
        for statement in _DROP_FILE_RAG:
            db.execute(statement, (user_id,source,ids))
