"""协作发送方只在业务 PostgreSQL 保存变更命令、结果和当前状态。"""
import hashlib
import json
from datetime import datetime, timedelta, timezone

from avatar.core.db import dump, now


def _fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def record_command(db, command, context):
    key = (context.local_aic, context.peer_aic, command['id'])
    prior = db.execute("""SELECT sent_at,task_id,fingerprint FROM agent_wire_command_times
        WHERE local_aic=? AND peer_aic=? AND command_id=?""", key).fetchone()
    command = dict(command, sentAt=prior['sent_at'] if prior else now())
    fingerprint = _fingerprint(command)
    if not prior:
        db.execute("""INSERT INTO agent_wire_command_times(local_aic,peer_aic,command_id,sent_at,task_id,fingerprint)
            VALUES(?,?,?,?,?,?)""", (*key,command['sentAt'],command['taskId'],fingerprint))
    elif prior['fingerprint'] is None:
        # Older senders stored only a timestamp; verify any existing Partner receipt before binding the full command.
        receipt = db.execute("SELECT avatar_wire_reverse_fingerprint(?,?,?)", key).fetchone()[0]
        semantic = {k:command.get(k) for k in ('command','taskId','sessionId','groupId','commandParams','dataItems','mentions')}
        if prior['task_id'] not in (None,command['taskId']) or receipt is not None and receipt != _fingerprint(semantic):
            raise ValueError('Delegated command ID reused with different content')
        db.execute("""UPDATE agent_wire_command_times SET task_id=?,fingerprint=?
            WHERE local_aic=? AND peer_aic=? AND command_id=?""", (command['taskId'],fingerprint,*key))
    elif fingerprint != prior['fingerprint']:
        raise ValueError('Delegated command ID reused with different content')
    return command


def delegated(db, context, task_id, *, session_id=None):
    scope = (context.local_aic,context.peer_aic,context.group_id or '',session_id or '',task_id)
    row = db.execute("""SELECT document FROM agent_wire_delegated_results WHERE local_aic=? AND peer_aic=?
        AND group_id=? AND session_id=? AND task_id=? AND is_latest""", scope).fetchone()
    return json.loads(row[0]) if row else None


def _stamp(value):
    if isinstance(value,str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


def _changed(db, context, message):
    key = (context.local_aic,context.peer_aic,context.group_id or '',message['id'])
    prior = db.execute("""SELECT document FROM agent_wire_delegated_results
        WHERE local_aic=? AND peer_aic=? AND group_id=? AND result_id=?""", key).fetchone()
    if prior:
        if _fingerprint(json.loads(prior[0])) != _fingerprint(message):
            raise ValueError('Result ID reused with different content')
        return False
    current = delegated(db, context, message['taskId'], session_id=message.get('sessionId'))
    if not current:
        return True
    before, after = current['status'], message['status']
    if before['state'] in ('completed','canceled','failed','rejected') and after['state'] != before['state']:
        return False
    old_time, new_time = _stamp(before.get('stateChangedAt')), _stamp(after.get('stateChangedAt'))
    if old_time and new_time:
        if new_time < old_time:
            return False
        if new_time == old_time:
            sent, received = _stamp(current.get('sentAt')), _stamp(message.get('sentAt'))
            if sent and received and received < sent:
                return False
    # A polling response can refresh only its envelope while reporting the same state and products.
    return {k:v for k,v in current.items() if k not in ('id','sentAt')} != {
        k:v for k,v in message.items() if k not in ('id','sentAt')}


def record_result(database, owner_id, context, message):
    with database.connect() as db:
        if not _changed(db, context, message):
            return
    with database.connect(write=True, account_scope=owner_id) as db:
        if not _changed(db, context, message):
            return
        scope = (context.local_aic,context.peer_aic,context.group_id or '',message.get('sessionId') or '',message['taskId'])
        db.execute("""UPDATE agent_wire_delegated_results SET is_latest=FALSE WHERE local_aic=? AND peer_aic=?
            AND group_id=? AND session_id=? AND task_id=? AND is_latest""", scope)
        db.execute("""INSERT INTO agent_wire_delegated_results(local_aic,peer_aic,group_id,session_id,task_id,
            result_id,document,is_latest) VALUES(?,?,?,?,?,?,?,TRUE)""", (*scope,message['id'],dump(message)))


def prune_peer_command_times(database):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    with database.connect(write=True, account_scope='peer-command-retention') as db:
        # Keep the current snapshot as a fence for any live or retained collaboration.
        old = db.execute("""DELETE FROM agent_wire_delegated_results WHERE (local_aic,peer_aic,group_id,result_id) IN (
            SELECT r.local_aic,r.peer_aic,r.group_id,r.result_id FROM agent_wire_delegated_results r
            WHERE NOT r.is_latest AND r.document::jsonb->>'sentAt'<?
            ORDER BY r.document::jsonb->>'sentAt' LIMIT 200 FOR UPDATE OF r SKIP LOCKED)""", (cutoff,)).rowcount
        db.execute("""DELETE FROM agent_wire_delegated_results WHERE (local_aic,peer_aic,group_id,result_id) IN (
            SELECT r.local_aic,r.peer_aic,r.group_id,r.result_id FROM agent_wire_delegated_results r
            WHERE r.is_latest AND r.document::jsonb->>'sentAt'<?
            AND r.document::jsonb#>>'{status,state}' IN ('completed','canceled','failed','rejected')
            AND NOT EXISTS (SELECT 1 FROM agent_dialogues d WHERE d.id=r.task_id)
            AND NOT EXISTS (SELECT 1 FROM agent_wire_delegated_results history
                WHERE (history.local_aic,history.peer_aic,history.group_id,history.session_id,history.task_id)=
                      (r.local_aic,r.peer_aic,r.group_id,r.session_id,r.task_id) AND NOT history.is_latest)
            ORDER BY r.document::jsonb->>'sentAt' LIMIT ? FOR UPDATE OF r SKIP LOCKED)""", (cutoff,200-old))
        db.execute("""WITH expired AS (
            SELECT t.local_aic,t.peer_aic,t.command_id FROM agent_wire_command_times t
            WHERE t.sent_at<? AND NOT EXISTS (SELECT 1 FROM agent_dialogues d WHERE d.id=t.task_id)
            AND NOT EXISTS (SELECT 1 FROM agent_wire_delegated_results r WHERE r.is_latest AND
                (r.local_aic,r.peer_aic,r.task_id)=(t.local_aic,t.peer_aic,t.task_id))
            AND NOT EXISTS (SELECT 1 FROM agent_wire_receipts r
                WHERE (r.local_aic,r.peer_aic,r.command_id)=(t.peer_aic,t.local_aic,t.command_id))
            AND NOT EXISTS (SELECT 1 FROM agent_wire_results r
                WHERE (r.local_aic,r.peer_aic,r.command_id)=(t.peer_aic,t.local_aic,t.command_id))
            AND NOT EXISTS (SELECT 1 FROM agent_dialogues d WHERE t.task_id IS NULL
                AND (t.local_aic,t.peer_aic) IN ((d.own_aic,d.target_aic),(d.target_aic,d.own_aic))
                AND (d.status<>'ended' OR t.command_id IN (d.agent_checkpoint::jsonb->>'resume_wire',
                    d.agent_checkpoint::jsonb->>'unconfirmed_wire')))
            ORDER BY t.sent_at LIMIT 200 FOR UPDATE OF t SKIP LOCKED)
            DELETE FROM agent_wire_command_times t USING expired e
            WHERE (t.local_aic,t.peer_aic,t.command_id)=(e.local_aic,e.peer_aic,e.command_id)""", (cutoff,))
