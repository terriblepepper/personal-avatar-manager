"""个人动态按稳定操作者隔离；管理员另接收仍待处理的新申请。"""

REVIEW_REQUEST = 'avatar_review_request_visible(e.user_id,e.action,e.detail)'


def event_scope(user_id, admin):
    if not admin:return 'e.user_id=?', (user_id,)
    return "((e.action='统一认证登录' AND e.user_id=?) OR (e.action!='统一认证登录' AND (e.actor_id=? OR (e.actor_id IS NULL AND e.user_id=? AND e.actor IN ('system','keycloak','demo-recovery','verified-platform')) OR "+REVIEW_REQUEST+')))', (user_id,user_id,user_id)



def event_source(user_id, admin):
    if not admin:
        return 'audit_events e', ()
    return 'avatar_audit_event_rows(?,true,NULL::pg_snapshot) e', (user_id,)


def notification_scope(user_id, admin):
    if not admin:
        return "(kind!='activity' OR dedupe_key IN (SELECT avatar_own_event_keys(?)))", (user_id,)
    scope, values=event_scope(user_id,admin)
    return (
        "(kind!='activity' OR dedupe_key IN ("
        "SELECT 'event:'||e.id FROM avatar_audit_event_rows(?,?<>0,NULL::pg_snapshot) e WHERE "
        + scope + '))',
        (user_id, admin, *values),
    )
