"""Retention and immediate access checks for anonymous visitor conversations."""
import time
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from avatar.contracts.db import ServiceScope
from avatar.protocols.repository import PersonalTaskRepository


def guest_cutoff():
    return (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()


def expired_guest(row):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    return bool(row['is_guest'] and (row['deadline'] is None or row['deadline'] <= time.time())
                and row['sent_at'] is not None and row['sent_at'] < cutoff)


def expire_guests(database, memory, batch_size):
    cutoff = guest_cutoff()
    current = time.time()
    stale = memory.expired_guest_conversations(cutoff, current, batch_size)
    for row in stale:
        try:
            memory.remove(row['id'], owner=row['user_id'], guest_expired_before=cutoff)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
    with database.write(ServiceScope('Prune expired anonymous visitor tasks')) as db:
        old_requests = datetime.now(timezone.utc) - timedelta(days=7)
        PersonalTaskRepository.prune_guests(db, cutoff, current, old_requests, batch_size)
