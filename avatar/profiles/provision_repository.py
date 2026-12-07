"""Persist personal registration outcomes without moving stable account ownership."""
import json
from datetime import datetime, timedelta, timezone

from avatar.accounts.provision_repository import AccountProvisionRepository
from avatar.contracts.db import ServiceScope, StatementSpec, UnitOfWork
from avatar.contracts.ports import ConversationIdentityPort
from avatar.contracts.profile_fields import public_profile
from avatar.contracts.registration import RegistrationFailure, RegistrationPending
from avatar.core.db import dump


_ELIGIBLE = StatementSpec('profile.provision.eligible_submissions', """
    SELECT s.id FROM unnest(%s::text[],%s::text[]) AS requested(owner,id)
    JOIN profile_submissions s ON (s.user_id,s.id)=(requested.owner,requested.id)
    WHERE s.status='approved' AND NOT EXISTS (
        SELECT 1 FROM avatar_identity_jobs j
        WHERE j.user_id=s.user_id AND j.status IN ('queued','running','waiting')
    )
""")
_APPROVED = StatementSpec('profile.provision.approved_submission', """
    SELECT s.* FROM profile_submissions s
    WHERE s.user_id=%s AND s.id=%s AND s.status='approved' AND NOT EXISTS (
        SELECT 1 FROM avatar_identity_jobs j
        WHERE j.user_id=s.user_id AND j.status IN ('queued','running','waiting')
    )
""")
_LOAD = StatementSpec('profile.provision.previous_avatar', 'SELECT * FROM avatars WHERE user_id=%s')
_DRAIN = StatementSpec('profile.identity.begin_retirement', """
    UPDATE avatars SET identity_status='unregistering',is_published=FALSE,version=version+1
    WHERE user_id=%s AND aic=%s AND identity_status IN ('active','unregistering')
""")
_RETIRE = StatementSpec('profile.identity.retire', """
    UPDATE avatars
    SET identity_status='retired', certificate='{}', acs_document='{}', updated_at=now(),
        is_published=FALSE,cert_id=NULL,cert_expires_at=NULL,cert_mode=NULL,version=version+1
    WHERE user_id=%s AND aic=%s AND identity_status='unregistering'
""")
_PUBLISH = StatementSpec('profile.provision.publish', """
    INSERT INTO avatars AS previous (
        user_id,aic,certificate,profile,last_modified_at,created_at,updated_at,
        acs_input,acs_document,identity_status,account_status,avatar_name,public_summary_json,
        acs_version,environment,is_published,cert_id,cert_expires_at,cert_mode
    )
    VALUES (%s,%s,%s,%s,%s,now(),now(),%s,%s,'active',%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (user_id) DO UPDATE SET
        aic=excluded.aic,identity_status='active',certificate=excluded.certificate,
        profile=excluded.profile,last_modified_at=excluded.last_modified_at,
        updated_at=excluded.updated_at,acs_input=excluded.acs_input,acs_document=excluded.acs_document,
        account_status=excluded.account_status,avatar_name=excluded.avatar_name,
        public_summary_json=excluded.public_summary_json,acs_version=excluded.acs_version,
        environment=excluded.environment,is_published=excluded.is_published,
        cert_id=excluded.cert_id,cert_expires_at=excluded.cert_expires_at,cert_mode=excluded.cert_mode,
        version=previous.version+1
    WHERE previous.aic=%s
""")
_DRAFT_ACTIVE = StatementSpec('profile.provision.activate_draft', """
    UPDATE profiles SET status='active',reason='',
        draft=jsonb_set(draft::jsonb,'{avatar_name}',to_jsonb(%s::text))::text,updated_at=now()
    WHERE user_id=%s AND last_modified_at=%s AND status='creating'
""")
_DRAFT_WAIT = StatementSpec('profile.provision.mark_draft_waiting', """
    UPDATE profiles SET reason=%s
    WHERE user_id=%s AND status='creating' AND last_modified_at=%s
""")
_DRAFT_FAIL = StatementSpec('profile.provision.mark_draft_failed', """
    UPDATE profiles SET status=%s,reason=%s,updated_at=now()
    WHERE user_id=%s AND last_modified_at=%s AND status='creating'
""")
_IDENTITY_CHANGE = StatementSpec('profile.identity.record_change', """
    INSERT INTO avatar_identity_changes(old_aic,new_aic,user_id,created_at) VALUES (%s,%s,%s,now())
""")
_AUDIT = StatementSpec('profile.audit.insert', """
    INSERT INTO audit_events(user_id,actor,action,detail,created_at,actor_id,upload_batch_id)
    VALUES (%s,%s,%s,%s,now(),%s,%s)
""")
_ENDPOINTS = StatementSpec('profile.identity.active_endpoints', """
    SELECT a.user_id,a.aic,p.port FROM avatars a
    LEFT JOIN avatar_entity_ports p ON p.user_id=a.user_id
    WHERE a.account_status='active' AND a.identity_status='active' AND a.aic NOT LIKE 'DEMO-%%'
    ORDER BY a.user_id
""")
_RESERVED_PORT = StatementSpec('profile.identity.reserved_port',
                               'SELECT port FROM avatar_entity_ports WHERE user_id=%s')
_AVAILABLE_PORT = StatementSpec('profile.identity.available_port', '''
    SELECT available.port FROM generate_series(%s::integer,%s::integer) AS available(port)
    WHERE NOT EXISTS (SELECT 1 FROM avatar_entity_ports p WHERE p.port=available.port)
    ORDER BY available.port LIMIT 1
''')
_IDENTITY_STATUS = StatementSpec('profile.identity.status', 'SELECT identity_status FROM avatars WHERE user_id=%s')


def audit_profile_event(db, user_id, actor, action, detail='', *, actor_id=None):
    if actor_id is None and actor not in ('system', 'keycloak', 'demo-recovery', 'verified-platform'):
        actor_id = AccountProvisionRepository.audit_actor_id(db, actor)
    batch_id = None
    if detail and action in ('上传资料附件', '上传知识库素材'):
        try:
            item = json.loads(detail)
        except (TypeError, ValueError):
            item = None
        if isinstance(item, dict) and isinstance(item.get('upload_batch_id'), str):
            batch_id = item['upload_batch_id']
    db.execute(_AUDIT, (user_id or '__system__', actor, action, detail, actor_id, batch_id))


def record_identity_change(db, user_id, old_aic, new_aic):
    db.execute(_IDENTITY_CHANGE, (old_aic, new_aic, user_id))


def avatar_projection(aic, account_status, profile, document, certificate):
    visible = public_profile(profile)
    summary = {**visible, 'person_type': profile.get('person_type', 'student'),
               'visibility': {key: 'public' for key in visible}}
    return (account_status, profile.get('avatar_name', ''), dump(summary), document.get('version') or '',
            (document.get('entityMeta') or {}).get('environment') or '',
            account_status == 'active' and not aic.startswith('DEMO-'),
            certificate.get('id') or '', certificate.get('expires_at') or None,
            certificate.get('mode') or '')


class PersonalEndpointRepository:
    def __init__(self, uow: UnitOfWork):
        self.uow = uow

    def active_entities(self):
        with self.uow.read(ServiceScope('Read personal endpoint topology'), repeatable_read=True) as db:
            avatars = db.query_all(_ENDPOINTS)
            if not avatars:
                return []
            identities, links = AccountProvisionRepository.oidc_topology(db, [row['user_id'] for row in avatars])
            result = []
            for avatar in avatars:
                owner = avatar['user_id']
                identity = identities.get(owner, {})
                result.append({**avatar, **{key: identity.get(key) for key in ('username', 'subject', 'issuer')},
                               'linked_identities': links.get(owner)})
            return result

    def identity_status(self, user_id):
        with self.uow.read(ServiceScope('Read personal listener identity status')) as db:
            row = db.query_one(_IDENTITY_STATUS, (user_id,))
            return row['identity_status'] if row else None


    def reserved_identity(self, user_id, metadata):
        with self.uow.read(ServiceScope('Verify published personal listener binding'), repeatable_read=True) as db:
            port = db.query_one(_RESERVED_PORT, (user_id,))
            matches = AccountProvisionRepository.registration_matches(db, user_id, metadata)
        return port['port'] if port else None, matches

    def preview_port(self, user_id, issuer, start, end):
        with self.uow.read(ServiceScope('Read authorized personal endpoint preview'), repeatable_read=True) as db:
            row = db.query_one(_RESERVED_PORT, (user_id,))
            if not row:
                if not AccountProvisionRepository.has_oidc_binding(db, user_id, issuer):
                    raise RegistrationFailure('个人分身需要先绑定 Keycloak 账户并登录同步用户名')
                row = db.query_one(_AVAILABLE_PORT, (start, end))
        return row['port'] if row else None


class ProfileProvisionLifecycle:
    def __init__(self, uow: UnitOfWork, conversations: ConversationIdentityPort):
        self.uow = uow
        self.conversations = conversations
        self.jobs = AccountProvisionRepository()

    def recover_provisioning(self):
        with self.uow.write(ServiceScope('Recover interrupted avatar provisioning')) as db:
            self.jobs.recover(db)

    @staticmethod
    def _approved(db, job):
        return db.query_one(_APPROVED, (job['user_id'], job['submission_id']))

    def _candidates(self, timestamp):
        after = None
        while True:
            with self.uow.read(ServiceScope('Find eligible avatar provisioning jobs')) as db:
                rows = self.jobs.due(db, timestamp, after)
                if not rows:
                    return
                approved = db.query_all(_ELIGIBLE, ([row['user_id'] for row in rows],
                                                    [row['submission_id'] for row in rows]))
                allowed = {row['id'] for row in approved}
            yield from (row for row in rows if row['submission_id'] in allowed)
            if len(rows) < 32:
                return
            after = rows[-1]['updated_at'], rows[-1]['id']

    def claim_provisioning(self):
        timestamp = datetime.now(timezone.utc)
        for candidate in self._candidates(timestamp):
            owner = candidate['user_id']
            with self.uow.write(ServiceScope('Claim eligible avatar provisioning job')) as db:
                if not self.jobs.lock_owner(db, owner):
                    continue
                submission = self._approved(db, candidate)
                if not submission:
                    continue
                claim = self.jobs.claim(db, owner, candidate['id'], timestamp)
                if not claim:
                    continue
                previous = db.query_one(_LOAD, (owner,))
                if previous:
                    for key in ('profile', 'certificate', 'acs_input', 'acs_document'):
                        previous[key] = json.loads(previous[key])
                return {**submission, **claim, 'prior_attempts': claim['attempts'] - 1}, previous
        return None

    def supersede_provisioning(self, job):
        with self.uow.write(ServiceScope('Supersede stale avatar provisioning job'),
                            advisory_lock_key=job['user_id']) as db:
            if self.jobs.transition(db, job, 'done', 'superseded'):
                audit_profile_event(db, job['user_id'], 'system', '跳过已被新资料替代的旧同步任务',
                                    actor_id=job['reviewer'])

    def begin_retiring_avatar(self, job, aic):
        with self.uow.write(ServiceScope('Close personal identity before certificate replacement'),
                            advisory_lock_key=job['user_id']) as db:
            if not self.jobs.fence(db, job):
                raise RuntimeError('Provisioning claim no longer current')
            timestamp = datetime.now(timezone.utc)
            if (self.conversations.has_conversation_lease(db, job['user_id'], timestamp)
                    or self.conversations.active_identity_conversation(db, aic, timestamp)):
                raise RegistrationPending('等待当前对话结束后更新 ACS', 10, phase='draining')
            if not db.execute(_DRAIN, (job['user_id'], aic)):
                raise RuntimeError('Personal identity no longer current')

    def retire_avatar(self, job, aic):
        with self.uow.write(ServiceScope('Record verified personal identity revocation'),
                            advisory_lock_key=job['user_id']) as db:
            if not self.jobs.transition(db, job, 'running', 'identity_cleanup'):
                raise RuntimeError('Provisioning claim no longer current')
            if not db.execute(_RETIRE, (job['user_id'], aic)):
                raise RuntimeError('Retiring personal identity no longer current')

    def finish_identity_cleanup(self, job):
        with self.uow.write(ServiceScope('Record completion of personal identity cleanup'),
                            advisory_lock_key=job['user_id']) as db:
            if not self.jobs.transition(db, job, 'running', 'queued'):
                raise RuntimeError('Provisioning claim no longer current')

    def complete_avatar_provisioning(self, job, previous, profile, identity, saved_input, document,
                                     *, retired, certificate_reused):
        owner, aic, certificate = job['user_id'], identity['aic'], identity['certificate']
        previous_aic = previous['aic'] if previous else None
        phase = 'certificate_reused' if certificate_reused else 'active'
        with self.uow.write(ServiceScope('Publish approved avatar identity and profile'), advisory_lock_key=owner) as db:
            account_status = self.jobs.account_status(db, owner)
            if account_status is None:
                raise RuntimeError('Provisioning account no longer exists')
            if not self.jobs.transition(db, job, 'done', phase):
                raise RuntimeError('Provisioning claim no longer current')
            projection = avatar_projection(aic, account_status, profile, document, certificate)
            if not db.execute(_PUBLISH, (owner, aic, dump(certificate), dump(profile), job['last_modified_at'],
                                         dump(saved_input), dump(document), *projection, previous_aic)):
                raise RuntimeError('Personal identity changed before publication')
            if retired and previous_aic != aic:
                # Publish the replacement before validating remapped participants.
                self.remap_conversation_aic(db, owner, previous_aic, aic)
            db.execute(_DRAFT_ACTIVE, (profile['avatar_name'], owner, job['last_modified_at']))
            audit_profile_event(db, owner, 'system', '分身资料已同步' if previous else '分身自动注册完成',
                                aic, actor_id=job['reviewer'])

    def mark_provision_waiting(self, job, phase, message, delay):
        retry = datetime.now(timezone.utc) + timedelta(seconds=delay)
        with self.uow.write(ServiceScope('Record retryable avatar provisioning outcome'),
                            advisory_lock_key=job['user_id']) as db:
            if self.jobs.transition(db, job, 'waiting', phase, message, retry):
                db.execute(_DRAFT_WAIT, (message, job['user_id'], job['last_modified_at']))

    def mark_provision_failed(self, job, phase, message, *, rejected):
        with self.uow.write(ServiceScope('Record avatar provisioning failure'),
                            advisory_lock_key=job['user_id']) as db:
            if self.jobs.transition(db, job, 'failed', phase, message):
                db.execute(_DRAFT_FAIL, ('rejected' if rejected else 'failed', message,
                                          job['user_id'], job['last_modified_at']))
                audit_profile_event(db, job['user_id'], 'system', '分身创建或更新失败',
                                    message, actor_id=job['reviewer'])

    def remap_conversation_aic(self, db, user_id, old_aic, new_aic):
        self.conversations.remap_participant_aic(db, user_id, old_aic, new_aic)
        record_identity_change(db, user_id, old_aic, new_aic)
