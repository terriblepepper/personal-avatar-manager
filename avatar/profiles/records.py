# 模块说明：记录列表按数据库分页，复用原业务投影，普通用户只能读取本人的记录。
import json
from fastapi import HTTPException
from avatar.accounts.auth import require_admin
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.profiles.admin_reads import agent_details
from avatar.profiles.repository import ProfileRepository


def dialogue_records(state, user, offset, search):
    with state.service.database.read(AccountScope(user['id']), repeatable_read=True) as db:
        return state.dialogues.session_store.record_page(db, user, offset, search)


# 职责：读取一页历史、日志、调用、审核、任务或协商记录。
# 输入：state 为应用依赖，user 为当前会话，collection/scope/filter 由接口校验，offset 为非负偏移。
# 结果与约束：固定十条，统计与读取在同一事务；SQL 结构来自白名单，参数不能指定其他账户。
def record_page(state,user,collection,scope='user',offset=0,search='',status='all'):
    service=state.service;admin=scope=='admin'
    if admin:require_admin(user)
    if collection == 'dialogues' and not admin:
        return dialogue_records(state, user, offset, search)
    # 管理记录包含普通角色不可读的登记字段。
    scope = ServiceScope('Read administrator records') if admin else AccountScope(user['id'])
    with service.database.read(scope, repeatable_read=True) as db:
        if admin:
            require_admin({'role': AccountRepository.role(db, user['id'])})
        rows, total, offset, decode = ProfileRepository.record_rows(db, user, collection, admin, offset, search, status)
        if collection in ('history','submissions'):
            if not admin and rows:
                reviewers = {row['reviewer'] for row in rows if row['reviewer']}
                names = AccountRepository.usernames(db, [user['id'], *reviewers])
                for row in rows:
                    row.update(username=names.get(row['user_id']),reviewer_name=names.get(row['reviewer']))
            items = service.submission_page(db, rows, admin)
        elif collection == 'agents':
            items = agent_details(state, db, rows)
        else:
            items = None
    return {'items':items if items is not None else [decode(row) for row in rows],'total':total,'offset':offset,'limit':10}


def dismiss_records(state, user, collection, ids, *, all_records=False, admin=False):
    """核验操作者和选择范围，在同一事务隐藏全部匹配记录。"""
    if admin:
        require_admin(user)
    collections = ('identity_jobs', 'jobs', 'events') if admin else ('model_calls', 'history', 'events')
    if collection not in collections:
        raise HTTPException(404, '不支持删除此类记录')
    ids = tuple(dict.fromkeys(ids))
    if all_records and ids:
        raise HTTPException(422, '全部删除不能同时指定记录 ID')
    if not all_records and (not ids or len(ids) > 100 or any(not value or len(value) > 128 for value in ids)):
        raise HTTPException(422, '请选择最多 100 条记录')
    changed = ProfileRepository(state.service.database).dismiss(
        user['id'], collection, ids, admin=admin,
    )
    if changed is None:
        raise HTTPException(404, '记录不存在或无权操作')
    return {'deleted': changed}
