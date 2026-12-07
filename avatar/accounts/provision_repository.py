"""Account-owned provisioning queue and account metadata used during registration."""
from avatar.contracts.db import StatementSpec


_DUE = StatementSpec('account.provision.due', """
    SELECT j.id,j.user_id,j.submission_id,j.updated_at
    FROM account_provision_jobs j
    WHERE j.user_id IS NOT NULL AND j.status IN ('queued','waiting')
      AND (j.status='queued' OR j.next_attempt_at<=%s)
      AND NOT EXISTS (
          SELECT 1 FROM account_provision_jobs active
          WHERE active.user_id=j.user_id AND active.status='running'
      )
      AND (%s::timestamptz IS NULL OR (j.updated_at,j.id)>(%s,%s))
    ORDER BY j.updated_at,j.id LIMIT 32
""")
_CLAIM = StatementSpec('account.provision.claim', """
    WITH selected AS (
        SELECT j.id FROM account_provision_jobs j
        WHERE j.user_id=%s AND j.id=%s
          AND j.status IN ('queued','waiting') AND (j.status='queued' OR j.next_attempt_at<=%s)
          AND NOT EXISTS (
              SELECT 1 FROM account_provision_jobs active
              WHERE active.user_id=j.user_id AND active.status='running'
          )
        FOR UPDATE OF j SKIP LOCKED
    )
    UPDATE account_provision_jobs j
    SET status='running',attempts=j.attempts+1,updated_at=now()
    FROM selected WHERE j.user_id=%s AND j.id=selected.id
    RETURNING j.id AS job_id,j.attempts,j.registration_phase
""")
_LOCK = StatementSpec('account.provision.lock_owner', """
    SELECT id FROM users WHERE id=%s FOR UPDATE SKIP LOCKED
""")
_RECOVER = StatementSpec('account.provision.recover', """
    UPDATE account_provision_jobs SET status='queued',updated_at=now() WHERE status='running'
""")
_FENCE = StatementSpec('account.provision.enforce_running_claim', """
    SELECT id FROM account_provision_jobs
    WHERE user_id=%s AND id=%s AND status='running' AND attempts=%s
    FOR UPDATE
""")
_TRANSITION = StatementSpec('account.provision.transition', """
    UPDATE account_provision_jobs
    SET status=%s,registration_phase=%s,error=%s,
        next_attempt_at=COALESCE(%s,next_attempt_at),updated_at=now()
    WHERE user_id=%s AND id=%s AND status='running' AND attempts=%s
""")
_ACCOUNT_STATUS = StatementSpec('account.provision.status', 'SELECT account_status FROM users WHERE id=%s FOR NO KEY UPDATE')
_IDENTITY_ACTOR = StatementSpec('account.find_audit_actor', 'SELECT id FROM users WHERE username=%s OR id=%s')
_OIDC_IDENTITIES = StatementSpec('account.endpoint.identities', """
    SELECT user_id,username,subject,issuer FROM account_oidc_identities WHERE user_id=ANY(%s::text[])
""")
_OIDC_LINKS = StatementSpec('account.endpoint.identity_links', """
    SELECT user_id,jsonb_agg(jsonb_build_array(issuer,subject,username)
        ORDER BY issuer,subject,username)::text AS linked_identities
    FROM account_oidc_links WHERE user_id=ANY(%s::text[]) GROUP BY user_id
""")

_REGISTERED_OIDC = StatementSpec('account.endpoint.registered_oidc_owner', """
    SELECT user_id FROM account_oidc_identities WHERE issuer=%s AND subject=%s
    UNION SELECT user_id FROM account_oidc_links WHERE issuer=%s AND subject=%s
""")
_CURRENT_OIDC = StatementSpec('account.endpoint.has_oidc_binding', """
    SELECT 1 FROM account_oidc_identities i JOIN users u ON u.id=i.user_id
    WHERE i.user_id=%s AND i.issuer=%s AND NOT u.is_root AND i.subject<>'' AND i.username<>''
    UNION ALL SELECT 1 FROM account_oidc_links
    WHERE user_id=%s AND issuer=%s AND subject<>'' AND username<>'' LIMIT 1
""")


class AccountProvisionRepository:
    @staticmethod
    def due(db, timestamp, after=None):
        stamp, identifier = after or (None, '')
        return db.query_all(_DUE, (timestamp, stamp, stamp, identifier))

    @staticmethod
    def lock_owner(db, user_id):
        return db.query_one(_LOCK, (user_id,)) is not None

    @staticmethod
    def claim(db, user_id, job_id, timestamp):
        return db.query_one(_CLAIM, (user_id, job_id, timestamp, user_id))

    @staticmethod
    def recover(db):
        db.execute(_RECOVER)

    @staticmethod
    def fence(db, job):
        return db.query_one(_FENCE, (job['user_id'], job['job_id'], job['attempts'])) is not None

    @staticmethod
    def transition(db, job, status, phase, error='', next_attempt=None):
        return db.execute(_TRANSITION, (status, phase, error, next_attempt,
                                       job['user_id'], job['job_id'], job['attempts']))

    @staticmethod
    def account_status(db, user_id):
        row = db.query_one(_ACCOUNT_STATUS, (user_id,))
        return row['account_status'] if row else None

    @staticmethod
    def audit_actor_id(db, actor):
        matches = db.query_all(_IDENTITY_ACTOR, (actor, actor))
        return matches[0]['id'] if len(matches) == 1 else None

    @staticmethod
    def oidc_topology(db, owners):
        identities = {row['user_id']: row for row in db.query_all(_OIDC_IDENTITIES, (owners,))}
        links = {row['user_id']: row['linked_identities'] for row in db.query_all(_OIDC_LINKS, (owners,))}
        return identities, links

    @staticmethod
    def registration_matches(db, user_id, metadata):
        claim = metadata.get('keycloakIssuer'), metadata.get('keycloakSubject')
        rows = db.query_all(_REGISTERED_OIDC, claim * 2)
        return len(rows) == 1 and rows[0]['user_id'] == user_id

    @staticmethod
    def has_oidc_binding(db, user_id, issuer):
        return db.query_one(_CURRENT_OIDC, (user_id, issuer, user_id, issuer)) is not None
