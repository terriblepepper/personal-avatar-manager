"""小镇个人任务的执行权、恢复条件和原子协议回执。"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import time
import uuid

from fastapi import HTTPException
from avatar.core.db import dump, now
from avatar.contracts.db import AccountScope
from avatar.contracts.ports import RunConflict
from avatar.files.repository import FilesRepository
from avatar.knowledge.active_soul_repository import approved_soul_id
from avatar.models.repository import model_source_revisions
from avatar.profiles.repository import ProfileRepository
from avatar.skills.repository import collection_revision
from avatar.protocols.repository import PersonalTaskRepository
from avatar.protocols.tasks.store import ManagementTaskError

RENEW_INTERVAL = 30
LEASE_SECONDS = 3 * RENEW_INTERVAL
TIMEOUT_MESSAGE = '本轮任务长时间未取得有效进展，已超时。请使用新任务重试。'
QUESTION_UNAVAILABLE = '本轮信息不足，未生成答复。请补充必要信息后重新发起任务。'
log = logging.getLogger('uvicorn.error.' + __name__)


class WorkDeadlineExceeded(TimeoutError):
    """Personal AIP work exceeded its inactivity deadline."""


def work_expired(document):
    until = document.get('_agent_resume', {}).get('work_until')
    return until is not None and until <= time.time()


def audit_outcome(document, run, reason, *, previous_run=None):
    log.debug('Personal AIP outcome taskId=%r sessionId=%r run_id=%s state=%s reason=%s',
             document['taskId'], document['sessionId'], run.get('run_id', previous_run),
             document['status']['state'], reason)


def without_file_products(products):
    return [{**product,'dataItems':[item for item in product['dataItems'] if item['type']!='file']}
            for product in products]


def next_state_time(previous=None):
    stamp = now()
    if previous is None:
        return stamp
    # Distinct transitions must stay ordered even when the wall clock stalls or moves back.
    return max(datetime.fromisoformat(stamp),
               datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat()


def public_result(document):
    return {key:value for key,value in document.items() if not key.startswith('_')}


def source_revision(db, owner, aic):
    identity = ProfileRepository.protocol_target(db, owner, aic)
    if not identity:
        raise ManagementTaskError(-32003, '个人分身身份当前不可用')
    files = FilesRepository.attachment_revision(db, owner) or {}
    skills = collection_revision(db, owner) or {}
    models = model_source_revisions(db, owner)
    revisions = [identity['last_modified_at'],
                 hashlib.md5(identity['profile'].encode(), usedforsecurity=False).hexdigest(),
                 hashlib.md5(identity['acs_document'].encode(), usedforsecurity=False).hexdigest(),
                 files.get('updated_at'), skills.get('updated_at'), approved_soul_id(db, owner),
                 models['llm_revision'], models['embedding_revision']]
    timestamps = [value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else value
                  for value in revisions]
    return hashlib.sha256(dump(timestamps).encode()).hexdigest()


def clear_run(execution, db, row, run):
    if run.get('run_id'):
        execution.clear_run(db, run['owner'], 'protocol', str(row['task_number']), run['run_id'])


def close_in(execution, db, row, document, state, message=None, *, reason=None):
    run = document.pop('_agent_resume', {})
    previous_run = document.pop('_audit_run_id', None)
    if document.pop('_file_deliveries', None):
        document['products'] = without_file_products(document.get('products',()))
    execution.clear_conversation_lease(db, run)
    clear_run(execution, db, row, run)
    stamp = next_state_time(document['status'].get('stateChangedAt'))
    status = {'state':state,'stateChangedAt':stamp}
    if message:
        status['dataItems']=[{'type':'text','text':message}]
    document.update(id=uuid.uuid4().hex,sentAt=stamp,status=status)
    PersonalTaskRepository.save(db, row['user_id'], row['task_number'], document)
    if 'direct_peer' in row.keys() and row['direct_peer']:
        PersonalTaskRepository.settle_receipt(db, row['user_id'], row['task_number'],
                                              'interrupted' if reason == 'interrupted' else state)
    audit_outcome(document, run, reason or state, previous_run=previous_run)
    return public_result(document)


def expire_in(execution, db, row, document):
    return close_in(execution, db, row, document, 'failed', TIMEOUT_MESSAGE, reason='working_timeout')


def interrupt_in(execution, db, row, document):
    if 'direct_peer' in row.keys() and row['direct_peer']:
        return close_in(execution, db, row, document, 'failed', '执行已中断，请核对已有结果后重新发起任务', reason='interrupted')
    if work_expired(document):
        return expire_in(execution, db, row, document)
    run = document.pop('_agent_resume', {})
    started = run.get('claimed', False)
    execution.clear_conversation_lease(db, run)
    saved = execution.inspect_run(db, run['owner'], 'protocol', str(row['task_number']), run['run_id']) if run.get('run_id') else None
    read = execution.archive_reader(db, run['owner'], 'protocol', str(row['task_number']), run['run_id']) if saved else None
    if run.get('run_id') and execution.resume_safe(saved or {}, automatic=True, initial=not started, allow_question=False, read_batch=read):
        run['restart'] = True
        document['_agent_resume'] = run
        state, message = 'awaiting-input', '已保存进度，原调用者查询后将继续'
    elif saved and execution.resume_safe(saved, allow_question=False, read_batch=read):
        document['_agent_resume'] = run
        state, message = 'awaiting-input', '上次请求的自动重试已用尽，请补充要求后继续'
    else:
        clear_run(execution, db, row, run)
        document.pop('_file_deliveries',None)
        state, message = 'failed', '上一次操作缺少可安全恢复的回执，请核对已有结果后重新发起任务'
    stamp = next_state_time(document['status'].get('stateChangedAt'))
    document.update(id=uuid.uuid4().hex, sentAt=stamp, status={'state':state, 'stateChangedAt':stamp,
                    'dataItems':[{'type':'text','text':message}]})
    PersonalTaskRepository.save(db, row['user_id'], row['task_number'], document)
    audit_outcome(document, run, 'writer_interrupted')


def current_in(db, rowid, writer, run):
    row = PersonalTaskRepository.by_number(db, run['owner'], rowid)
    if row:
        doc = json.loads(row['document'])
        if (doc['status']['state']=='working' and doc['id']==writer and
                doc.get('_agent_resume',{}).get('run_id')==run['run_id']):
            return doc
    raise RunConflict('当前任务已结束或已被其他执行者接管')


def renew(execution, database, rowid, writer, run, conversation_id=None, *, work_until):
    with database.write(AccountScope(run['owner'])) as db:
        doc = current_in(db, rowid, writer, run)
        saved = doc['_agent_resume']
        current = time.time()
        saved['work_until'] = work_until
        until = current+LEASE_SECONDS
        execution.renew_conversation_lease(db, saved, run['owner'], conversation_id, until)
        PersonalTaskRepository.save(db, run['owner'], rowid, doc, until)

# 职责：保存当前任务结果，保留并发取消或超时的终态。
# 输入：rowid 和当前 working 消息 ID 固定执行者，message 为产品或状态说明。
# 结果与约束：只更新原任务，不覆盖已取消结果；成功等待 Leader 确认最多 300 秒。

def finish_in(execution, db, rowid, result, run, state, message, *, reason=None, delivery=None, files=()):
    row = PersonalTaskRepository.by_number(db, run['owner'], rowid)
    if not row:
        raise RunConflict('原任务已删除')
    current = json.loads(row['document'])
    if current['status']['state']!='working' or current['id']!=result['id']:
        return public_result(current)
    if current['_agent_resume'].get('owner') != run['owner']:
        raise RunConflict('原任务账户已改变')
    stamp = next_state_time(current['status'].get('stateChangedAt'))
    document = {**result,'id':uuid.uuid4().hex,'sentAt':stamp,'status':{'state':state,'stateChangedAt':stamp}}
    execution.clear_conversation_lease(db,current['_agent_resume'])
    if state=='awaiting-completion':
        document['_audit_run_id'] = run['run_id']
        document['products']=[{'id':uuid.uuid4().hex,'dataItems':[{'type':'text','text':message}, *files]}]
        deliveries = current.get('_file_deliveries',[]) + ([delivery] if delivery else [])
        if deliveries:
            document['_file_deliveries'] = deliveries
    else:
        document['status']['dataItems']=[{'type':'text','text':message}]
    if state=='awaiting-input':
        document['_agent_resume']={**current['_agent_resume'],**run}
        if current.get('_file_deliveries'):
            document['_file_deliveries'] = current['_file_deliveries']
    else:
        clear_run(execution, db,row,run)
    PersonalTaskRepository.save(db, run['owner'], rowid, document,
                                time.time() + 300 if state == 'awaiting-completion' else None)
    if row['direct_peer']:
        PersonalTaskRepository.settle_receipt(db, run['owner'], rowid, state)
    audit_outcome(document, run, reason or state)
    return public_result(document)


def finish(execution, database, rowid, result, run, state, message, *, reason=None):
    with database.write(AccountScope(run['owner'])) as db:
        if run.get('work_until', float('inf')) <= time.time():
            state, message, reason = 'failed', TIMEOUT_MESSAGE, 'working_timeout'
        return finish_in(execution, db,rowid,result,run,state,message,reason=reason)
