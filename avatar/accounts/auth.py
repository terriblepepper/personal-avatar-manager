# 模块说明：认证服务：密码哈希、注册、会话、CSRF及联系方式；平台核验由独立适配器负责。
import hashlib
import hmac
import json
import secrets
from psycopg import IntegrityError
import time
import uuid
from fastapi import HTTPException, Request
from avatar.accounts.repository import AccountRepository
from avatar.accounts.sessions import issue_session
from avatar.accounts.roles import ADMIN_ROLES, can_view_ops
from avatar.contracts.db import ServiceScope
from avatar.core.database_access import account_database_access
from avatar.core.db import event, now, dump
from avatar.core.execution import run_blocking
from avatar.core.performance import measure
from avatar.accounts.schemas import normalize_email, normalize_phone
from avatar.accounts.platform_binding import PlatformBindingService


# 职责：使用随机盐和 PBKDF2-SHA256 生成账户密码哈希。
# 输入：password 为待哈希密码；salt 可传十六进制旧盐以便验证，否则生成随机盐。
# 结果与约束：返回盐与摘要组成的字符串；执行 310000 次迭代，不保存明文密码。
def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310000).hex()
    return f"{salt}${digest}"


# 职责：比较输入密码与已保存密码哈希是否匹配。
# 输入：password 为输入值，hashed 为本系统生成的盐与摘要字符串。
# 结果与约束：复用原盐重新计算并使用恒定时间比较，返回布尔值；假定存储哈希结构有效。
def verify_password(password, hashed):
    salt, _ = hashed.split("$", 1)
    return hmac.compare_digest(hash_password(password, salt), hashed)


# 职责：首次初始化根管理员及其个人资料草稿。
# 输入：database 为数据库，data_dir 用于保存首次随机密码文件。
# 结果与约束：仅在不存在根管理员时创建 admin，初始密码文件设为 0600；重启不覆盖已有根账户。
def bootstrap(database, data_dir, *, initialize_profile):
    with database.read(ServiceScope('Check root account at startup')) as db:
        if AccountRepository.root_actor(db):
            return
    password = secrets.token_urlsafe(18)
    password_hash = hash_password(password)
    with database.write(ServiceScope('Bootstrap root account'), advisory_lock_key='root-account-bootstrap') as db:
        if AccountRepository.root_actor(db):
            return
        user_id = str(uuid.uuid4())
        AccountRepository.create_root(db, user_id, password_hash)
        initialize_profile(db, user_id, dump({'person_type': 'student', 'student_id': ''}))
        path = data_dir / 'initial-admin.txt'
        with path.open('w') as out:
            out.write(f'username: admin\npassword: {password}\n')
        path.chmod(0o600)


# 职责：注册普通学生或教师账户并初始化资料。
# 输入：credentials 为已校验的注册请求，包含登录联系方式、身份及可选平台入口令牌。
# 结果与约束：学生与教师注册后均激活；平台绑定在同一事务中完成，失败整体回滚；返回用户 ID，唯一性冲突返回 409。
def _contact_alias(username):
    try:
        return normalize_phone(username)
    except ValueError:
        return username


def create_user(database, credentials, *, initialize_profile):
    user_id = str(uuid.uuid4())
    with database.read(ServiceScope('Check registration contact availability')) as db:
        _check_contact_conflicts(db, credentials.email, credentials.phone, user_id, credentials.username)
    password_hash = hash_password(credentials.password)
    try:
        with database.write(ServiceScope('Register local account')) as db:
            AccountRepository.lock_contact_aliases(db, (_contact_alias(credentials.username), credentials.phone))
            _check_contact_conflicts(db, credentials.email, credentials.phone, user_id, credentials.username)
            AccountRepository.create_local_account(
                db, user_id, credentials.username, password_hash, credentials.person_type,
                credentials.student_id, credentials.email, credentials.phone,
            )
            initialize_profile(db, user_id, dump({
                'person_type': credentials.person_type, 'student_id': credentials.student_id,
                'name': credentials.name.strip(), 'email': credentials.email, 'phone': credentials.phone,
            }))
            event(db, user_id, credentials.username, '账户注册', actor_id=user_id)
            if credentials.platform_entry_token:
                PlatformBindingService(database).bind_in_transaction(db, user_id, credentials.platform_entry_token)
    except IntegrityError:
        raise HTTPException(409, '用户名、邮箱或手机号已存在，请登录已有账户或联系管理员关联平台身份') from None
    return user_id


def issue_profile_session(database, user_id):
    with database.write(ServiceScope('Issue account entry session')) as db:
        return issue_session(db, user_id, 1800, 'profile')


def advance_onboarding(database, user_id, stage):
    row = AccountRepository(database).advance_onboarding(user_id, stage)
    if row is None:
        raise HTTPException(401, '账户不存在')
    return {'stage': row['onboarding_stage'] if row['role'] == 'user' else 'done'}


def revoke_session(database, user_id, session_token):
    AccountRepository(database).revoke_session(user_id, hashlib.sha256(session_token.encode()).hexdigest())


def _login_limit(db, key, current, owner=None):
    row = AccountRepository.rate_limit(db, 'login_limits', key, current, owner)
    if row is None and owner is not None:
        row = AccountRepository.rate_limit(db, 'login_limits', key, current)
    if row and row['attempts'] >= 10:
        raise HTTPException(429, '登录尝试过多，请 15 分钟后重试')
    return row


def prune_auth_limits(database):
    AccountRepository(database).prune_expired_auth()


# 职责：按用户名、邮箱或手机号验证密码并签发完整会话。
# 输入：credentials 为登录请求，ip 用于限流，root_only 表示仅根账户可用本地密码；登录标识按联系方式规范化。
# 结果与约束：成功返回会话三元组；失败计入 15 分钟限流，用户名优先匹配，错误统一返回 401，未知账户仍计算虚拟密码哈希；统一认证启用后仅根账号可使用本地密码；关闭时预关联的旧账号仍可本地登录。
def login(database, credentials, ip, root_only=False, *, ops_only=False):
    identifier = credentials.username.strip()
    try:
        identifier = normalize_email(identifier) if '@' in identifier else normalize_phone(identifier)
    except ValueError:
        identifier = credentials.username.strip()
    username = credentials.username.strip()
    alias_key = ip + ":" + identifier
    with database.read(ServiceScope('Resolve login account')) as db:
        snapshot = AccountRepository.lookup_login(db, username, identifier)
        owner = snapshot['id'] if snapshot else None
        key = ip + ":" + (owner or identifier)
        _login_limit(db, alias_key, time.time())
        if key != alias_key:
            _login_limit(db, key, time.time(), owner)
    # 未知账号同样执行一次 PBKDF2；虚拟盐和摘要不对应任何可登录账户。
    stored = snapshot['password'] if snapshot else '00' * 16 + '$' + '00' * 32
    valid = verify_password(credentials.password, stored)
    with database.write(ServiceScope('Verify credentials and update login limits'),
                        advisory_lock_key='login:' + key) as db:
        current = time.time()
        if key != alias_key:
            _login_limit(db, alias_key, current)
        limit = _login_limit(db, key, current, owner)
        user = AccountRepository.lookup_login(db, username, identifier, lock=True)
        if (valid and snapshot and user and user['id'] == snapshot['id'] and user['password'] == stored
                and user['account_status'] == 'active' and (not root_only or user['is_root'])
                and (not ops_only or can_view_ops(user))):
            AccountRepository.clear_rate_limit(db, 'login_limits', key, owner)
            return issue_session(db, user['id'])
        if owner and (not user or user['id'] != owner):
            owner, key = None, alias_key
            limit = _login_limit(db, key, current)
        attempts = limit["attempts"] + 1 if limit else 1
        reset = limit["reset_at"] if limit else current + 900
        AccountRepository.save_rate_limit(db, 'login_limits', key, attempts, reset, owner)
    raise HTTPException(401, "登录账号或密码不正确")


async def authenticate_request(request: Request, *, include_profile=False):
    """Validate the request session for the caller's authorization checks."""
    with measure('auth'):
        return await run_blocking(_authenticated_user, request, include_profile=include_profile)


# 职责：解析请求 Cookie 并检查登录、CSRF 和临时会话范围。
# 输入：request 提供 Cookie、请求方法、路径和 x-csrf-token；账户角色每次从数据库读取。
# 结果与约束：返回当前用户字典；未登录 401、校验失败 403；profile 会话只能访问白名单资料接口且不携带管理权限。
async def current_user(request: Request):
    user = await authenticate_request(request)
    with account_database_access(user['id']):
        yield user


async def current_profile_user(request: Request):
    return await authenticate_request(request, include_profile=True)


def _authenticated_user(request: Request, *, include_profile=False):
    token = request.cookies.get("avatar_session")
    if not token:
        raise HTTPException(401, "请先登录")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    row = AccountRepository(request.app.state.database).read_authenticated_session(
        token_hash, time.time(), request.app.state.settings.oidc_issuer.rstrip('/'), include_profile,
    )
    if not row:
        raise HTTPException(401, "请先登录")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), row["csrf"]):
            raise HTTPException(403, "会话校验失败，请刷新页面")
    user = dict(row)
    if user['role'] in ADMIN_ROLES:
        user['onboarding_stage'] = 'done'
    subject = user.pop('subject')
    verified_at = user.pop('verified_at')
    identity_username = user.pop('identity_name')
    draft = user.pop('draft')
    if include_profile:
        user['profile_name'] = json.loads(draft).get('name', '') if draft else ''
    identity = {'subject': subject, 'verified_at': verified_at, 'username': identity_username} if subject is not None else None
    user['oidc_linked']=bool(identity and not user['is_root'])
    user.update(auth_source='oidc' if user['auth_method']=='oidc' and not user['is_root'] else 'local',identity_verified=bool(identity and identity['verified_at'] and not user['is_root']),
                oidc_subject=identity['subject'] if identity and not user['is_root'] else None,
                identity_username=identity['username'] if identity and not user['is_root'] else '')
    if request.app.state.settings.oidc_enabled and not user['is_root'] and user['access_scope']=='full' and user['auth_method']!='oidc':
        raise HTTPException(401, '请通过统一认证重新登录')
    # 入口会话使用路径白名单缩小能力，即便关联的是根管理员，也不能继承完整控制台权限。
    if user['access_scope']=='profile':
        allowed={'/api/me/onboarding/tour','/api/me/onboarding/done','/api/help/用户操作手册.md','/api/records/history','/api/records/events','/api/auth/me','/api/auth/logout','/api/me','/api/me/profile','/api/me/submit','/api/me/acs','/api/me/acs/preview','/api/me/attachments','/api/me/material-folders','/api/me/model-settings','/api/me/model-options','/api/profile-fields','/api/model-providers','/api/platform/binding'}
        import re
        attachment_path = re.fullmatch(r'/api/me/attachments/[0-9a-f-]{36}', request.url.path)
        if request.url.path not in allowed and not attachment_path:raise HTTPException(403,'临时入口仅允许个人资料管理；其他操作请使用账号密码登录')
        user.update(role='user',is_root=0)
    return user


# 职责：检查当前账户是否具有管理员角色。
# 输入：user 为已认证账户字典，要求具有管理角色。
# 结果与约束：通过时无返回值，否则返回 403；根身份之外的业务限制由具体操作另行检查。
def require_admin(user):
    if user["role"] not in ADMIN_ROLES:
        raise HTTPException(403, "需要管理员权限")


def _verified_hash(database, user_id, password):
    with database.read(ServiceScope('Verify current account password')) as db:
        row = AccountRepository.password(db, user_id)
    if not row or not verify_password(password, row['password']):
        raise HTTPException(400, "当前密码不正确")
    return row['password']


def _check_credential(db, user_id, stored):
    if not AccountRepository.current_credential(db, user_id, stored):
        raise HTTPException(400, "当前密码不正确")


# 职责：验证当前密码后修改本人密码。
# 输入：user 为已登录账户，body 含当前密码与新密码。
# 结果与约束：拒绝错误旧密码及相同新密码；事务内撤销全部会话和未使用入口并记事件，返回重新登录提示。
def change_password(database, user, body):
    if user.get('auth_source') == 'oidc':
        raise HTTPException(403, '登录凭据由 Keycloak 管理，请前往统一账户中心修改')
    stored = _verified_hash(database, user['id'], body.current_password)
    if body.current_password == body.new_password:
        raise HTTPException(422, "新密码不能与当前密码相同")
    password_hash = hash_password(body.new_password)
    with database.write(ServiceScope('Change verified account password')) as db:
        _check_credential(db, user['id'], stored)
        AccountRepository.replace_password(db, user["id"], password_hash)
        event(db, user["id"], user["username"], "修改账户密码", actor_id=user['id'])
    return {"message": "密码已修改，请使用新密码重新登录"}


# 职责：检查登录邮箱、手机号及用户名别名是否冲突。
# 输入：db 为事务连接；email、phone 为规范化联系方式，user_id 排除本人，username 为可选注册用户名。
# 结果与约束：冲突返回 409，防止手机号及其国际格式与用户名指向不同账户；无冲突不修改数据。
def _check_contact_conflicts(db, email, phone, user_id, username=None):
    if AccountRepository.contact_conflict(db, user_id, email, phone):
        raise HTTPException(409, "邮箱或手机号已被其他账户使用")
    if phone:
        aliases = [phone, '+86' + phone, '0086' + phone]
        if AccountRepository.phone_username_conflict(db, user_id, aliases):
            raise HTTPException(409, "手机号与已有用户名冲突，请使用其他联系方式")
    if username:
        alias = _contact_alias(username)
        if AccountRepository.username_phone_conflict(db, alias):
            raise HTTPException(409, "用户名与已有手机号冲突")


# 职责：验证当前密码并更新本人登录联系方式。
# 输入：user 为当前账户，body 含规范化邮箱、可选手机号及当前密码。
# 结果与约束：检查唯一性与别名冲突后更新 users 并记事件；不会同步覆盖个人资料公开联系方式。
def change_contacts(database, user, body):
    if user.get('auth_source') == 'oidc':
        raise HTTPException(403, '登录手机号由 Keycloak 管理，请前往统一账户中心换绑')
    if user.get('is_root') and body.phone:
        raise HTTPException(403, '根管理员使用本地账号，不绑定手机号')
    stored = _verified_hash(database, user["id"], body.current_password)
    try:
        with database.write(ServiceScope('Change verified login contacts')) as db:
            AccountRepository.lock_contact_aliases(db, (body.phone,))
            _check_credential(db, user['id'], stored)
            _check_contact_conflicts(db, body.email, body.phone, user["id"])
            AccountRepository.update_contacts(db, user['id'], body.email, body.phone)
            event(db, user["id"], user["username"], "修改登录联系方式", actor_id=user['id'])
    except IntegrityError:
        raise HTTPException(409, "邮箱或手机号已被其他账户使用")
    return {"message": "登录联系方式已保存"}
