"""Profile records and administrative dismissal persistence."""
import json
from fastapi import HTTPException
from contextlib import nullcontext
from datetime import datetime, timezone

from avatar.accounts.auth import require_admin
from avatar.accounts.profile_projection_repository import profile_account_state
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope, PublicReadScope, ServiceScope, StatementSpec
from avatar.core.db import now


_AVATAR_AIC = StatementSpec('profile.avatar_aic', 'SELECT aic,last_modified_at FROM avatars WHERE user_id=%s')
_AVATAR_REVISION = StatementSpec('profile.avatar_revision', 'SELECT last_modified_at FROM avatars WHERE user_id=%s')
_AVATAR = StatementSpec('profile.avatar', 'SELECT * FROM avatars WHERE user_id=%s')
_AVATAR_ACS = StatementSpec('profile.avatar_acs', 'SELECT acs_document FROM avatars WHERE user_id=%s')
_AVATAR_PROTOCOL_TARGET = StatementSpec('profile.protocol_target', """SELECT a.*,u.username
    FROM avatars a CROSS JOIN LATERAL avatar_usernames(ARRAY[a.user_id]) u
    WHERE a.user_id=%s AND a.aic=%s AND a.identity_status='active' AND a.account_status='active'""")
_OWNER_OVERVIEW = StatementSpec('profile.owner_overview', """WITH owner AS (SELECT %s::text AS id)
    SELECT (SELECT to_jsonb(p) FROM profiles p WHERE p.user_id=owner.id) AS profile,
        (SELECT to_jsonb(a) - ARRAY['public_summary_json','version','is_published'] FROM avatars a
            WHERE a.user_id=owner.id) AS agent,
        coalesce(avatar_profile_file_revision(owner.id),'') AS files_modified_at,
        avatar_embedding_configured(owner.id) AS embedding_configured,
        coalesce((SELECT jsonb_agg(to_jsonb(s) ORDER BY s.submitted_at DESC,s.id DESC)
            FROM profile_submissions s WHERE s.user_id=owner.id),'[]') AS history,
        recent.calls
    FROM owner CROSS JOIN LATERAL avatar_profile_recent_calls(owner.id) recent""", prepare=False)
_PUBLIC_PROFILE = StatementSpec('profile.public_profile', """SELECT user_id,profile
    FROM avatar_public_identity(%s,false) WHERE aic=%s""")
_EVENT_FIELDS = 'e.id,e.user_id,e.actor,e.action,e.detail,e.created_at,e.actor_id'
_ADMIN_RECENT_EVENTS = StatementSpec('profile.admin_recent_events', f"""SELECT {_EVENT_FIELDS}
    FROM avatar_audit_event_rows(%s,true,NULL) e ORDER BY e.id DESC LIMIT 50""")
_OWNER_RECENT_EVENTS = StatementSpec('profile.owner_recent_events', f"""SELECT {_EVENT_FIELDS}
    FROM audit_events e WHERE e.user_id=%s ORDER BY e.id DESC LIMIT 50""", prepare=False)
_DRAFT = StatementSpec('profile.draft', 'SELECT * FROM profiles WHERE user_id=%s')
_SAVE_DRAFT = StatementSpec('profile.save_draft', """UPDATE profiles SET
    draft=%s,acs_input=%s,acs_document=%s,reuse_signed_acs=%s,last_modified_at=%s,status='draft',reason='',updated_at=%s
    WHERE user_id=%s""")
_INSERT_SUBMISSION = StatementSpec('profile.create_submission', """INSERT INTO profile_submissions
    (id,user_id,last_modified_at,snapshot,status,submitted_at,acs_input,acs_document,reuse_signed_acs)
    VALUES (%s,%s,%s,%s,'pending',%s,%s,%s,%s)""")
_MARK_SUBMITTED = StatementSpec('profile.mark_submitted', """UPDATE profiles
    SET status=%s,acs_document=%s,updated_at=%s,reason='' WHERE user_id=%s""")
_SUBMISSION = StatementSpec('profile.submission', 'SELECT * FROM profile_submissions WHERE id=%s')
_LOCKED_SUBMISSION = StatementSpec('profile.lock_submission', _SUBMISSION.sql + ' FOR UPDATE')
_REVIEW_SUBMISSION = StatementSpec('profile.review_submission', """UPDATE profile_submissions
    SET status=%s,reason=%s,reviewer=%s,reviewed_at=%s WHERE id=%s""")
_SET_DRAFT_STATUS = StatementSpec('profile.set_draft_status', """UPDATE profiles
    SET status=%s,reason=%s,updated_at=%s WHERE user_id=%s""")
_MARK_RETRY = StatementSpec('profile.mark_retry', """UPDATE profiles
    SET status='creating',reason='',updated_at=%s WHERE user_id=%s AND last_modified_at=(
        SELECT last_modified_at FROM profile_submissions WHERE id=%s AND user_id=%s
    )""")
_IDENTITY_ACTIVE = StatementSpec('profile.identity_active', """SELECT id FROM avatar_identity_jobs
    WHERE user_id=%s AND status IN ('queued','running','waiting')""")
_PENDING_COUNT = StatementSpec('profile.pending_review_count', """
    SELECT count(*) AS total FROM profile_submissions WHERE status='pending'
""")
_PROFILE_CACHE_NAMESPACE = StatementSpec('profile.review_cache_namespace', """SELECT current_database() AS database,
    current_user AS username,current_setting('search_path') AS search_path,current_schemas(true)::text AS schemas""")
_ADMIN_OPERATION_COUNT = StatementSpec('profile.admin_operation_count', """SELECT count(*) AS total
    FROM avatars a JOIN avatar_profile_admin_accounts() u ON u.id=a.user_id
    WHERE %s='' OR strpos(lower(u.username||' '||a.aic||' '||a.profile),lower(%s))>0""")
_ADMIN_OPERATION_PAGE = StatementSpec('profile.admin_operation_page', """WITH page AS (
    SELECT a.user_id,u.username,a.aic,a.identity_status,a.updated_at,a.last_modified_at,a.avatar_name,
        a.cert_id AS certificate_id,a.cert_expires_at AS expires_at,a.cert_mode AS certificate_mode,
        a.acs_version,a.environment
    FROM avatars a JOIN avatar_profile_admin_accounts() u ON u.id=a.user_id
    WHERE %s='' OR strpos(lower(u.username||' '||a.aic||' '||a.profile),lower(%s))>0
    ORDER BY a.updated_at DESC,a.user_id LIMIT 10 OFFSET %s
)
SELECT p.*,j.id AS job_id,j.action,j.status,j.error FROM page p
LEFT JOIN LATERAL (
    SELECT j.id,j.action,j.status,j.error FROM avatar_identity_jobs j
    WHERE j.user_id=p.user_id AND ((j.expected_aic='' AND j.remote_aic='') OR j.expected_aic=p.aic OR j.remote_aic=p.aic)
      AND NOT (j.action='unregister' AND j.status='done' AND p.identity_status='active')
    ORDER BY j.created_at DESC,j.id DESC LIMIT 1
) j ON true
ORDER BY p.updated_at DESC,p.user_id""")
_ADMIN_COUNTS = StatementSpec('profile.admin_counts', """SELECT
    avatar_profile_admin_user_count() AS users,
    (SELECT count(*) FROM avatars) AS agents,
    (SELECT count(*) FROM avatar_profile_provision_jobs() WHERE status='failed') AS failed,
    (SELECT count(*) FROM profile_submissions WHERE status='pending') AS pending""")
_ADMIN_AVATAR = StatementSpec('profile.admin_avatar', """SELECT a.*, u.username
    FROM avatars a JOIN avatar_profile_admin_accounts() u ON u.id=a.user_id WHERE a.user_id=%s""")
_DISMISS_ROW = StatementSpec('profile.dismiss_row', """INSERT INTO record_dismissals
    (user_id,collection,record_id,created_at) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""")

_PUBLIC_IDENTITY = StatementSpec('profile.public_identity', 'SELECT * FROM avatar_public_identity(%s,%s)')
_ASSISTANT_CATALOG = StatementSpec('profile.assistant_catalog', """SELECT user_id,aic,identity_status,
    profile::jsonb AS profile FROM avatar_console_avatar_catalog(%s)""")
_PUBLISHED_ACS = StatementSpec('profile.published_acs', 'SELECT acs_document FROM avatar_public_acs(%s,%s)')
_PUBLIC_DIRECTORY = StatementSpec('profile.public_directory', 'SELECT * FROM avatar_public_directory_page(%s,%s,%s)')
_DIRECTORY_CATALOG = StatementSpec('profile.directory_catalog', 'SELECT * FROM avatar_public_directory_catalog(%s)')
_IDENTITY_QUEUE_DEPTH = StatementSpec('profile.identity_queue_depth', """SELECT
    count(*) FILTER (WHERE status='queued') AS queued,
    count(*) FILTER (WHERE status='running') AS running
    FROM avatar_identity_jobs WHERE status IN ('queued','running')""")
_IDENTITY_INVENTORY = StatementSpec('profile.identity_inventory', """SELECT user_id,aic,acs_document
    FROM avatars WHERE (%s::text IS NULL OR user_id=%s)
      AND (NOT %s OR aic LIKE 'DEMO-%%') AND (NOT %s OR identity_status='active')
    ORDER BY CASE WHEN %s THEN created_at END, user_id""")
_RUNNING_IDENTITY_JOB = StatementSpec('profile.running_identity_job', """SELECT id
    FROM avatar_identity_jobs WHERE status='running' LIMIT 1""")
_LATEST_IDENTITY_JOB = StatementSpec('profile.latest_identity_job', """SELECT action,status,error
    FROM avatar_identity_jobs WHERE user_id=%s ORDER BY created_at DESC,id DESC LIMIT 1""")
_INITIAL_DRAFT = StatementSpec('profile.initial_draft', """INSERT INTO profiles(user_id,draft,last_modified_at,updated_at)
    VALUES (%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")


def _modified_text(value):
    if not value:
        return ''
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _draft_dates(row):
    if row is not None:
        row['last_modified_at'] = _modified_text(row['last_modified_at'])
        row['updated_at'] = _modified_text(row['updated_at'])
    return row


def identity_queue_depth(session):
    return {'identity': session.query_one(_IDENTITY_QUEUE_DEPTH)}


class ProfileRepository:
    def __init__(self, database):
        self.database = database

    @staticmethod
    def avatar_aic(db, user_id):
        return db.query_one(_AVATAR_AIC, (user_id,))

    @staticmethod
    def avatar_revision(db, user_id):
        row = db.query_one(_AVATAR_REVISION, (user_id,))
        if not row:
            return None
        stamp = row['last_modified_at']
        return stamp.isoformat(timespec='microseconds') if hasattr(stamp, 'isoformat') else stamp

    @staticmethod
    def avatar(db, user_id):
        return db.query_one(_AVATAR, (user_id,))

    @staticmethod
    def avatar_acs(db, user_id):
        return db.query_one(_AVATAR_ACS, (user_id,))

    @staticmethod
    def protocol_target(db, user_id, aic):
        return db.query_one(_AVATAR_PROTOCOL_TARGET, (user_id, aic))

    @staticmethod
    def owner_overview(db, user_id):
        row = db.query_one(_OWNER_OVERVIEW, (user_id,))
        row.update(profile_account_state(db, user_id))
        row['profile'] = _draft_dates(row['profile'])
        row['files_modified_at'] = _modified_text(row['files_modified_at'])
        if row['agent']:
            row['agent'] = _draft_dates(row['agent'])
        for submission in row['history']:
            submission['last_modified_at'] = _modified_text(submission['last_modified_at'])
        return row

    @staticmethod
    def recent_events(db, user_id, admin):
        return db.query_all(_ADMIN_RECENT_EVENTS if admin else _OWNER_RECENT_EVENTS, (user_id,))

    @staticmethod
    def public_profile(db, aic):
        return db.query_one(_PUBLIC_PROFILE, (aic, aic))

    @staticmethod
    def public_avatar_owner(db, aic):
        row = ProfileRepository.public_profile(db, aic)
        return row['user_id'] if row else None

    @staticmethod
    def draft(db, user_id):
        return _draft_dates(db.query_one(_DRAFT, (user_id,)))

    @staticmethod
    def save_draft(db, user_id, draft, acs_input, acs_document, reuse, modified):
        db.execute(_SAVE_DRAFT, (draft, acs_input, acs_document, bool(reuse) if reuse is not None else None, modified, modified, user_id))

    @staticmethod
    def insert_submission(db, identifier, user_id, modified, snapshot, acs_input, acs_document, reuse):
        db.execute(_INSERT_SUBMISSION, (identifier, user_id, modified, snapshot, now(), acs_input,
                                       acs_document, bool(reuse) if reuse is not None else None))

    @staticmethod
    def mark_submitted(db, user_id, status, document):
        db.execute(_MARK_SUBMITTED, (status, document, now(), user_id))

    @staticmethod
    def submission(db, identifier, *, lock=False):
        return db.query_one(_LOCKED_SUBMISSION if lock else _SUBMISSION, (identifier,))

    @staticmethod
    def review_submission(db, identifier, reviewer, status, reason):
        db.execute(_REVIEW_SUBMISSION, (status, reason, reviewer, now(), identifier))

    @staticmethod
    def set_draft_status(db, user_id, status, reason):
        db.execute(_SET_DRAFT_STATUS, (status, reason, now(), user_id))

    @staticmethod
    def mark_retry(db, user_id, submission_id):
        db.execute(_MARK_RETRY, (now(), user_id, submission_id, user_id))

    @staticmethod
    def identity_job_active(db, user_id):
        return db.query_one(_IDENTITY_ACTIVE, (user_id,)) is not None

    @staticmethod
    def identity_inventory(db, *, user_id=None, demo_only=False, active_only=False):
        return db.query_all(_IDENTITY_INVENTORY, (user_id, user_id, demo_only, active_only, active_only))

    @staticmethod
    def running_identity_job(db):
        return db.query_one(_RUNNING_IDENTITY_JOB) is not None

    @staticmethod
    def latest_identity_job(db, user_id):
        return db.query_one(_LATEST_IDENTITY_JOB, (user_id,))

    @staticmethod
    def initial_draft(db, user_id, draft):
        db.execute(_INITIAL_DRAFT, (user_id, draft))

    @staticmethod
    def pending_count(db):
        return db.query_one(_PENDING_COUNT)['total']

    @staticmethod
    def cache_pending_count(pipe, key, value, ttl):
        pipe.multi()
        pipe.set(key, value, ex=ttl)
        pipe.execute()

    def pending_cache_namespace(self):
        with self.database.read(ServiceScope('Read review cache namespace')) as db:
            info = db.connection.info
            row = db.query_one(_PROFILE_CACHE_NAMESPACE)
            return ('postgres', info.host, info.port, row['database'], row['username'], row['search_path'], row['schemas'])

    @staticmethod
    def administrative_operations(db, search, offset):
        total = db.query_one(_ADMIN_OPERATION_COUNT, (search, search))['total']
        offset = min(offset, (max(total, 1)-1)//10*10)
        return db.query_all(_ADMIN_OPERATION_PAGE, (search, search, offset)), total, offset

    @staticmethod
    def administrative_counts(db):
        return db.query_one(_ADMIN_COUNTS)

    def administrative_avatar(self, user_id):
        with self.database.read(ServiceScope('Read administrator avatar detail')) as session:
            return session.query_one(_ADMIN_AVATAR, (user_id,))

    def public_identity(self, target, *, owner_only=False, db=None):
        with (nullcontext(db) if db is not None else self.database.read(PublicReadScope())) as session:
            return session.query_one(_PUBLIC_IDENTITY, (target, owner_only))

    def published_acs(self, user_id, aic):
        with self.database.read(ServiceScope('Read published formal ACS')) as session:
            return session.query_one(_PUBLISHED_ACS, (user_id, aic))

    def assistant_catalog(self, aic=None):
        with self.database.read(ServiceScope('Read the authenticated assistant directory')) as session:
            return session.query_all(_ASSISTANT_CATALOG, (aic or '',))

    def public_directory_page(self, query, offset, limit, *, db=None):
        with (nullcontext(db) if db is not None else self.database.read(PublicReadScope())) as session:
            result = session.query_one(_PUBLIC_DIRECTORY, (query, offset, limit))
        items = [{key: value[:500] for key, value in row.items()} for row in result['items']]
        return items, result['total']

    def directory_catalog(self, include_demo=False, *, db=None):
        scope = ServiceScope('Read the authenticated avatar directory catalog') if include_demo else PublicReadScope()
        with (nullcontext(db) if db is not None else self.database.read(scope)) as session:
            return [dict(row) for row in session.query_all(_DIRECTORY_CATALOG, (bool(include_demo),))]

    @staticmethod
    def record_rows(db,user,collection,admin,offset,search,status):
        values=[];where=[];decode=dict
        if collection in ('history','submissions'):
            if collection=='submissions' and not admin:raise HTTPException(403,'仅管理员可读取审核记录')
            source='profile_submissions s JOIN avatar_profile_admin_accounts() u ON u.id=s.user_id LEFT JOIN avatar_profile_admin_accounts() r ON r.id=s.reviewer'
            fields='s.*,u.username,r.username AS reviewer_name';order='s.submitted_at DESC,s.id DESC'
            if not admin:
                source = 'profile_submissions s'
                fields = 's.*'
                where.append('s.user_id=%s');values.append(user['id'])
            if status=='reviewed':where.append("s.status!='pending'")
            elif status!='all':where.append('s.status=%s');values.append(status)
            if search:
                username = 'u.username' if admin else '(SELECT username FROM avatar_usernames(ARRAY[s.user_id]))'
                where.append("strpos(lower(" + username + "||' '||COALESCE((s.snapshot::jsonb->>'name'),'')||' '||"
                             "COALESCE((s.snapshot::jsonb->>'avatar_name'),'')),lower(%s))>0")
                values.append(search)
        elif collection=='events':
            fields='e.*';order='e.id DESC'
            fields = _EVENT_FIELDS
            if admin:
                source = 'avatar_audit_event_rows(%s,true,NULL) e'
            else:
                source = 'audit_events e'
                where.append('e.user_id=%s')
            values.append(user['id'])
        elif collection=='model_calls' and not admin:
            source='model_calls c';fields='c.id,c.provider,c.model,c.usage,c.created_at,c.purpose';order='c.id DESC'
            where.append('c.user_id=%s');values.append(user['id'])
            decode=lambda row:{**dict(row),'usage':json.loads(row['usage'])}
        elif admin:
            definitions={
                'agents':('avatars a JOIN avatar_profile_admin_accounts() u ON u.id=a.user_id','a.*,u.username','a.updated_at DESC,a.user_id'),
                'jobs':('avatar_profile_provision_jobs() j JOIN avatar_profile_admin_accounts() u ON u.id=j.user_id',"j.*,COALESCE(NULLIF(trim(u.identity_username),''),u.username) AS username",'j.updated_at DESC,j.id'),
                'identity_jobs':('avatar_identity_jobs j JOIN avatar_profile_admin_accounts() u ON u.id=j.user_id','j.*,u.username','j.created_at DESC,j.id'),
                'registrations':("avatar_profile_admin_accounts() u LEFT JOIN profiles p ON p.user_id=u.id",'u.id,u.username,u.teacher_id,u.account_status,u.account_reason,u.created_at,p.draft','u.created_at DESC,u.id'),
                'account_reviews':('account_reviews r JOIN avatar_profile_admin_accounts() u ON u.id=r.user_id JOIN avatar_profile_admin_accounts() a ON a.id=r.reviewer','r.*,u.username AS applicant,a.username AS reviewer_name','r.id DESC')}
            if collection not in definitions:raise HTTPException(404,'记录类型不存在')
            source,fields,order=definitions[collection]
            if collection=='registrations':
                where.append("u.person_type='teacher'")
                decode=lambda row:{**dict(row),'draft':json.loads(row['draft'] or '{}')}
        else:raise HTTPException(403,'无权读取此类记录')
        if search and collection not in ('history','submissions'):
            fields_by_collection={
                'events':"e.actor||' '||e.action||' '||e.detail||' '||e.created_at",
                'model_calls':"c.provider||' '||c.model||' '||c.purpose||' '||c.created_at",
                'agents':"u.username||' '||a.aic||' '||a.profile",
                'jobs':"COALESCE(NULLIF(trim(u.identity_username),''),u.username)||' '||j.id||' '||j.status||' '||j.error",
                'identity_jobs':"u.username||' '||j.status||' '||j.action",
                'registrations':"u.username||' '||COALESCE(u.teacher_id,'')||' '||COALESCE(p.draft,'')",
                'account_reviews':"u.username||' '||a.username||' '||r.reason"}
            where.append('strpos(lower('+fields_by_collection[collection]+'),lower(%s))>0');values.append(search)
        if collection in ('model_calls','identity_jobs','jobs','history','events'):
            alias={'model_calls':'c','identity_jobs':'j','jobs':'j','history':'s','events':'e'}[collection]
            where.append(f'NOT EXISTS(SELECT 1 FROM record_dismissals hidden WHERE hidden.user_id=%s AND hidden.collection=%s AND hidden.record_id=CAST({alias}.id AS TEXT))');values.extend((user['id'],collection))
        clause=' WHERE '+' AND '.join(where) if where else ''
        if collection in ('events','history'):
            page_order = 'id DESC' if collection=='events' else 'submitted_at DESC,id DESC'
            page = db.query_one(StatementSpec('profile.record_page_snapshot', """
                WITH visible AS MATERIALIZED (SELECT """ + fields + ' FROM ' + source + clause + """),
                bounds AS (
                    SELECT count(*) AS total,least(%s,(greatest(count(*),1)-1)/10*10) AS page_offset FROM visible
                )
                SELECT total,page_offset,coalesce((
                    SELECT jsonb_agg(to_jsonb(item) ORDER BY """ + page_order + """)
                    FROM (SELECT * FROM visible ORDER BY """ + page_order + """
                          LIMIT 10 OFFSET (SELECT page_offset FROM bounds)) item
                ),'[]'::jsonb) AS items FROM bounds
            """, prepare=(collection != 'events' or admin)), (*values,offset))
            rows,total,offset = page['items'],page['total'],page['page_offset']
        else:
            query = StatementSpec('profile.count_record_page', 'SELECT COUNT(*) AS total FROM '+source+clause)
            total=db.query_one(query, values)['total']
            offset=min(offset,((max(total,1)-1)//10)*10)
            query = StatementSpec('profile.read_record_page', 'SELECT '+fields+' FROM '+source+clause+' ORDER BY '+order+' LIMIT 10 OFFSET %s')
            rows=db.query_all(query,[*values,offset])
        return rows, total, offset, decode

    def dismiss(self, user_id, collection, ids, *, admin):
        source, condition, parameters = {
            'model_calls': ('model_calls', 'user_id=%s', (user_id,)),
            'history': ('profile_submissions', "user_id=%s AND status IN ('approved','rejected')", (user_id,)),
            'jobs': ('account_provision_jobs', "status='done'", ()),
            'identity_jobs': ('avatar_identity_jobs', "status IN ('done','failed')", ()),
            'events': (None, None, ()),
        }[collection]
        source_parameters = ()
        if collection == 'events':
            if admin:
                source = 'avatar_audit_event_rows(%s,true,NULL)'
                source_parameters = (user_id,)
                condition = 'true'
            else:
                source = 'audit_events'
                condition, parameters = 'user_id=%s', (user_id,)
        scope = ServiceScope('Dismiss administrator records') if admin else AccountScope(user_id)
        selection = 'SELECT CAST(id AS TEXT) AS id FROM ' + source + ' WHERE ' + condition
        with self.database.write(scope) as session:
            if admin:
                require_admin({'role': AccountRepository.role(session, user_id)})
            if ids:
                identifiers = list(ids)
                if collection == 'jobs':
                    found = AccountRepository.lock_completed_provision_jobs(session, identifiers)
                else:
                    id_type = 'text'
                    if collection in ('events', 'model_calls'):
                        id_type = 'bigint'
                        try:
                            identifiers = [int(identifier) for identifier in ids]
                        except ValueError:
                            return None
                        if any(str(value) != original or not 0 < value < 2**63
                               for value, original in zip(identifiers, ids, strict=True)):
                            return None
                    lock = ' ORDER BY id FOR UPDATE' if collection == 'identity_jobs' else ''
                    select_ids = StatementSpec('profile.dismissible_ids',
                        selection + f' AND id=ANY(%s::{id_type}[])' + lock,
                        prepare=(collection != 'events' or admin))
                    found = session.query_all(select_ids, (*source_parameters, *parameters, identifiers))
                if len(found) != len(ids):
                    return None
                stamp = now()
                session.executemany(_DISMISS_ROW, [(user_id, collection, record_id, stamp) for record_id in ids])
                return len(ids)
            dismiss_all = StatementSpec('profile.dismiss_all', """INSERT INTO record_dismissals
                (user_id,collection,record_id,created_at)
                SELECT %s,%s,targets.id,%s FROM (""" + selection + """) AS targets
                WHERE NOT EXISTS (
                    SELECT 1 FROM record_dismissals h
                    WHERE h.user_id=%s AND h.collection=%s AND h.record_id=targets.id
                ) ON CONFLICT DO NOTHING""", prepare=(collection != 'events' or admin))
            return session.execute(dismiss_all,
                (user_id, collection, now(), *source_parameters, *parameters, user_id, collection))
