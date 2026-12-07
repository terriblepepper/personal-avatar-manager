"""Bounded account traversal for service-side EverOS cleanup."""
from avatar.contracts.db import StatementSpec


_PAGE = StatementSpec('everos_owner_page', """
    SELECT id, owner_hash FROM users WHERE id>%s ORDER BY id LIMIT %s
""")


def owner_page(db, after_id, limit):
    return db.query_all(_PAGE, (after_id, limit))
