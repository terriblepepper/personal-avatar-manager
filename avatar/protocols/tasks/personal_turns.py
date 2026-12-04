"""小镇个人任务的执行权、恢复条件和原子协议回执。"""
from datetime import datetime, timedelta
import hashlib
import json
import logging
import time
import uuid

from fastapi import HTTPException
from avatar.core.db import dump, now
from avatar.conversation.loop.runtime import resume_safe
from avatar.conversation.loop.store import RunConflict, RunStore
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
    row = db.execute("""SELECT a.last_modified_at,md5(a.profile),md5(a.acs_document),c.updated_at,k.updated_at,
        s.build_id,models.llm_revision,models.embedding_revision FROM avatar_records a JOIN users u ON u.id=a.user_id
        LEFT JOIN attachment_collections c ON c.user_id=a.user_id LEFT JOIN agent_skill_collections k ON k.user_id=a.user_id
        LEFT JOIN active_souls s ON s.user_id=a.user_id JOIN avatar_model_sources models ON models.user_id=a.user_id
        WHERE a.user_id=? AND a.aic=? AND a.identity_status='active' AND u.account_status='active'""",
        (owner, aic)).fetchone()
    if not row:
        raise ManagementTaskError(-32003, '个人分身身份当前不可用')
    return hashlib.sha256(dump(list(row)).encode()).hexdigest()


def lease_release(db, run):
    if run.get('lease'):
        db.execute('UPDATE chat_conversations SET lease_until=0 WHERE id=? AND lease_until=?', run.pop('lease'))


def clear_run(db, row, run):
    if run.get('run_id'):
        RunStore.clear_in(db, run['owner'], 'protocol', str(row['task_number']), run['run_id'])



def settle_in(db, rowid, outcome):
    db.execute('UPDATE avatar_direct_receipts SET settled=TRUE,outcome=? WHERE task_number=? AND NOT settled',
               (outcome, rowid))

def close_in(db, row, document, state, message=None, *, reason=None):
    run = document.pop('_agent_resume', {})
    previous_run = document.pop('_audit_run_id', None)
    if document.pop('_file_deliveries', None):
        document['products'] = without_file_products(document.get('products',()))
    lease_release(db, run)
    clear_run(db, row, run)
    stamp = next_state_time(document['status'].get('stateChangedAt'))
    status = {'state':state,'stateChangedAt':stamp}
    if message:
        status['dataItems']=[{'type':'text','text':message}]
    document.update(id=uuid.uuid4().hex,sentAt=stamp,status=status)
    db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=NULL WHERE task_number=?',(dump(document),row['task_number']))
    if 'direct_peer' in row.keys() and row['direct_peer']:
        settle_in(db, row['task_number'], 'interrupted' if reason=='interrupted' else state)
    audit_outcome(document, run, reason or state, previous_run=previous_run)
    return public_result(document)


def expire_in(db, row, document):
    return close_in(db, row, document, 'failed', TIMEOUT_MESSAGE, reason='working_timeout')


def interrupt_in(db, row, document):
    if 'direct_peer' in row.keys() and row['direct_peer']:
        return close_in(db, row, document, 'failed', '执行已中断，请核对已有结果后重新发起任务', reason='interrupted')
    if work_expired(document):
        return expire_in(db, row, document)
    run = document.pop('_agent_resume', {})
    started = run.get('claimed', False)
    lease_release(db, run)
    saved = RunStore.inspect_in(db, run['owner'], 'protocol', str(row['task_number']), run['run_id']) if run.get('run_id') else None
    read = RunStore.archive_reader_in(db, run['owner'], 'protocol', str(row['task_number']), run['run_id']) if saved else None
    if run.get('run_id') and resume_safe(saved or {}, automatic=True, initial=not started, allow_question=False, read_batch=read):
        run['restart'] = True
        document['_agent_resume'] = run
        state, message = 'awaiting-input', '已保存进度，原调用者查询后将继续'
    elif saved and resume_safe(saved, allow_question=False, read_batch=read):
        document['_agent_resume'] = run
        state, message = 'awaiting-input', '上次请求的自动重试已用尽，请补充要求后继续'
    else:
        clear_run(db, row, run)
        document.pop('_file_deliveries',None)
        state, message = 'failed', '上一次操作缺少可安全恢复的回执，请核对已有结果后重新发起任务'
    stamp = next_state_time(document['status'].get('stateChangedAt'))
    document.update(id=uuid.uuid4().hex, sentAt=stamp, status={'state':state, 'stateChangedAt':stamp,
                    'dataItems':[{'type':'text','text':message}]})
    db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=NULL WHERE task_number=?', (dump(document), row['task_number']))
    audit_outcome(document, run, 'writer_interrupted')


def current_in(db, rowid, writer, run):
    row = db.execute('SELECT document FROM avatar_aip_tasks WHERE task_number=?',(rowid,)).fetchone()
    if row:
        doc = json.loads(row['document'])
        if (doc['status']['state']=='working' and doc['id']==writer and
                doc.get('_agent_resume',{}).get('run_id')==run['run_id']):
            return doc
    raise RunConflict('当前任务已结束或已被其他执行者接管')


def renew_conversation(db, saved, owner, conversation_id, until):
    if conversation_id:
        if not db.execute('UPDATE chat_conversations SET lease_until=? WHERE id=? AND user_id=? AND lease_until<?',
                          (until,conversation_id,owner,time.time())).rowcount:
            raise HTTPException(409,'本会话上一条消息仍在处理，请等待完成')
    elif saved.get('lease'):
        conversation_id, previous = saved['lease']
        if not db.execute('UPDATE chat_conversations SET lease_until=? WHERE id=? AND lease_until=?',
                          (until,conversation_id,previous)).rowcount:
            raise RunConflict('原任务的会话执行权已变更')
    if conversation_id:
        saved.update(lease=[conversation_id,until],claimed=True)


def renew(database, rowid, writer, run, conversation_id=None, *, work_until):
    with database.connect(write=True, account_scope=run['owner']) as db:
        doc = current_in(db, rowid, writer, run)
        saved = doc['_agent_resume']
        current = time.time()
        saved['work_until'] = work_until
        until = current+LEASE_SECONDS
        renew_conversation(db, saved, run['owner'], conversation_id, until)
        db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=? WHERE task_number=?',(dump(doc),until,rowid))

# 职责：保存当前任务结果，保留并发取消或超时的终态。
# 输入：rowid 和当前 working 消息 ID 固定执行者，message 为产品或状态说明。
# 结果与约束：只更新原任务，不覆盖已取消结果；成功等待 Leader 确认最多 300 秒。

def finish_in(db, rowid, result, run, state, message, *, reason=None, delivery=None, files=()):
    row = db.execute('SELECT task_number,document,direct_peer FROM avatar_aip_tasks WHERE task_number=?',(rowid,)).fetchone()
    if not row:
        raise RunConflict('原任务已删除')
    current = json.loads(row['document'])
    if current['status']['state']!='working' or current['id']!=result['id']:
        return public_result(current)
    if current['_agent_resume'].get('owner') != run['owner']:
        raise RunConflict('原任务账户已改变')
    stamp = next_state_time(current['status'].get('stateChangedAt'))
    document = {**result,'id':uuid.uuid4().hex,'sentAt':stamp,'status':{'state':state,'stateChangedAt':stamp}}
    lease_release(db,current['_agent_resume'])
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
        clear_run(db,row,run)
    db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=? WHERE task_number=?',
               (dump(document),time.time()+300 if state=='awaiting-completion' else None,rowid))
    if row['direct_peer']:
        settle_in(db, rowid, state)
    audit_outcome(document, run, reason or state)
    return public_result(document)


def finish(database, rowid, result, run, state, message, *, reason=None):
    with database.connect(write=True, account_scope=run['owner']) as db:
        if run.get('work_until', float('inf')) <= time.time():
            state, message, reason = 'failed', TIMEOUT_MESSAGE, 'working_timeout'
        return finish_in(db,rowid,result,run,state,message,reason=reason)
