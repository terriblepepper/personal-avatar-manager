"""File-owned visibility and original metadata for RAG snapshots."""
from avatar.contracts.db import StatementSpec


def rag_profile_documents(db, owner_id, granted_ids, requested_ids, include_private, revisions_only, public_cutoff=None):
    fields = 'id,user_id,filename,size,sha256,relative_path,caption' if revisions_only else '*'
    statement = StatementSpec('rag_profile_files', f"""
        SELECT {fields} FROM attachments
        WHERE user_id=%s AND (%s OR (visibility='public' AND saved_at IS NOT NULL))
          AND (%s::text[] IS NULL OR id=ANY(%s::text[]))
          AND (%s::text[] IS NULL OR id=ANY(%s::text[]) OR (
              visibility='public' AND saved_at IS NOT NULL
              AND greatest(created_at,saved_at,updated_at)<=%s::timestamptz
          ))
    """)
    return db.query_all(statement, (owner_id, include_private, requested_ids, requested_ids,
                                    granted_ids, granted_ids, public_cutoff))


def rag_selected_chat_documents(db, parent, identifiers, owners, revisions_only):
    fields = 'f.id,f.user_id,f.conversation_id,f.filename,f.size,f.sha256,f.description' if revisions_only else 'f.*'
    statement = StatementSpec('rag_chat_files', f"""
        SELECT {fields} FROM unnest(%s::text[],%s::text[]) AS wanted(id,owner)
        JOIN chat_files f ON (f.user_id,f.id)=(wanted.owner,wanted.id)
        WHERE f.conversation_id=%s AND f.referenced AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP)
    """)
    return db.query_all(statement, (identifiers, owners, parent))


_LIVE = StatementSpec('rag_live_originals', """
    WITH wanted(owner,source,id,sha,public_only,conversation_id) AS
        (SELECT * FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[],%s::boolean[],%s::text[]))
    SELECT w.owner,w.source,w.id,a.size,w.conversation_id
    FROM wanted w JOIN attachments a ON (a.user_id,a.id)=(w.owner,w.id)
    WHERE w.source='profile' AND a.sha256=w.sha
      AND (NOT w.public_only OR (a.visibility='public' AND a.saved_at IS NOT NULL))
    UNION ALL
    SELECT w.owner,w.source,w.id,f.size,f.conversation_id
    FROM wanted w JOIN chat_files f ON (f.user_id,f.id)=(w.owner,w.id)
    WHERE w.source='chat' AND f.sha256=w.sha AND f.referenced AND f.conversation_id=w.conversation_id
      AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP)
""")


def rag_live_originals(db, columns):
    return db.query_all(_LIVE, columns)


_PROFILE_FILE = StatementSpec('rag_profile_file', """
    SELECT * FROM attachments WHERE user_id=%s AND id=%s
""")
_CHAT_FILE = StatementSpec('rag_chat_file', """
    SELECT * FROM chat_files WHERE user_id=%s AND id=%s AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
""")


def rag_index_file(db, source, owner_id, identifier):
    return db.query_one(_PROFILE_FILE if source == 'profile' else _CHAT_FILE, (owner_id, identifier))


_PROFILE_ORIGINALS = StatementSpec('rag_profile_originals', """
    SELECT id,user_id,filename,sha256,caption,relative_path,size,NULL AS conversation
    FROM attachments WHERE user_id=%s
""")
_CHAT_ORIGINALS = StatementSpec('rag_chat_originals', """
    SELECT id,user_id,filename,sha256,description,referenced,size,conversation_id AS conversation
    FROM chat_files WHERE user_id=%s AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
""")


def rag_index_originals(db, user_id, source, *, referenced_only=False):
    query = _PROFILE_ORIGINALS if source == 'profile' else _CHAT_ORIGINALS
    rows = db.query_all(query, (user_id,))
    return [row for row in rows if source == 'profile' or not referenced_only or row['referenced']]


_SOURCE_ATTACHMENT = StatementSpec('soul_lock_attachment_source', """
    SELECT 1 FROM attachments WHERE user_id=%s AND id=%s AND sha256=%s FOR SHARE
""")


def lock_source_attachment(db,user_id,identifier,checksum):
    return db.query_one(_SOURCE_ATTACHMENT,(user_id,identifier,checksum)) is not None
