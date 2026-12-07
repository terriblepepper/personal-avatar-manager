"""Batch read only the exact storage keys granted by the peer task repository."""
from avatar.contracts.db import StatementSpec

_LINKED_FILES = StatementSpec('peer_files.linked_metadata', """
    SELECT f.id,f.user_id,f.conversation_id,f.filename,f.content_type,f.size,f.sha256,
           f.animation_metadata,f.created_at,f.expires_at,f.origin,
           (SELECT a.id FROM attachments a
            WHERE a.user_id=%s AND (a.id=f.promoted_id OR (f.sha256<>'' AND a.sha256=f.sha256))
            ORDER BY (a.id IS NOT DISTINCT FROM f.promoted_id) DESC,a.created_at,a.id LIMIT 1) AS promoted_id
    FROM unnest(%s::text[],%s::text[]) AS grant_key(user_id,id)
    JOIN chat_files f ON f.user_id=grant_key.user_id AND f.id=grant_key.id
    ORDER BY f.created_at,f.id
""")


def linked_files(db, viewer, keys):
    if not keys:
        return {}
    owners, identifiers = (list(column) for column in zip(*sorted(keys)))
    return {(row['user_id'],row['id']): row for row in db.query_all(_LINKED_FILES, (viewer,owners,identifiers))}
