"""Native personal identity queue and atomic certificate projections."""
import json

from avatar.contracts.db import StatementSpec
from avatar.core.db import dump
from avatar.profiles.provision_repository import avatar_projection


_ACTIVE = StatementSpec('profile.active_identity_job', """SELECT * FROM avatar_identity_jobs
    WHERE user_id=%s AND status IN ('queued','running','waiting')""")
_READ = StatementSpec('profile.read_identity_job', 'SELECT * FROM avatar_identity_jobs WHERE id=%s')
_LOCK = StatementSpec('profile.lock_identity_job', _READ.sql + ' FOR UPDATE')
_ENQUEUE = StatementSpec('profile.enqueue_identity_job', """INSERT INTO avatar_identity_jobs
    (id,user_id,actor,action,expected_aic,status,created_at,updated_at,remote_aic)
    VALUES (%s,%s,%s,%s,%s,'queued',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,%s)
    ON CONFLICT DO NOTHING RETURNING *""")
_DUE_RENEWALS = StatementSpec('profile.expiring_certificates', """SELECT a.user_id,a.aic,a.cert_id AS fingerprint
    FROM avatars a
    WHERE a.identity_status='active' AND a.account_status='active' AND a.aic NOT LIKE 'DEMO-%%'
      AND a.cert_expires_at<=CURRENT_TIMESTAMP+interval '1 day' AND a.cert_id IS NOT NULL
      AND NOT EXISTS (SELECT FROM avatar_identity_jobs j WHERE j.user_id=a.user_id
          AND (j.status IN ('queued','waiting','running') OR (j.action='renew' AND j.status='failed'
            AND j.expected_aic=a.aic AND j.updated_at>=a.updated_at)))
    ORDER BY a.cert_expires_at,a.user_id LIMIT 100 FOR UPDATE OF a SKIP LOCKED""")
_REFRESH = StatementSpec('profile.refresh_identity_job', """UPDATE avatar_identity_jobs
    SET status='queued',next_attempt_at=to_timestamp(0),updated_at=CURRENT_TIMESTAMP
    WHERE id=%s AND user_id=%s AND status='waiting'""")
_CLAIM = StatementSpec('profile.claim_identity_job', """WITH candidate AS MATERIALIZED (
    SELECT id,user_id,status AS prior_status FROM avatar_identity_jobs
    WHERE status='queued' OR (status='waiting' AND next_attempt_at<=CURRENT_TIMESTAMP)
    ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
)
UPDATE avatar_identity_jobs j SET status='running',attempts=j.attempts+1,updated_at=CURRENT_TIMESTAMP
FROM candidate WHERE j.id=candidate.id AND j.user_id=candidate.user_id RETURNING j.*,candidate.prior_status""")
_RESTORE = StatementSpec('profile.restore_unstarted_identity_job', """UPDATE avatar_identity_jobs
    SET status=%s,attempts=attempts-1,updated_at=CURRENT_TIMESTAMP
    WHERE id=%s AND user_id=%s AND status='running' AND attempts=%s""")
_FAIL = StatementSpec('profile.fail_identity_job', """UPDATE avatar_identity_jobs
    SET status=%s,error=%s,next_attempt_at=to_timestamp(%s),updated_at=CURRENT_TIMESTAMP
    WHERE id=%s AND user_id=%s AND status='running' AND attempts=%s""")
_COMPLETE = StatementSpec('profile.complete_identity_job', """UPDATE avatar_identity_jobs
    SET status='done',error='',updated_at=CURRENT_TIMESTAMP
    WHERE id=%s AND user_id=%s AND status='running' AND attempts=%s""")
_RECOVER_REGISTRATION = StatementSpec('profile.recover_identity_registration', """UPDATE avatar_identity_jobs
    SET status='queued' WHERE status='running' AND action<>'renew'""")
_RECOVER_RENEWAL = StatementSpec('profile.recover_interrupted_renewal', """UPDATE avatar_identity_jobs
    SET status='failed', error='续期被中断，请先使用 wit status 核对证书代次，再决定是否重试'
    WHERE status='running' AND action='renew'""")
_UNREGISTERING = StatementSpec('profile.mark_identity_unregistering', """UPDATE avatars
    SET identity_status='unregistering',is_published=false,version=version+1 WHERE user_id=%s""")
_REPLACE_IDENTITY = StatementSpec('profile.replace_identity', """UPDATE avatars SET aic=%s,certificate=%s,acs_document=%s,
    identity_status=%s,account_status=%s,avatar_name=%s,public_summary_json=%s::jsonb,acs_version=%s,
    environment=%s,is_published=%s,cert_id=%s,cert_expires_at=%s,cert_mode=%s,
    version=version+1,updated_at=CURRENT_TIMESTAMP WHERE user_id=%s""")


def verify_public_account_status(connection):
    valid, = connection.execute("""
        SELECT EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid='avatars'::regclass AND confrelid='users'::regclass
              AND conname='avatars_account_status_fkey' AND contype='f'
              AND convalidated AND NOT condeferrable AND confupdtype='c' AND confdeltype='c'
              AND conkey=ARRAY[
                  (SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='user_id'),
                  (SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='account_status')
              ]
              AND confkey=ARRAY[
                  (SELECT attnum FROM pg_attribute WHERE attrelid=confrelid AND attname='id'),
                  (SELECT attnum FROM pg_attribute WHERE attrelid=confrelid AND attname='account_status')
              ]
        )
    """).fetchone()
    if not valid:
        raise RuntimeError('Avatar account status projection is missing. Run avatar.runtime.schema')


class IdentityRepository:
    @staticmethod
    def active(db, user_id):
        return db.query_one(_ACTIVE, (user_id,))

    @staticmethod
    def job(db, identifier, *, lock=False):
        return db.query_one(_LOCK if lock else _READ, (identifier,))

    @staticmethod
    def enqueue(db, identifier, user_id, actor, action, expected_aic, remote_aic):
        return db.query_one(_ENQUEUE, (identifier, user_id, actor, action, expected_aic, remote_aic or ''))

    @staticmethod
    def mark_unregistering(db, user_id):
        db.execute(_UNREGISTERING, (user_id,))

    @staticmethod
    def due_renewals(db):
        return db.query_all(_DUE_RENEWALS)

    @staticmethod
    def refresh(db, job):
        db.execute(_REFRESH, (job['id'], job['user_id']))

    @staticmethod
    def claim(db):
        return db.query_one(_CLAIM)

    @staticmethod
    def restore(db, job):
        return db.execute(_RESTORE, (job['prior_status'], job['id'], job['user_id'], job['attempts']))

    @staticmethod
    def fail(db, job, status, error, next_attempt_at):
        return db.execute(_FAIL, (status, error, next_attempt_at, job['id'], job['user_id'], job['attempts']))

    @staticmethod
    def complete(db, job):
        return db.execute(_COMPLETE, (job['id'], job['user_id'], job['attempts']))

    @staticmethod
    def recover(db):
        db.execute(_RECOVER_REGISTRATION)
        db.execute(_RECOVER_RENEWAL)

    @staticmethod
    def replace_avatar(db, row, aic, certificate, document, status):
        projection = list(avatar_projection(aic, row['account_status'], json.loads(row['profile']), document, certificate))
        if status != 'active':
            projection[5] = False
        db.execute(_REPLACE_IDENTITY, (aic, dump(certificate), dump(document), status, *projection, row['user_id']))


PREVIOUS_IDENTITIES = StatementSpec('conversation_previous_identities', """
    WITH RECURSIVE previous(old_aic) AS (
        SELECT old_aic FROM avatar_identity_changes WHERE user_id=%s AND new_aic=%s
        UNION SELECT c.old_aic FROM avatar_identity_changes c JOIN previous p ON c.new_aic=p.old_aic
        WHERE c.user_id=%s
    ) SELECT old_aic FROM previous
""")


def previous_aics(db, owner, target):
    return [row['old_aic'] for row in db.query_all(PREVIOUS_IDENTITIES, (owner, target, owner))]
