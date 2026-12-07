"""统一分身创建、资料更新和 Soul 审核，并展示历史教师审核记录。"""
import json
from fastapi import HTTPException
from avatar.accounts.auth import require_admin
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import ServiceScope
from avatar.profiles.repository import ProfileRepository
from avatar.profiles.review_repository import ReviewRepository


# 所有审核查询及变更均再次核验管理员；整批任一失败则回滚审核、任务和审计。
class ReviewQueue:
    def __init__(self, service, knowledge):
        self.service = service
        self.knowledge = knowledge
        self.database = service.database

    def page(self,user,category='all',status='pending',search='',offset=0):
        require_admin(user)
        if category not in ('all','teacher','create','update','soul') or status not in ('all','pending','approved','rejected') or len(search)>100 or not 0<=offset<=2147483647:raise HTTPException(422,'审核筛选无效')
        with self.database.read(ServiceScope('List review queue'), repeatable_read=True) as db:
            rows, total, offset = ReviewRepository.page(db, user['id'], category, status, search, offset)
        return {'items': rows, 'total': total, 'offset': offset, 'limit': 10}

    def detail(self,user,kind,identifier,*,user_id=None):
        require_admin(user)
        if kind == 'soul':
            return self.knowledge.review_detail(user, identifier, user_id=user_id)
        with self.database.read(ServiceScope('Read authorized review detail'), repeatable_read=True) as db:
            if kind == 'profile':
                row, job = ReviewRepository.profile_detail(db, identifier)
                if row:
                    return {'kind': kind, **self.service._submission(row, admin=True), 'registration': job}
            elif kind == 'teacher_history':
                row = ReviewRepository.teacher_detail(db, identifier)
                if row:
                    profile = ProfileRepository.draft(db, row['user_id'])
                    return {**row, 'snapshot': json.loads(profile['draft']) if profile else {}}
        raise HTTPException(404,'审核记录不存在')

    def decide(self,user,items,decision):
        require_admin(user)
        identifiers = {}
        for item in items:
            identifiers.setdefault((item.kind, item.id), item.user_id)
        if not 1<=len(identifiers)<=100:raise HTTPException(422,'请选择 1～100 项待审核记录')
        with self.database.write(ServiceScope('Record authorized review decisions')) as db:
            require_admin({'role': AccountRepository.role(db, user['id'])})
            for (kind, identifier), owner in identifiers.items():
                if kind=='profile':self.service.review(user,identifier,decision,db=db)
                elif kind=='soul':self.knowledge.review(user,identifier,decision,db,user_id=owner)
                else:raise HTTPException(422,'只能处理待审核记录')
        return {'updated':len(identifiers)}

    def dismiss(self,user,items):
        """只移除当前管理员的已处理列表条目，原审核决定和再次申请不受影响。"""
        require_admin(user)
        identifiers=list(dict.fromkeys((item.kind,item.id) for item in items))
        if not 1<=len(identifiers)<=100:raise HTTPException(422,'请选择 1～100 项已处理审核记录')
        with self.database.write(ServiceScope('Dismiss selected resolved review records')) as db:
            require_admin({'role': AccountRepository.role(db, user['id'])})
            for kind, identifier in identifiers:
                status = ReviewRepository.status(db, kind, identifier)
                if status is None:
                    raise HTTPException(404, '审核记录不存在')
                if status not in ('approved', 'rejected'):
                    raise HTTPException(409, '只能删除已通过或已退回的记录')
            ReviewRepository.dismiss(db, user['id'], identifiers)
        return {'deleted': len(identifiers)}

    def dismiss_all(self, user):
        require_admin(user)
        with self.database.write(ServiceScope('Dismiss all resolved review records')) as db:
            require_admin({'role': AccountRepository.role(db, user['id'])})
            count = ReviewRepository.dismiss_all(db, user['id'])
        return {'deleted': count}
