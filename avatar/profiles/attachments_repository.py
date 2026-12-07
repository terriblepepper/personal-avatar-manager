"""Remove explicit references to the owner's deleted materials."""
from avatar.contracts.db import StatementSpec


_EDIT = tuple(StatementSpec(f'prune_attachment_refs_{table}', f"""UPDATE {table} SET {column}=jsonb_set(
    {column}::jsonb,'{{attachments}}',coalesce((
        SELECT jsonb_agg(item ORDER BY position)
        FROM jsonb_array_elements({column}::jsonb->'attachments') WITH ORDINALITY AS refs(item, position)
        WHERE NOT (item->>'id'=ANY(%s::text[]))), '[]'::jsonb))::text
    WHERE user_id=%s AND EXISTS (
        SELECT FROM jsonb_array_elements({column}::jsonb->'attachments') AS refs(item)
        WHERE item->>'id'=ANY(%s::text[]))""") for table, column in (
    ('profiles', 'draft'), ('profile_submissions', 'snapshot'), ('avatars', 'profile'),
))


def remove_attachment_references(db, owner, attachment_ids):
    ids = list(attachment_ids)
    if ids:
        for statement in _EDIT:
            db.execute(statement, (ids, owner, ids))


def count_uploads(db, user_id, action, batch):
    statement = StatementSpec('upload_batch_event_count', """SELECT count(*) AS total FROM audit_events
        WHERE user_id=%s AND upload_batch_id=%s AND action=%s""")
    return db.query_one(statement, (user_id, batch, action))['total']
