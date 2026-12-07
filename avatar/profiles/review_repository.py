"""Review feed and per-reviewer dismissals."""
from avatar.contracts.db import StatementSpec
from avatar.core.db import now


# 分类依据提交前已通过的申请，不用当前是否存在分身反推历史创建申请。
_PROFILE = """SELECT 'profile' AS kind,s.id,s.user_id,u.username,
 coalesce(s.snapshot::jsonb->>'name','') AS name,
 coalesce(s.snapshot::jsonb->>'avatar_name','') AS avatar_name,
 s.submitted_at AS created_at,s.status::text AS status,s.reason,s.reviewed_at,
 CASE WHEN EXISTS(SELECT FROM avatars a WHERE a.user_id=s.user_id AND a.created_at<s.submitted_at)
     OR EXISTS(SELECT FROM profile_submissions p WHERE p.user_id=s.user_id
         AND p.status='approved' AND p.submitted_at<s.submitted_at)
     THEN 'update' ELSE 'create' END AS category,s.last_modified_at::text AS last_modified_at
 FROM profile_submissions s JOIN avatar_profile_admin_accounts() u ON u.id=s.user_id"""
_TEACHER = """SELECT 'teacher_history' AS kind,r.id::text AS id,u.id AS user_id,u.username,
 coalesce(p.draft::jsonb->>'name','') AS name,'' AS avatar_name,r.created_at,
 CASE WHEN r.approved THEN 'approved' ELSE 'rejected' END AS status,r.reason,r.created_at AS reviewed_at,
 'teacher' AS category,coalesce(p.last_modified_at::text,'') AS last_modified_at
 FROM account_reviews r JOIN avatar_profile_admin_accounts() u ON u.id=r.user_id LEFT JOIN profiles p ON p.user_id=u.id"""
_SOUL = """SELECT 'soul' AS kind,b.id,b.user_id,u.username,
 coalesce(b.profile_snapshot::jsonb->>'name','') AS name,coalesce(b.profile_snapshot::jsonb->>'avatar_name','') AS avatar_name,
 b.created_at,b.status::text AS status,b.reason,b.reviewed_at,'soul' AS category,b.profile_revision AS last_modified_at
 FROM avatar_review_souls() b JOIN avatar_profile_admin_accounts() u ON u.id=b.user_id
 WHERE b.status IN ('pending','approved','rejected') AND b.origin NOT IN ('learning','model_refresh')"""
_DISMISSED = """EXISTS (SELECT FROM record_dismissals hidden
    WHERE hidden.user_id=%s AND hidden.collection='review_queue'
      AND hidden.record_id=item.kind||':'||item.id)"""
_FILTERS = {
    'pending': ("s.status='pending'", "b.status='pending'", 'FALSE'),
    'approved': ("s.status='approved'", "b.status='approved'", 'r.approved'),
    'rejected': ("s.status='rejected'", "b.status='rejected'", 'NOT r.approved'),
    'all': ('TRUE','TRUE','TRUE'),
    'resolved': ("s.status IN ('approved','rejected')", "b.status IN ('approved','rejected')", 'TRUE'),
}
_DETAIL_PROFILE = StatementSpec('profile.review_snapshot', """SELECT s.*,u.username,r.username AS reviewer_name
    FROM profile_submissions s JOIN avatar_profile_admin_accounts() u ON u.id=s.user_id
    LEFT JOIN avatar_profile_admin_accounts() r ON r.id=s.reviewer WHERE s.id=%s""")
_PROFILE_JOB = StatementSpec('profile.review_registration', """SELECT id,status,registration_phase,error
    FROM avatar_profile_provision_jobs() WHERE submission_id=%s AND user_id=%s""")
_DETAIL_TEACHER = StatementSpec('profile.teacher_review', _TEACHER + ' WHERE r.id::text=%s')
_STATUS_PROFILE = StatementSpec('profile.profile_review_status', 'SELECT status FROM profile_submissions WHERE id=%s')
_STATUS_SOUL = StatementSpec('profile.soul_review_status', _SOUL + ' AND b.id=%s')
_DISMISS_REVIEW_ITEMS = StatementSpec('profile.dismiss_review_items', """INSERT INTO record_dismissals
    (user_id,collection,record_id,created_at) VALUES (%s,'review_queue',%s,%s)
    ON CONFLICT(user_id,collection,record_id) DO NOTHING""")


def _review_sources(category, status):
    profile, soul, teacher = _FILTERS[status]
    sources = []
    if category in ('all','create','update'):
        sources.append(_PROFILE + ' WHERE ' + profile)
    if category in ('all','teacher') and teacher != 'FALSE':
        sources.append(_TEACHER + ' WHERE ' + teacher)
    if category in ('all','soul'):
        sources.append(_SOUL + ' AND ' + soul)
    return ' UNION ALL '.join(sources) if sources else _PROFILE + ' WHERE FALSE'


class ReviewRepository:
    @staticmethod
    def page(db, user_id, category, status, search, offset):
        filters = ['NOT ' + _DISMISSED]
        params = [user_id]
        if category in ('create','update'):
            filters.append('category=%s')
            params.append(category)
        if search:
            filters.append("strpos(lower(username||' '||name||' '||avatar_name||' '||reason),lower(%s))>0")
            params.append(search)
        selection = ' FROM (' + _review_sources(category, status) + ') item WHERE ' + ' AND '.join(filters)
        total = db.query_one(StatementSpec('profile.count_review_queue', 'SELECT count(*) AS total' + selection),
                             params)['total']
        offset = min(offset, (max(total, 1)-1)//10*10)
        statement = StatementSpec('profile.review_queue',
                                  'SELECT *' + selection + ' ORDER BY created_at DESC,kind,id LIMIT 10 OFFSET %s')
        return db.query_all(statement, (*params, offset)), total, offset

    @staticmethod
    def profile_detail(db, identifier):
        row = db.query_one(_DETAIL_PROFILE, (identifier,))
        if row is None:
            return None, None
        return row, db.query_one(_PROFILE_JOB, (identifier, row['user_id']))

    @staticmethod
    def teacher_detail(db, identifier):
        return db.query_one(_DETAIL_TEACHER, (identifier,))

    @staticmethod
    def status(db, kind, identifier):
        statements = {'profile': _STATUS_PROFILE, 'soul': _STATUS_SOUL, 'teacher_history': _DETAIL_TEACHER}
        statement = statements.get(kind)
        row = db.query_one(statement, (identifier,)) if statement else None
        return row['status'] if row else None

    @staticmethod
    def dismiss(db, user_id, identifiers):
        stamp = now()
        db.executemany(_DISMISS_REVIEW_ITEMS, [(user_id, f'{kind}:{identifier}', stamp) for kind, identifier in identifiers])

    @staticmethod
    def dismiss_all(db, user_id):
        statement = StatementSpec('profile.dismiss_resolved_reviews', """
            INSERT INTO record_dismissals (user_id,collection,record_id,created_at)
            SELECT %s,'review_queue',item.kind||':'||item.id,CURRENT_TIMESTAMP
            FROM (""" + _review_sources('all', 'resolved') + ") item WHERE NOT " + _DISMISSED + """
            ON CONFLICT(user_id,collection,record_id) DO NOTHING""")
        return db.execute(statement, (user_id, user_id))
