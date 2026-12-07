"""Authorized account metadata, pagination and durable role changes."""
from avatar.contracts.db import StatementSpec


_DIRECTORY = """
    FROM users u
    LEFT JOIN account_oidc_identities i ON i.user_id=u.id
    LEFT JOIN avatar_admin_profile_labels() p ON p.user_id=u.id
"""
_FILTER = r"""
    CROSS JOIN (SELECT %s::text AS pattern,%s::text AS role) filters
    WHERE (filters.role IS NULL OR u.role=filters.role)
      AND (filters.pattern IS NULL OR (
           u.username ILIKE filters.pattern ESCAPE '\'
        OR u.email ILIKE filters.pattern ESCAPE '\'
        OR u.phone ILIKE filters.pattern ESCAPE '\'
        OR u.student_id ILIKE filters.pattern ESCAPE '\'
        OR p.employee_id ILIKE filters.pattern ESCAPE '\'
        OR p.name ILIKE filters.pattern ESCAPE '\'
        OR i.username ILIKE filters.pattern ESCAPE '\'
      ))
"""
_COUNT = StatementSpec('account.admin.count_page', 'SELECT count(*) AS total' + _DIRECTORY + _FILTER)
_PAGE = StatementSpec('account.admin.list_page', """
    SELECT u.id,u.username,u.role,u.is_root,u.person_type,u.student_id,u.teacher_id,
           u.account_status,u.email,u.phone,u.created_at,p.name,p.employee_id,p.aic,i.username AS identity_username
""" + _DIRECTORY + _FILTER + ' ORDER BY u.is_root DESC,u.created_at DESC,u.id LIMIT 10 OFFSET %s')
_ACCOUNT_PROFILE = StatementSpec('account.admin.profile_summary', """
    SELECT u.id,u.username,u.person_type,u.student_id,u.teacher_id,u.email,u.phone,u.account_status,u.created_at,
           i.username AS identity_username,COALESCE(p.name,'') AS name
""" + _DIRECTORY + ' WHERE u.id=%s')
_APPROVED_PROFILE = StatementSpec('account.admin.approved_profile', 'SELECT * FROM avatar_admin_approved_profile(%s)')
_ROLE = StatementSpec('account.admin.current_role', 'SELECT role FROM users WHERE id=%s')
_LOCK_ACTORS = StatementSpec('account.admin.lock_role_accounts', """
    SELECT id,username,role,is_root,account_status FROM users WHERE id=ANY(%s::text[]) ORDER BY id FOR UPDATE
""")
_SET_ROLE = StatementSpec('account.admin.update_role', 'UPDATE users SET role=%s WHERE id=%s')


class AccountManagementRepository:
    @staticmethod
    def admin_role(db, user_id):
        return db.query_one(_ROLE, (user_id,))

    @staticmethod
    def list(db, search, role, offset):
        pattern = '%' + search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%' if search else None
        filters = pattern, None if role == 'all' else role
        total = db.query_one(_COUNT, filters)['total']
        rows = db.query_all(_PAGE, (*filters, offset))
        return {'items': rows, 'total': total, 'offset': offset, 'limit': 10}

    @staticmethod
    def account_profile(db, user_id):
        return db.query_one(_ACCOUNT_PROFILE, (user_id,))

    @staticmethod
    def approved_profile(db, user_id):
        return db.query_one(_APPROVED_PROFILE, (user_id,))

    @staticmethod
    def lock_role_accounts(db, actor_id, target_id):
        return {row['id']: row for row in db.query_all(_LOCK_ACTORS, ([actor_id, target_id],))}

    @staticmethod
    def set_role(db, user_id, role):
        db.execute(_SET_ROLE, (role, user_id))
