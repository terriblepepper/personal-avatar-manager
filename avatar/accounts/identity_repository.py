"""Narrow identity projections consumed by personal endpoint registration."""
from avatar.contracts.db import StatementSpec


_BINDINGS = StatementSpec('account.entity_oidc_bindings', """SELECT u.id,
    coalesce(i.issuer,l.issuer) AS issuer,coalesce(i.subject,l.subject) AS subject,
    coalesce(i.username,l.username) AS username
    FROM users u LEFT JOIN account_oidc_identities i ON i.user_id=u.id AND i.issuer=%s AND NOT u.is_root
    LEFT JOIN account_oidc_links l ON l.user_id=u.id AND l.issuer=%s
    WHERE u.id=ANY(%s::text[])""")
_SUBJECT_OWNERS = StatementSpec('account.entity_oidc_subject_owner', """SELECT user_id FROM account_oidc_identities
    WHERE issuer=%s AND subject=%s UNION SELECT user_id FROM account_oidc_links WHERE issuer=%s AND subject=%s
    LIMIT 2""")


def entity_bindings(db, user_ids, issuer):
    return db.query_all(_BINDINGS, (issuer, issuer, list(user_ids)))


def owns_subject(db, user_id, issuer, subject):
    rows = db.query_all(_SUBJECT_OWNERS, (issuer, subject, issuer, subject))
    return len(rows) == 1 and rows[0]['user_id'] == user_id
