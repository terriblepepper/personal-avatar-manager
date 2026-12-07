"""Account-scoped directory counts and searchable material pages."""
from avatar.contracts.db import StatementSpec
from avatar.files.repository import wire_row


_PATH = "coalesce(nullif(a.relative_path,''),a.filename)"
_CHILDREN = """FROM material_folders WHERE user_id=%s AND starts_with(path,%s) AND path<>%s
    AND strpos(substr(path,%s),'/')=0"""
_CHILD_COUNT = StatementSpec('library_child_folder_count', 'SELECT count(*) AS total ' + _CHILDREN)
_CHILD_PAGE = StatementSpec('library_child_folders', f"""SELECT d.path,d.caption,count(a.id) AS count,
    coalesce(sum(a.size),0) AS size
    FROM (SELECT path,caption {_CHILDREN} ORDER BY path LIMIT %s OFFSET %s) d
    LEFT JOIN attachments a ON a.user_id=%s AND starts_with({_PATH},d.path||'/')
    GROUP BY d.path,d.caption ORDER BY d.path""")
_SCOPE = 'FROM attachments a WHERE a.user_id=%s'
_TREE = _SCOPE + f' AND starts_with({_PATH},%s)'
_SEARCH = _SCOPE + f""" AND strpos(avatar_file_search_key(concat_ws(' ',{_PATH},a.caption,
    coalesce(a.animation_metadata::jsonb->>'title',''),(
        SELECT string_agg(tag,' ' ORDER BY ord) FROM jsonb_array_elements_text(
            CASE WHEN jsonb_typeof(a.animation_metadata::jsonb->'tags')='array'
                THEN a.animation_metadata::jsonb->'tags' ELSE '[]'::jsonb END
        ) WITH ORDINALITY tags(tag,ord)
    ))),avatar_file_search_key(%s))>0"""
_FILTERS = {
    'search': _SEARCH,
    'recursive': _TREE,
    'direct': _TREE + f" AND strpos(substr({_PATH},%s),'/')=0",
}
_COUNT = {scope: StatementSpec(f'library_{scope}_file_count', 'SELECT count(*) AS total ' + clause)
          for scope, clause in _FILTERS.items()}
_ROWS = {scope: StatementSpec(f'library_{scope}_files', f"""SELECT a.id,a.filename,a.relative_path,a.sha256,
    a.content_type,a.animation_metadata,a.size,a.caption AS description,a.created_at,'profile' AS source,EXISTS(
        SELECT FROM chat_files f WHERE f.user_id=%s AND f.conversation_id=%s AND f.sha256=a.sha256
          AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP)) AS already_referenced {clause}
    ORDER BY a.created_at DESC,a.id LIMIT %s OFFSET %s""") for scope, clause in _FILTERS.items()}


def folder_page(db, owner, folder, prefix, offset, limit):
    args = (owner, prefix, folder, len(prefix) + 1)
    count = db.query_one(_CHILD_COUNT, args)['total']
    rows = db.query_all(_CHILD_PAGE, (*args, limit, offset, owner)) if offset < count else []
    return count, rows


def attachment_page(db, owner, chat_owner, conversation, search, recursive, prefix, offset, limit):
    if search:
        scope, values = 'search', (owner, search)
    elif recursive:
        scope, values = 'recursive', (owner, prefix)
    else:
        scope, values = 'direct', (owner, prefix, len(prefix) + 1)
    count = db.query_one(_COUNT[scope], values)['total']
    rows = db.query_all(_ROWS[scope], (chat_owner, conversation, *values, limit, offset)) if limit and offset < count else []
    return count, [wire_row(row) for row in rows]
