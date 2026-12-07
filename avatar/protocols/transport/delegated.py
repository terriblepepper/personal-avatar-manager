"""协作发送方只在业务 PostgreSQL 保存变更命令、结果和当前状态。"""
import hashlib
import json
from datetime import datetime, timedelta, timezone

from avatar.contracts.db import AccountScope
from avatar.core.database_access import account_database_access
from avatar.core.db import now
from avatar.protocols.repository import WireRepository, prune_peer_receipts


def _fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def record_command(db, owner, command, context, *, reverse_fingerprint):
    key = (context.local_aic, context.peer_aic, command['id'])
    prior = WireRepository.command(db, owner, key)
    stamp = prior['sent_at'].astimezone(timezone.utc).isoformat() if prior else now()
    command = dict(command, sentAt=stamp)
    fingerprint = _fingerprint(command)
    if not prior:
        WireRepository.add_command(db, owner, key, stamp, command['taskId'], fingerprint)
    elif prior['fingerprint'] is None:
        # Older senders stored only a timestamp; verify any existing Partner receipt before binding the full command.
        receipt = reverse_fingerprint(key)
        semantic = {k:command.get(k) for k in ('command','taskId','sessionId','groupId','commandParams','dataItems','mentions')}
        if prior['task_id'] not in (None,command['taskId']) or receipt is not None and receipt != _fingerprint(semantic):
            raise ValueError('Delegated command ID reused with different content')
        WireRepository.bind_command(db, owner, key, command['taskId'], fingerprint)
    elif fingerprint != prior['fingerprint']:
        raise ValueError('Delegated command ID reused with different content')
    return command


def delegated(db, owner, context, task_id, *, session_id=None):
    scope = (context.local_aic, context.peer_aic, context.group_id or '', session_id or '', task_id)
    row = WireRepository.latest_delegated(db, owner, scope)
    return json.loads(row['document']) if row else None


def _stamp(value):
    if isinstance(value,str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.tzinfo is not None:
            return stamp
    return None


def _changed(db, owner, context, message):
    key = (context.local_aic, context.peer_aic, context.group_id or '', message['id'])
    prior = WireRepository.delegated_result(db, owner, key)
    if prior:
        if _fingerprint(json.loads(prior['document'])) != _fingerprint(message):
            raise ValueError('Result ID reused with different content')
        return False
    current = delegated(db, owner, context, message['taskId'], session_id=message.get('sessionId'))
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
    scope = AccountScope(owner_id)
    with account_database_access(owner_id):
        with database.read(scope) as db:
            if not _changed(db, owner_id, context, message):
                return
        with database.write(scope) as db:
            if not _changed(db, owner_id, context, message):
                return
            key = (context.local_aic, context.peer_aic, context.group_id or '',
                   message.get('sessionId') or '', message['taskId'])
            WireRepository.replace_delegated(db, owner_id, key, message, _stamp(message.get('sentAt')))


def prune_peer_command_times(database):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    prune_peer_receipts(database, cutoff)
