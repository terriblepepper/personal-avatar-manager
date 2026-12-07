"""Deduplicated account notification for a completed upload."""
from avatar.contracts.db import StatementSpec


_NOTIFY = StatementSpec('completed_upload_notification', """INSERT INTO agent_notifications
    (user_id,kind,title,content,created_at,dedupe_key,category,target_page)
    VALUES(%s,'upload',%s,%s,CURRENT_TIMESTAMP,%s,'notification',%s)
    ON CONFLICT(user_id,dedupe_key) DO NOTHING""")


def notify_upload(db, user_id, title, content, dedupe, page):
    db.execute(_NOTIFY, (user_id, title, content, dedupe, page))
