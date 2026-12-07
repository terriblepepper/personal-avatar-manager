"""Owner-scoped active Soul provenance."""
from avatar.contracts.db import StatementSpec


_APPROVED_SOUL = StatementSpec('soul.active_approved_id', """SELECT b.id FROM active_souls a
    JOIN soul_builds b ON b.user_id=a.user_id AND b.id=a.build_id AND b.status='approved'
    WHERE a.user_id=%s""")


def approved_soul_id(db, user_id):
    row = db.query_one(_APPROVED_SOUL, (user_id,))
    return row['id'] if row else None
