"""Persistence operations for the durable chat generation queue."""
import hashlib
import json
import time
import uuid
from fastapi import HTTPException
from avatar.files.library.delivery import material_card, visible_delivery_reply
from avatar.files.repository import FilesRepository
from avatar.conversation.repository import conversation
from avatar.conversation.jobs.pipeline import capture_authorization, validate_authorization
from avatar.conversation.loop.runtime import resume_safe
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.conversation.loop.store import RunStore
from avatar.conversation.pause_state import pending, checked, settle_terminal_usage
from avatar.conversation.tools.activity import public_event
from avatar.core.execution import current_generation

ACTIVE=('queued','running')
TERMINAL=('succeeded','failed','cancelled','indeterminate','awaiting_input')
LEASE_SECONDS = 45

from avatar.contracts.db import StatementSpec
from avatar.core.db import now


GENERATION_READY = StatementSpec('generation_claim_ready', """
    SELECT 1 FROM chat_generation_jobs WHERE state='queued' AND conversation_id<>ALL(%s::text[])
    LIMIT 1
""")
CLAIM_BATCH = StatementSpec('generation_claim_batch', """
    SELECT * FROM chat_generation_jobs WHERE state='queued' AND conversation_id<>ALL(%s::text[])
    ORDER BY created_at,queue_number LIMIT %s FOR UPDATE SKIP LOCKED
""")
START_GENERATION = StatementSpec('generation_start', """
    UPDATE chat_generation_jobs SET state='running',"authorization"=%s,updated_at=%s
    WHERE user_id=%s AND task_id=%s AND state='queued' RETURNING *
""")
HEARTBEAT_GENERATION = StatementSpec('generation_heartbeat', """
    UPDATE chat_generation_jobs SET updated_at=%s WHERE task_id=%s AND user_id=%s AND state='running'
      AND "authorization"::jsonb->>'claim_token'=%s
""")
GENERATION_STATE = StatementSpec('generation_state',
    'SELECT state FROM chat_generation_jobs WHERE task_id=%s AND user_id=%s')
RELEASE_GENERATION = StatementSpec('generation_release', """
    UPDATE chat_generation_jobs SET state='queued',updated_at=%s
    WHERE state='running' AND task_id=%s AND user_id=%s AND "authorization"::jsonb->>'claim_token'=%s
""")


FINISH_GENERATION = StatementSpec('finish_generation', 'UPDATE chat_generation_jobs SET state=%s,snapshot=%s,updated_at=%s WHERE user_id=%s AND task_id=%s')
SUBMIT_GENERATION = StatementSpec('submit_generation', 'INSERT INTO chat_generation_jobs(task_id,user_id,request_id,conversation_id,fingerprint,payload,"authorization",state,snapshot,created_at,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)')
RESUME_GENERATION = StatementSpec('resume_generation', """UPDATE chat_generation_jobs SET state='queued',"authorization"=%s,snapshot=%s,updated_at=%s
                WHERE user_id=%s AND task_id=%s""")
CLEAR_GENERATION_LEASE = StatementSpec('clear_generation_lease', 'UPDATE chat_conversations SET lease_until=to_timestamp(0) WHERE user_id=%s AND (id=%s OR parent_id=%s)')
RECORD_GENERATION = StatementSpec('record_generation', """UPDATE chat_generation_jobs SET snapshot=%s,updated_at=%s
                WHERE user_id=%s AND request_id=%s AND state='running'
                AND ("authorization"::jsonb->>'claim_token') IS NOT DISTINCT FROM %s""")
LOCK_ACTIVE_GENERATION = StatementSpec('lock_active_generation', "SELECT * FROM chat_generation_jobs WHERE user_id=%s AND request_id=%s AND state IN ('queued','running') FOR UPDATE")
GENERATION_BY_REQUEST = StatementSpec('generation_by_request', 'SELECT * FROM chat_generation_jobs WHERE user_id=%s AND request_id=%s')
ACTIVE_GENERATION = StatementSpec('active_generation', "SELECT 1 FROM chat_generation_jobs WHERE user_id=%s AND conversation_id=%s AND state IN ('queued','running')")
LOCK_RUNNING_GENERATION = StatementSpec('lock_running_generation', "SELECT * FROM chat_generation_jobs WHERE task_id=%s AND user_id=%s AND state='running' FOR UPDATE")
STALE_GENERATIONS = StatementSpec('stale_generations', """SELECT state,task_id,user_id FROM chat_generation_jobs WHERE state='running'
                AND (updated_at<to_timestamp(%s) OR "authorization"::jsonb->>'claim_token' IS NULL)
                UNION ALL (SELECT state,task_id,user_id FROM chat_generation_jobs WHERE state='queued' LIMIT 1)""")
LATEST_GENERATION = StatementSpec('latest_generation', 'SELECT * FROM chat_generation_jobs WHERE user_id=%s AND conversation_id=%s ORDER BY created_at DESC,queue_number DESC LIMIT 1')
PAUSED_GENERATION = StatementSpec('paused_generation', """SELECT 1 FROM chat_agent_pauses
                    WHERE user_id=%s AND conversation_id=%s AND COALESCE(document::jsonb->>'run_id',
                    document::jsonb #>> '{snapshot,task_id}',pause_id)=%s""")
LOCK_STALE_GENERATION = StatementSpec('lock_stale_generation', """SELECT * FROM chat_generation_jobs WHERE user_id=%s AND task_id=%s AND state='running'
                        AND (updated_at<to_timestamp(%s) OR "authorization"::jsonb->>'claim_token' IS NULL) FOR UPDATE SKIP LOCKED""")

_LOCK_GENERATION = StatementSpec('generation_lock_by_request', """
    SELECT * FROM chat_generation_jobs WHERE user_id=%s AND request_id=%s FOR UPDATE
""")
_GENERATION_BY_TASK = StatementSpec('generation_by_task', """
    SELECT * FROM chat_generation_jobs WHERE user_id=%s AND task_id=%s
""")


def lock_request(db, owner, request_id):
    return db.query_one(_LOCK_GENERATION, (owner, request_id))


def by_task(db, owner, task_id):
    return db.query_one(_GENERATION_BY_TASK, (owner, task_id))


def run_key(row):
    return (row['user_id'], 'chat', row['conversation_id'],
            json.loads(row['authorization']).get('run_id') or row['task_id'])


def current_claim(row,active=None):
    active = active or current_generation.get()
    return (not active or (active['task_id']==row['task_id'] and
            json.loads(active['authorization']).get('claim_token')==json.loads(row['authorization']).get('claim_token')))


def canonical(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def snapshot_value(raw):
    try:
        value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('Invalid snapshot')
        return value
    except (ValueError,TypeError):
        return {'reply':'','done':False,'error':'任务进度损坏，原结果未确认'}


class GenerationStore:
    def __init__(self,database):self.database=database

    @staticmethod
    def view(row,db=None):
        if row is None:return None
        value=snapshot_value(row['snapshot']);value.pop('_request',None)
        if value.get('tool_events'):
            value['tool_events'] = [public_event(event) for event in value['tool_events']]
        value.update(task_id=row['task_id'],request_id=row['request_id'],state=row['state'],conversation_id=row['conversation_id'])
        result=value.get('result')
        files=result.get('generated_files') if isinstance(result,dict) else None
        originals=[item['id'] for item in files if item.get('origin')=='material'] if isinstance(files,list) else []
        if db is not None and originals:
            live={source['id']:material_card(source) for source in FilesRepository.attachments(db, row['user_id'], originals)}
            result['generated_files']=[live[item['id']] if item.get('origin')=='material' else item for item in files
                                       if item.get('origin')!='material' or item['id'] in live]
        if isinstance(files,list) and row['state']=='succeeded' and 'reply' in result:
            result['reply']=visible_delivery_reply(result['reply'],result['generated_files'])
            value['reply']=result['reply']
        return value

    def get(self,user_id,request_id):
        with self.database.read(AccountScope(user_id)) as db:
            return self.view(db.query_one(GENERATION_BY_REQUEST, (user_id,request_id)),db)

    def latest(self,user_id,conversation_id):
        with self.database.read(AccountScope(user_id)) as db:
            latest=self.view(db.query_one(LATEST_GENERATION, (user_id,conversation_id)),db)
            if latest and latest['state'] in ACTIVE:return latest
            paused=pending(db,user_id,conversation_id)
            if paused:
                if latest and latest.get('agent_pause_id')==paused['snapshot']['agent_pause_id']:return latest
                return paused['snapshot']
            return latest if latest and latest['state']!='awaiting_input' else None

    def submit(self,user,body):
        if not body.request_id or not body.conversation_id:raise HTTPException(422,'请求和会话标识不能为空')
        fields=body.model_dump()
        if not body.question_id:
            fields.pop('question_id', None)
        if not body.agent_control:
            fields.pop('agent_pause_id');fields.pop('agent_control')
        raw=canonical(fields);fingerprint=hashlib.sha256(raw.encode()).hexdigest()
        with self.database.write(AccountScope(user['id'])) as db:
            owner = conversation(db, user['id'], body.conversation_id)
            if not owner:raise HTTPException(404,'会话不存在')
            previous=db.query_one(GENERATION_BY_REQUEST, (user['id'],body.request_id))
            if previous:
                if previous['fingerprint']!=fingerprint:raise HTTPException(409,'同一请求标识不能更改内容')
                return {'accepted':True,'request_id':body.request_id,'task_id':previous['task_id']}
            if db.query_one(ACTIVE_GENERATION, (user['id'],body.conversation_id)):raise HTTPException(409,'上一条消息仍在生成，请等待完成')
            held = checked(db,user['id'],body)
            task_id=uuid.uuid4().hex;timestamp=now()
            scope=capture_authorization(db,user['id'],body)
            if owner['platform']=='web' or held:
                previous = (held or {}).get('snapshot', {})
                scope['run_id'] = (held or {}).get('run_id') or previous.get('task_id') or previous.get('agent_pause_id') or task_id
            snapshot=canonical(dict(request_id=body.request_id,channel=body.channel,message=body.message,reply='',
                                    status='服务器已接收，等待生成',stage='queued',done=False,error='',recovered=True))
            db.execute(SUBMIT_GENERATION, (task_id,user['id'],body.request_id,body.conversation_id,fingerprint,raw,canonical(scope),'queued',snapshot,timestamp,timestamp))
        return {'accepted':True,'request_id':body.request_id,'task_id':task_id}

    def claim(self, limit=1, *, leased=False, busy=()):
        if limit <= 0:
            return []
        busy = list(busy)
        with self.database.read(ServiceScope('Check for queued chat generations')) as db:
            if not db.query_one(GENERATION_READY, (busy,)):
                return []
        claimed = []
        with self.database.write(ServiceScope('Claim queued chat generations')) as db:
            rows = db.query_all(CLAIM_BATCH, (busy, limit))
            for row in rows:
                scope = json.loads(row['authorization'])
                if leased:
                    scope['claim_token'] = uuid.uuid4().hex
                if fresh := db.query_one(START_GENERATION,
                                         (canonical(scope), now(), row['user_id'], row['task_id'])):
                    claimed.append(fresh)
        return claimed

    def heartbeat(self, jobs):
        revoked = []
        jobs = tuple(jobs)
        if not jobs:
            return revoked
        with self.database.write(ServiceScope('Renew running chat generation claims')) as db:
            for job in jobs:
                updated = db.execute(HEARTBEAT_GENERATION,
                                     (now(), job['task_id'], job['user_id'],
                                      json.loads(job['authorization'])['claim_token']))
                if not updated:
                    row = db.query_one(GENERATION_STATE, (job['task_id'], job['user_id']))
                    if not row or row['state'] != 'succeeded':
                        revoked.append(job['task_id'])
        return revoked

    def release_unstarted(self, jobs):
        jobs = tuple(jobs)
        if not jobs:
            return
        with self.database.write(ServiceScope('Return unstarted chat generation claims')) as db:
            for job in jobs:
                db.execute(RELEASE_GENERATION,
                           (now(), job['task_id'], job['user_id'],
                            json.loads(job['authorization'])['claim_token']))

    def record(self,user_id,request_id,snapshot):
        job=current_generation.get()
        if job and (job['user_id'],job['request_id'])!=(user_id,request_id):return False
        claim=json.loads(job['authorization']).get('claim_token') if job else None
        with self.database.write(AccountScope(user_id)) as db:
            row=db.execute(RECORD_GENERATION, (canonical(snapshot),now(),user_id,request_id,claim))
            if not row:return False
            if job and job.get('_source_guard'):
                validate_authorization(db,job)
        if changes := getattr(self.database, 'changes', None):
            changes.generation_committed(user_id, request_id)
        return True

    def finish(self,user_id,request_id,state,result=None,error=''):
        if state not in TERMINAL:raise ValueError('Invalid generation terminal state')
        with self.database.write(AccountScope(user_id)) as db:
            return self.finish_in(db,user_id,request_id,state,result,error)

    @staticmethod
    def finish_in(db,user_id,request_id,state,result=None,error=''):
        row=db.query_one(LOCK_ACTIVE_GENERATION, (user_id,request_id))
        if not row or not current_claim(row):return False
        snapshot=snapshot_value(row['snapshot']);snapshot.update(done=state=='succeeded',state=state,error=error,status='回答完成' if state=='succeeded' else error)
        if result:snapshot.update(reply=result.get('reply',snapshot.get('reply','')),result=result,usage=result.get('usage'))
        if state=='cancelled' and result:
            snapshot.update(status=result['reply'],stage='cancelled',agent_pause_id=None)
            for event in snapshot.get('tool_events',[]):
                if event.get('status')=='running':event['status']='interrupted'
        snapshot.pop('user_question', None)
        if state=='awaiting_input':
            if result.get('user_question'):
                snapshot['user_question'] = result['user_question']
            for event in snapshot.get('tool_events',[]):
                if event.get('status')=='running':event['status']='paused'
            snapshot.update(status=result['status'],agent_pause_id=result['agent_pause_id'],stream_retryable=result.get('stream_retryable',False),stage=state,reply=result.get('reply',''))
        db.execute(FINISH_GENERATION, (state,canonical(snapshot),now(),user_id,row['task_id']))
        if row['conversation_id']:
            if state!='awaiting_input' and json.loads(row['authorization']).get('run_id'):
                key=run_key(row)
                if state in ('failed','cancelled','indeterminate'):
                    settle_terminal_usage(db,row,key[-1])
                retained=state in ('failed','indeterminate') and db.query_one(PAUSED_GENERATION, (row['user_id'],row['conversation_id'],key[-1]))
                if not retained:RunStore.clear_in(db,*key)
            if row['state']=='running' or state=='succeeded':
                db.execute(CLEAR_GENERATION_LEASE, (row['user_id'],row['conversation_id'],row['conversation_id']))
        return True

    def interrupted_in(self,db,row):
        """Only restart a confirmed checkpoint. A queued transition also fences the old writer."""
        scope=json.loads(row['authorization'])
        state=RunStore.inspect_in(db,*run_key(row)) if scope.get('run_id') else None
        read = RunStore.archive_reader_in(db,*run_key(row)) if state else None
        safe = state and state.get('binding') and resume_safe(state,automatic=True,read_batch=read)
        if safe:
            scope.pop('claim_token',None)
            scope['resume_run']=True
            snapshot=snapshot_value(row['snapshot'])
            snapshot.update(reply='',status='从已保存的进度继续',stage='queued',done=False,error='')
            db.execute(RESUME_GENERATION, (canonical(scope),canonical(snapshot),now(),row['user_id'],row['task_id']))
            db.execute(CLEAR_GENERATION_LEASE, (row['user_id'],row['conversation_id'],row['conversation_id']))
        else:
            self.finish_in(db,row['user_id'],row['request_id'],'indeterminate',error='原请求结果未确认，请检查历史；不会自动重发')
        return bool(safe)

    def interrupted(self,job):
        with self.database.write(AccountScope(job['user_id'])) as db:
            row=db.query_one(LOCK_RUNNING_GENERATION, (job['task_id'],job['user_id']))
            if row and current_claim(row,job):
                return self.interrupted_in(db,row)
        return False

    def recover(self,active_ids=()):
        """Poll without a write lock until a running claim expires."""
        cutoff=time.time()-LEASE_SECONDS
        with self.database.read(ServiceScope('Find stale chat generations')) as db:
            rows=db.query_all(STALE_GENERATIONS, (cutoff,))
        queued=False
        for row in rows:
            if row['state']=='queued':
                queued=True
            elif row['task_id'] not in active_ids:
                with self.database.write(ServiceScope('Recover expired chat generation')) as db:
                    job=db.query_one(LOCK_STALE_GENERATION, (row['user_id'],row['task_id'],cutoff))
                    if job and self.interrupted_in(db,job):queued=True
        return queued
