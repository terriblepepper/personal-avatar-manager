"""平台仅保存清洗后的题目；抓取、翻译和清洗在 tools/question_bank 独立执行。"""
import hashlib
import json
import re
import secrets
from psycopg import IntegrityError
import unicodedata
from fastapi import HTTPException
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from typing import Literal
from avatar.accounts.auth import require_admin
from avatar.contracts.db import ServiceScope
from avatar.core.db import dump,event
from avatar.knowledge import question_repository as questions


class CategoryInput(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    id:str=Field(pattern=r'^[a-z][a-z0-9_-]{0,59}$')
    name:str=Field(min_length=1,max_length=60)
    active:StrictBool=False


class QuestionInput(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    id:str=Field(pattern=r'^[a-z][a-z0-9_-]{0,79}$')
    category:str=Field(pattern=r'^[a-z][a-z0-9_-]{0,59}$')
    prompt:str=Field(min_length=12,max_length=1200)
    source_url:str=Field(default='',max_length=500,pattern=r'^(?:https://[^\s]+)?$')
    source_id:str=Field(default='',max_length=80)
    original:str=Field(default='',max_length=500)
    license:str=Field(default='管理员原创',max_length=100)
    language:Literal['zh-CN']='zh-CN'
    active:StrictBool=True


class BankInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    version:Literal[1]=1
    name:str=Field(max_length=100)
    categories:list[CategoryInput]=Field(min_length=1,max_length=30)
    questions:list[QuestionInput]=Field(min_length=1,max_length=5000)


def fingerprint(text):
    return hashlib.sha256(re.sub(r'[^\w]','',unicodedata.normalize('NFKC',text).casefold()).encode()).hexdigest()


class QuestionBank:
    def __init__(self,database):self.database=database

    @staticmethod
    def categories(db):
        return questions.categories(db)

    @staticmethod
    def validate_active(db):
        for row in QuestionBank.categories(db):
            if row['active'] and row['available']<5:raise HTTPException(409,f'启用的类别“{row["name"]}”至少需要 5 道启用题目；可先停用类别再调整')

    def draw(self,db,count):
        categories=[row for row in self.categories(db) if row['active']]
        if not categories:raise HTTPException(409,'分类题库尚未准备好，请联系管理员导入题库')
        plan=[];rng=secrets.SystemRandom()
        for category in categories:
            rows=questions.active_in_category(db,category['id'])
            if len(rows)<count:raise HTTPException(409,f'类别“{category["name"]}”题量不足，请联系管理员')
            for index,row in enumerate(rng.sample(rows,count),1):
                plan.append({'id':row['id'],'category':category['id'],'category_name':category['name'],
                    'category_index':index,'category_total':count,'question':row['prompt'],'source':json.loads(row['source'])})
        return plan

    def page(self,user,category='',status='all',search='',offset=0):
        require_admin(user)
        active = None if status=='all' else status=='active'
        with self.database.read(ServiceScope('Read Soul question bank'),repeatable_read=True) as db:
            rows,total,offset = questions.page(db,category,active,search,offset)
            categories=self.categories(db)
        return {'categories':categories,'items':[{**dict(r),'source':json.loads(r['source'])} for r in rows],'total':total,'offset':offset}

    def import_package(self,user,package):
        require_admin(user)
        added=skipped=0
        with self.database.write(ServiceScope('Import Soul question bank'),advisory_lock_key='soul_question_bank') as db:
            for item in package.categories:
                previous=questions.category(db,item.id)
                if previous and previous['name']!=item.name:
                    raise HTTPException(409,'类别标识已用于其他名称：'+item.id)
                if questions.category_name_used(db,item.name,item.id):
                    raise HTTPException(409,'类别名称重复：'+item.name)
                questions.add_category(db,item,ignore=True)
            if questions.count_categories(db)>30:
                raise HTTPException(422,'题库最多 30 个类别')
            for item in package.questions:
                if not questions.category(db,item.category):
                    raise HTTPException(422,'题目引用未知类别：'+item.category)
                marker=fingerprint(item.prompt)
                previous=questions.question(db,item.id)
                if previous and previous['fingerprint']!=marker:
                    raise HTTPException(409,'同一题目标识的内容不同，请使用编辑入口：'+item.id)
                if previous or questions.question_hash_used(db,marker):
                    skipped+=1
                    continue
                questions.add_question(db,item,marker,dump(self.source(item)))
                added+=1
            self.validate_active(db)
            event(db,user['id'],user['username'],'导入 soul 分类题库',f'新增 {added}，跳过重复 {skipped}',actor_id=user['id'])
        return {'added':added,'skipped':skipped}

    @staticmethod
    def source(item):return {key:getattr(item,key) for key in ('source_url','source_id','original','license','language')}

    def save_category(self,user,item,create=False):
        require_admin(user)
        try:
            with self.database.write(ServiceScope('Modify Soul question category'),advisory_lock_key='soul_question_bank') as db:
                if questions.category_name_used(db,item.name,item.id):
                    raise HTTPException(409,'类别名称重复：'+item.name)
                if create:
                    if questions.count_categories(db)>=30:
                        raise HTTPException(422,'题库最多 30 个类别')
                    questions.add_category(db,item)
                elif not questions.update_category(db,item):
                    raise HTTPException(404,'类别不存在')
                self.validate_active(db)
                event(db,user['id'],user['username'],'维护 soul 题库类别',item.name,actor_id=user['id'])
        except IntegrityError:raise HTTPException(409,'类别名称或标识重复') from None
        return {'saved':True}

    def save_question(self,user,item,create=False):
        require_admin(user)
        try:
            with self.database.write(ServiceScope('Modify Soul question'),advisory_lock_key='soul_question_bank') as db:
                if not questions.category(db,item.category):
                    raise HTTPException(422,'类别不存在')
                marker,source=fingerprint(item.prompt),dump(self.source(item))
                if create:
                    questions.add_question(db,item,marker,source)
                elif not questions.update_question(db,item,marker,source):
                    raise HTTPException(404,'题目不存在')
                self.validate_active(db)
                event(db,user['id'],user['username'],'维护 soul 题目',item.id,actor_id=user['id'])
        except IntegrityError:raise HTTPException(409,'题目标识或内容重复') from None
        return {'saved':True}
