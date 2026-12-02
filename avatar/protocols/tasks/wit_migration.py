"""Import the previous WIT runtime's task snapshots into the business database."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from wit_acps_task_runtime.store import encode

from avatar.core.db import dump, now
from avatar.protocols.tasks.personal_turns import clear_run, lease_release, without_file_products

TERMINAL = {'completed','canceled','failed','rejected'}


def migrate_wit_tasks(database):
    root = database.data_dir
    sources = [(None, root/'system_identity')]
    sources.extend((path.name, path/'identity') for path in (root/'users').glob('*') if path.is_dir())
    for owner, identity in sources:
        path = identity/'task-state'/'tasks.sqlite3'
        if path.is_file():
            if path.resolve() != root.resolve()/path.relative_to(root):
                raise ValueError('WIT 迁移路径不能包含符号链接')
            import_store(database, owner, path)


def import_store(database, owner, path):
    marker = 'wit-tasks-postgres-v1:' + ('system' if owner is None else 'personal:' + owner)
    with database.connect(write=True, account_scope=owner or marker) as pg:
        claimed = pg.execute('INSERT INTO data_migrations(name,applied_at) VALUES(?,?) ON CONFLICT DO NOTHING RETURNING name',
                             (marker,now())).fetchone()
        if not claimed:
            return
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as source:
            source.execute('BEGIN')
            for key, raw in source.execute("SELECT key,value FROM objects WHERE kind='task'"):
                original = json.loads(raw)
                local, peer, group, session, task = json.loads(key)
                scope = (local,peer,group or '',session or '',task)
                document = {k:v for k,v in original.items() if k not in ('statusHistory','commandHistory')}
                if 'sessionId' not in document:
                    document['sessionId'] = session or (uuid5(NAMESPACE_URL,key).hex if owner is None
                                                        else 'acps-' + sha256(key.encode()).hexdigest())
                interrupted = document['status']['state'] in ('accepted','working')
                if interrupted:
                    stamp = now()
                    document.update(sentAt=stamp, status={'state':'failed','stateChangedAt':stamp,'dataItems':[
                        {'type':'text','text':'上次任务已中断，请核对结果后重新发起任务'}]})
                terminal = document['status']['state'] in TERMINAL
                history = original['commandHistory']
                first = history[0]
                audit = source.execute("SELECT value FROM objects WHERE kind='audit-failure' AND key=?",(key,)).fetchone()
                pending_command = pending_state = None
                if interrupted or audit:
                    last_turn = next(cmd['id'] for cmd in reversed(history) if cmd['command'] in ('start','continue'))
                    failure = json.loads(audit[0]) if audit else {}
                    pending_command = failure.get('command_id') or last_turn
                    pending_state = 'interrupted' if interrupted or not failure.get('phase') else document['status']['state']
                if owner is None:
                    document['statusHistory'] = original.get('statusHistory', [])
                    document['commandHistory'] = history
                    if interrupted:
                        document['statusHistory'].append(document['status'])
                    if not import_system(pg, scope, first, document, terminal):
                        continue
                else:
                    party = source.execute("SELECT value FROM objects WHERE kind='personal-owner' AND key=?",(key,)).fetchone()
                    if party is None:
                        raise ValueError('待迁移个人任务缺少访客归属')
                    row = import_personal(pg, owner, scope, session, json.loads(party[0]), first, document, terminal)
                    if row is None:
                        continue
                for command in history:
                    wire_key = encode([local,peer,group,command['id']])
                    saved = source.execute("SELECT value FROM objects WHERE kind='command' AND key=?",(wire_key,)).fetchone()
                    if not saved:
                        continue
                    receipt = json.loads(saved[0])
                    pending = pending_state if command['id'] == pending_command else None
                    if owner is None:
                        pg.execute('''INSERT INTO system_management_receipts(local_aic,peer_aic,group_id,command_id,
                            session_key,task_id,operation,wire,response,pending_outcome) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
                            (*scope[:3], command['id'], *scope[3:], command['command'], receipt['wire'], dump(receipt['result']),pending))
                    else:
                        pg.execute('''INSERT INTO avatar_direct_receipts(task_number,local_aic,peer_aic,group_id,
                            command_id,fingerprint,document,operation,outcome) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING''',
                            (row,*scope[:3],command['id'],sha256(receipt['wire'].encode()).hexdigest(),
                             dump(receipt['result']),command['command'],pending))


def import_system(pg, scope, first, document, terminal):
    document['_skill'] = (first.get('commandParams') or {}).get('skillId')
    result = pg.execute('''INSERT INTO system_management_tasks(
        local_aic,peer_aic,group_id,session_key,task_id,session_id,command_id,document,deadline,finished_at)
        VALUES(?,?,?,?,?,?,?,?,NULL,?) ON CONFLICT DO NOTHING RETURNING task_id''',
        (*scope,document['sessionId'],first['id'],dump(document),document['sentAt'] if terminal else None))
    return result.fetchone() is not None


def import_personal(pg, owner, scope, session, party, first, document, terminal):
    local, peer, group, _, task = scope
    kind, visitor = party
    if kind not in ('owner','guest','public') or kind == 'owner' and visitor != owner:
        raise ValueError('待迁移个人任务归属与身份目录不一致')
    scope_peer = peer if kind == 'owner' else f'{peer}#{kind}:{visitor}'
    old = pg.execute('''SELECT task_number,document,deadline FROM avatar_aip_tasks
        WHERE local_aic=? AND peer_aic=? AND group_id=? AND session_id=? AND task_id=?''',
        (local,f'wit:{peer}#{kind}:{visitor}',group,dump(session),task)).fetchone()
    direct_scope = (local,scope_peer,group,scope[3],task)
    if pg.execute('''SELECT 1 FROM avatar_aip_tasks WHERE local_aic=? AND group_id=? AND session_id=? AND task_id=?
        AND (peer_aic=? OR direct_peer=?)''', (local,group,scope[3],task,scope_peer,peer)).fetchone():
        return None
    deadline = None
    if old:
        resource = json.loads(old['document'])
        resume = resource.get('_wit', {})
        if resume.get('owner', owner) != owner:
            raise ValueError('待迁移任务资源与所有者不一致')
        lease_release(pg, resume)
        if terminal:
            clear_run(pg, old, resume)
            document['products'] = without_file_products(document.get('products',[]))
        else:
            deadline = old['deadline']
            document['_agent_resume'] = resume
            if deliveries := resource.get('_file_deliveries'):
                document['_file_deliveries'] = deliveries
    skill = (first.get('commandParams') or {}).get('skillId')
    if old:
        pg.execute('''UPDATE avatar_aip_tasks SET peer_aic=?,session_id=?,direct_peer=?,direct_skill=?,command_id=?,
            document=?,deadline=? WHERE task_number=?''',
            (scope_peer,scope[3],peer,skill,first['id'],dump(document),deadline,old['task_number']))
        return old['task_number']
    return pg.execute('''INSERT INTO avatar_aip_tasks(local_aic,peer_aic,group_id,session_id,task_id,
        command_id,document,deadline,direct_peer,direct_skill) VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING task_number''',
        (*direct_scope,first['id'],dump(document),deadline,peer,skill)).fetchone()[0]
