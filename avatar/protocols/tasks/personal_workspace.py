"""PostgreSQL resources used by one official WIT task. Task state lives in WIT."""
import json
import time

from fastapi import HTTPException

from avatar.conversation.loop.store import RunConflict, RunStore
from avatar.core.db import dump, now
from avatar.protocols.tasks import personal_turns as turns
from avatar.protocols.tasks.visitor_quota import charge_visitor


def resource_scope(key, identity):
    local, peer, group, session, task = json.loads(key)
    kind, visitor = identity
    # The prefix isolates legacy protocol rows. The authenticated AIP sender never changes.
    scope_peer = 'wit:' + peer + '#' + kind + ':' + visitor
    return local, scope_peer, group or '', dump(session), task


def lookup(db, scope):
    return db.execute('''SELECT task_number,document,deadline FROM avatar_aip_tasks
        WHERE local_aic=? AND peer_aic=? AND group_id=? AND session_id=? AND task_id=?''', scope).fetchone()


def release_resources(service, owner, scope):
    with service.database.connect(write=True, account_scope=owner) as db:
        row = lookup(db, scope)
        if not row:
            return
        document = json.loads(row['document'])
        turns.lease_release(db, document['_wit'])
        deliveries = document.get('_file_deliveries', [])
        # The resource anchor owns the RunStore via its cascading foreign key.
        db.execute('DELETE FROM avatar_aip_tasks WHERE task_number=?', (row['task_number'],))
    service.files.discard_previous(row['task_number'], deliveries)


class PersonalWorkspace:
    def __init__(self, service, owner, scope, writer, revoked):
        self.service, self.owner, self.scope = service, owner, scope
        self.writer, self.revoked = writer, revoked

    def begin(self, question, skills, principal, work_until):
        with self.service.database.connect(write=True, account_scope=self.owner) as db:
            if self.revoked.is_set():
                raise RunConflict('任务已结束')
            row = lookup(db, self.scope)
            document = json.loads(row['document']) if row else {}
            saved = document.get('_wit', {})
            revision = turns.source_revision(db, self.owner, self.scope[0])
            if saved and (saved['sources'] != revision or saved['owner'] != self.owner):
                raise HTTPException(409, '原任务的资料或授权已改变，请重新发起任务')
            inputs = [*saved.get('inputs', []), question]
            if sum(len(text) + 8 for text in inputs) > 16000:
                raise HTTPException(422, '本任务补充内容已达上限')
            if principal is not None:
                charge_visitor(db, self.owner, self.scope[0], self.scope[1], principal['visitor_id'])
            run = dict(owner=self.owner, sources=revision, skills=skills, inputs=inputs,
                       input_id=self.writer, run_id=saved.get('run_id', self.writer), writer=self.writer,
                       automatic=False, supplement=question if len(inputs)>1 else '',
                       work_until=work_until, previous_deliveries=document.get('_file_deliveries', []))
            if 'checkpoint' in saved:
                run['checkpoint'] = saved['checkpoint']
            document.update(_wit=run, sentAt=now())
            until = time.time() + turns.LEASE_SECONDS
            if row:
                self.rowid = row['task_number']
                db.execute('UPDATE avatar_aip_tasks SET document=?, deadline=? WHERE task_number=?',
                           (dump(document), until, self.rowid))
            else:
                self.rowid = db.execute('''INSERT INTO avatar_aip_tasks
                    (local_aic,peer_aic,group_id,session_id,task_id,command_id,document,deadline)
                    VALUES(?,?,?,?,?,?,?,?) RETURNING task_number''', (*self.scope, self.writer, dump(document), until)).fetchone()[0]
            self.run = run
        self.resuming = 'checkpoint' in saved
        self.store = RunStore(self.service.database, self.owner, 'protocol', str(self.rowid),
                              run['run_id'], self.writer, self.validate)
        return run

    def current(self, db):
        row = lookup(db, self.scope)
        document = json.loads(row['document']) if row else {}
        if (self.revoked.is_set() or document.get('_wit', {}).get('writer') != self.writer
                or row['deadline'] is None or row['deadline'] <= time.time()):
            raise RunConflict('任务已结束或执行租约已过期')
        return document

    def validate(self, db):
        saved = self.current(db)['_wit']
        if saved['sources'] != turns.source_revision(db, self.owner, self.scope[0]):
            raise HTTPException(409, '原任务资料或授权已变更，请重新发起任务')
        if saved.get('lease') and not db.execute('SELECT 1 FROM chat_conversations WHERE id=? AND lease_until=?',
                                                  saved['lease']).fetchone():
            raise RunConflict('会话执行权已变更')

    def guard(self):
        with self.service.database.connect() as db:
            self.validate(db)

    def renew(self, work_until, conversation_id=None):
        with self.service.database.connect(write=True, account_scope=self.owner) as db:
            document = self.current(db)
            saved = document['_wit']
            until = time.time() + turns.LEASE_SECONDS
            turns.renew_conversation(db, saved, self.owner, conversation_id, until)
            saved['work_until'] = work_until
            db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=? WHERE task_number=?',
                       (dump(document), until, self.rowid))

    def finish(self, db, text, *, files=None, pause=None):
        self.store.check_in(db)
        document = self.current(db)
        saved = document['_wit']
        record, items = self.service.files.publish(db, self.rowid, self.owner, files)
        if record:
            document.setdefault('_file_deliveries', []).append(record)
        turns.lease_release(db, saved)
        saved.pop('writer')
        if pause:
            saved['checkpoint'] = pause.checkpoint
            if pause.usage:
                self.store.mark_usage_recorded_in(db)
        else:
            RunStore.clear_in(db, self.owner, 'protocol', str(self.rowid), self.run['run_id'])
            for field in ('run_id', 'inputs', 'checkpoint', 'previous_deliveries'):
                saved.pop(field, None)
        document['sentAt'] = now()
        db.execute('UPDATE avatar_aip_tasks SET document=?,deadline=? WHERE task_number=?',
                   (dump(document), self.run['work_until'] if pause else time.time()+300, self.rowid))
        return items
