"""Durable run ownership and stream validation queries."""
import json
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock

from avatar.contracts.db import AccountScope, ServiceScope, StatementSpec
from avatar.contracts.ports import ExecutionAuthorityPort, RunConflict
from avatar.core.artifact_limits import MAX_ENVELOPE_BYTES, MAX_SOURCE_BYTES
from avatar.core.database_access import database_access
from avatar.protocols.repository import PersonalTaskRepository, WireRepository


SCOPE_ACCESS = {
    'chat': StatementSpec('run_chat_scope', 'SELECT 1 FROM chat_conversations WHERE id=%s AND user_id=%s'),
    'dialogue': StatementSpec('run_dialogue_scope',
        'SELECT 1 FROM agent_dialogues WHERE id=%s AND %s IN (user_id,target_user_id)'),
}
CURRENT_WRITER = StatementSpec('run_current_writer', """
    SELECT 1 FROM agent_loop_runs r
    WHERE r.user_id=%s AND r.id=%s AND r.writer=%s AND r.revision IN (%s,%s)
      AND avatar_account_status(r.user_id)='active'
""")
ACTIVE_LEASE = StatementSpec('run_active_lease', """
    SELECT 1 FROM chat_conversations c
    WHERE avatar_account_status(%s)='active' AND c.id=%s AND c.user_id=%s AND c.lease_until=to_timestamp(%s)
""")
PEER_TURN = StatementSpec('run_peer_turn', """
    SELECT 1 FROM agent_dialogues d
    WHERE d.id=%s AND d.status='running' AND d.revision=%s AND d.next_speaker=%s
      AND (d.accepted OR d.delivery_mode='message')
      AND CASE WHEN d.next_speaker=0 THEN d.user_id ELSE d.target_user_id END=%s
      AND avatar_account_status(d.user_id)='active' AND avatar_account_status(d.target_user_id)='active'
""")


@dataclass(frozen=True, slots=True)
class ConversationLeaseAuthority:
    target_id: str
    conversation_id: str
    user_id: str
    lease: float

    def verify(self, session):
        if not session.query_one(ACTIVE_LEASE, (self.target_id, self.conversation_id, self.user_id, self.lease)):
            raise RunConflict('原任务已停止')


@dataclass(frozen=True, slots=True)
class PeerTurnAuthority:
    owner: str
    task_id: str
    revision: int
    speaker: int
    session_id: str
    wire_key: tuple[str, str, str] | None

    def verify(self, session):
        if not session.query_one(PEER_TURN, (self.task_id, self.revision, self.speaker, self.owner)):
            raise RunConflict('分身任务状态或当前发言方已变化')
        if self.wire_key and not WireRepository.run_working(session, self.owner, self.wire_key, self.task_id, self.session_id):
            raise RunConflict('分身协议命令已停止')


RUN_STATE = StatementSpec('run_state',
    'SELECT state FROM agent_loop_runs WHERE user_id=%s AND scope=%s AND scope_id=%s AND run_id=%s')
RUN_ARCHIVE = StatementSpec('run_archive', """
    SELECT string_agg(convert_from(c.content, 'UTF8'), '' ORDER BY c.start_byte) AS content
    FROM agent_loop_runs r JOIN agent_loop_chunks c ON c.user_id=r.user_id AND c.run=r.id
    WHERE r.user_id=%s AND r.scope=%s AND r.scope_id=%s AND r.run_id=%s AND c.draft=%s AND NOT c.is_binary
""")
REMOVE_RUN = StatementSpec('run_remove',
    'DELETE FROM agent_loop_runs WHERE user_id=%s AND scope=%s AND scope_id=%s AND run_id=%s')

REMOVE_SCOPE = StatementSpec('run_scope_clear',
    'DELETE FROM agent_loop_runs WHERE user_id=%s AND scope=%s AND scope_id=%s')


OBSERVE_WRITER = StatementSpec('run_observe_writer',
    'SELECT 1 FROM agent_loop_runs WHERE user_id=%s AND id=%s AND writer=%s AND revision IN (%s,%s)')
LOCK_WRITER = StatementSpec('run_lock_writer', """
    SELECT 1 FROM agent_loop_runs WHERE user_id=%s AND id=%s AND writer=%s AND revision IN (%s,%s) FOR UPDATE
""")
MARK_RECORDED_USAGE = StatementSpec('run_mark_recorded_usage', """
    UPDATE agent_loop_runs SET state=state-'usage',revision=revision+1,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND state->'usage' IS NOT NULL RETURNING revision
""")
FENCE_RECORDED_USAGE = StatementSpec('run_fence_recorded_usage', """
    UPDATE agent_loop_runs SET state=state-'usage',revision=revision+1,
      retired_writers=array_append(retired_writers,writer),writer=gen_random_uuid()::text,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND scope=%s AND scope_id=%s AND run_id=%s
""")


PRUNE_RUNS = StatementSpec('run.prune', """
    WITH expired AS (
        SELECT r.user_id,r.id FROM agent_loop_runs r WHERE updated_at<now()-interval '7 days' AND (
            (r.scope='chat' AND EXISTS (SELECT 1 FROM chat_generation_jobs j WHERE j.user_id=r.user_id AND j.task_id=r.run_id
                AND j.state IN ('succeeded','failed','cancelled','indeterminate'))
             AND NOT EXISTS (SELECT 1 FROM chat_generation_jobs j WHERE j.user_id=r.user_id AND j.conversation_id=r.chat_id
                AND j.state IN ('running','queued'))
             AND NOT EXISTS (SELECT 1 FROM chat_agent_pauses p WHERE p.user_id=r.user_id AND p.conversation_id=r.chat_id))
            OR EXISTS (SELECT 1 FROM agent_dialogues d WHERE r.user_id IN (d.user_id,d.target_user_id) AND d.id=r.dialogue_id AND d.status='ended')
            OR avatar_aip_task_terminal(r.user_id,r.protocol_id))
        ORDER BY r.updated_at LIMIT 10 FOR UPDATE OF r SKIP LOCKED)
        DELETE FROM agent_loop_runs r USING expired WHERE (r.user_id,r.id)=(expired.user_id,expired.id)
""")
ACQUIRE_RUN = StatementSpec('acquire_run', """
    INSERT INTO agent_loop_runs AS current_run(user_id,scope,scope_id,run_id,writer,chat_job)
    VALUES(%s,%s,%s,%s,%s,(SELECT task_id FROM chat_generation_jobs WHERE task_id=%s AND user_id=%s AND conversation_id=%s))
    ON CONFLICT(user_id,scope,scope_id,run_id) DO UPDATE SET writer=excluded.writer,
    revision=current_run.revision+1, updated_at=now(),
    retired_writers=array_append(current_run.retired_writers,current_run.writer)
    WHERE excluded.writer<>current_run.writer AND NOT (excluded.writer=ANY(current_run.retired_writers))
    RETURNING id,revision,state
""")
ADVANCE_RUN_REVISION = StatementSpec('advance_run_revision',
    'UPDATE agent_loop_runs SET revision=revision+1,updated_at=now() WHERE user_id=%s AND id=%s RETURNING revision')
LOAD_RUN = StatementSpec('load_run',
    'SELECT state FROM agent_loop_runs WHERE user_id=%s AND id=%s')
LOAD_RUN_PART = StatementSpec('load_run_part', """
    SELECT state -> %s::text AS part FROM agent_loop_runs
    WHERE user_id=%s AND id=%s AND writer=%s AND revision IN (%s,%s)
""")
SAVE_RUN = StatementSpec('save_run',
    'UPDATE agent_loop_runs SET state=%s::jsonb WHERE user_id=%s AND id=%s')
REPLACE_RUN_DRAFTS = StatementSpec('replace_run_drafts', """
    WITH removed AS (DELETE FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND NOT (draft=ANY(%s::text[]))
        RETURNING octet_length(content)+octet_length(draft)+%s AS charge)
    UPDATE agent_loop_runs SET state=%s::jsonb,
        storage_bytes=storage_bytes-(SELECT coalesce(sum(charge),0) FROM removed) WHERE user_id=%s AND id=%s
""")
PATCH_RUN = StatementSpec('patch_run',
    'UPDATE agent_loop_runs SET state=state || %s::jsonb WHERE user_id=%s AND id=%s')
READ_LAST_RUN_CHUNK = StatementSpec('read_last_run_chunk', """
    SELECT start_byte+octet_length(content) AS end_byte,is_binary FROM agent_loop_chunks
    WHERE user_id=%s AND run=%s AND draft=%s ORDER BY start_byte DESC LIMIT 1
""")
MATCH_EXISTING_RUN_CHUNK = StatementSpec('match_existing_run_chunk', """
    SELECT 1 FROM agent_loop_chunks
    WHERE user_id=%s AND run=%s AND draft=%s AND start_byte=%s AND content=%s
""")
MEASURE_OWNER_RUN_STORAGE = StatementSpec('measure_owner_run_storage',
    'SELECT COALESCE(sum(storage_bytes),0) AS used FROM agent_loop_runs WHERE user_id=%s')
INSERT_RUN_CHUNKS = StatementSpec('insert_run_chunks',
    'INSERT INTO agent_loop_chunks(user_id,run,draft,start_byte,content,is_binary) VALUES(%s,%s,%s,%s,%s,%s)')
CHARGE_OWNER_RUN_STORAGE = StatementSpec('charge_owner_run_storage',
    'UPDATE agent_loop_runs SET storage_bytes=storage_bytes+%s WHERE user_id=%s AND id=%s')
READ_RUN_BLOB = StatementSpec('read_run_blob',
    'SELECT is_binary,content FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND draft=%s AND start_byte=0')
READ_RUN_DRAFT = StatementSpec('read_run_draft', """
    SELECT substring(content FROM greatest(1,(%s-start_byte+1)::int)) AS content
    FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND draft=%s AND start_byte>=(
        SELECT max(start_byte) FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND draft=%s AND start_byte<=%s)
    ORDER BY start_byte
""")
READ_RUN_RANGE = StatementSpec('read_run_range', """
    SELECT substring(content FROM greatest(0,%s-start_byte)::int+1
        FOR (%s-greatest(%s,start_byte))::int) AS content
    FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND draft=%s AND NOT is_binary AND start_byte < %s
    AND start_byte >= (SELECT max(start_byte) FROM agent_loop_chunks
        WHERE user_id=%s AND run=%s AND draft=%s AND start_byte<=%s) ORDER BY start_byte
""")
DISCARD_RUN_DRAFT = StatementSpec('discard_run_draft', """
    WITH removed AS (DELETE FROM agent_loop_chunks WHERE user_id=%s AND run=%s AND draft=%s
        RETURNING octet_length(content)+octet_length(draft)+%s AS charge)
    UPDATE agent_loop_runs SET storage_bytes=storage_bytes-(SELECT coalesce(sum(charge),0) FROM removed)
    WHERE user_id=%s AND id=%s
""")


class RunCapacity(ValueError):
    """The draft or account storage limit has been reached."""


_UNSEEN = object()
BATCH_PREFIX = 'react-batch-'
# Provider fragments, assembled arguments and a repaired base may coexist with visible text and a finished artifact.
OWNER_STORAGE_BYTES = 4 * MAX_ENVELOPE_BYTES + 2 * MAX_SOURCE_BYTES
_CHUNK_OVERHEAD = 256


def draft_byte_limit(name, binary=False):
    return MAX_ENVELOPE_BYTES if not binary and name.startswith(BATCH_PREFIX) else MAX_SOURCE_BYTES


def run_access_scope(database, owner):
    actor, privileged = database_access()
    if privileged or (actor is None and database.service_pool is None):
        return ServiceScope('Access an authorized execution checkpoint')
    return AccountScope(owner)


class RunStore:
    def __init__(self, database, owner, scope, scope_id, run_id, writer, validate=None, *, stream_scope: ExecutionAuthorityPort | None = None):
        if (scope != 'protocol' and scope not in SCOPE_ACCESS) or not all(isinstance(s, str) and s for s in (owner, scope_id, run_id, writer)):
            raise ValueError('无效的分身任务标识')
        self.database, self.owner, self.scope, self.scope_id = database, owner, scope, scope_id
        self.run_id, self.writer, self.validate = run_id, writer, validate
        self.stream_scope = stream_scope
        self._key = (owner, scope, scope_id, run_id)
        self._id = self._revision = self._settlement_revision = None
        self._gate = RLock()

    @staticmethod
    def inspect_in(db, owner, scope, scope_id, run_id):
        row = db.query_one(RUN_STATE, (owner, scope, scope_id, run_id))
        return row['state'] if row else None

    @staticmethod
    def archive_reader_in(db, owner, scope, scope_id, run_id):
        def read(name):
            return db.query_one(RUN_ARCHIVE, (owner, scope, scope_id, run_id, name))['content']

        return read

    @staticmethod
    def clear_in(db, owner, scope, scope_id, run_id):
        db.execute(REMOVE_RUN, (owner, scope, scope_id, run_id))

    @staticmethod
    def mark_usage_recorded_for_in(db, owner, scope, scope_id, run_id):
        # A business-side terminal reconciliation may preserve the draft, but must revoke its former writer.
        db.execute(FENCE_RECORDED_USAGE, (owner, scope, scope_id, run_id))

    def mark_usage_recorded_in(self, db):
        self.check_in(db)
        row = db.query_one(MARK_RECORDED_USAGE, (self.owner, self._id))
        if row:
            # The business transaction owns the commit; accept its old fence if the ledger insert rolls back.
            self._settlement_revision = row['revision']

    @staticmethod
    def clear_scope_in(db, owner, scope, scope_id):
        db.execute(REMOVE_SCOPE, (owner, scope, scope_id))

    @staticmethod
    def prune_in(db):
        # A paused or running owner keeps its drafts even if the last append was long ago.
        return db.execute(PRUNE_RUNS)

    def _scope_visible(self, db):
        if self.scope == 'protocol':
            return PersonalTaskRepository.run_visible(db, self.owner, self.scope_id)
        return db.query_one(SCOPE_ACCESS[self.scope], (self.scope_id, self.owner)) is not None

    def _authorize(self, db):
        if not self._scope_visible(db):
            raise RunConflict('任务作用域已失效')
        if self.validate is not None and self.validate(db) is False:
            raise RunConflict('任务执行权限已改变')

    def acquire(self, *, expected=_UNSEEN):
        with self._gate:
            if self._id is not None:
                state = self.load()
                if expected is not _UNSEEN and state != expected:
                    raise RunConflict('原任务执行状态已改变')
                return state
            with self.database.write(run_access_scope(self.database, self.owner), advisory_lock_key=self.owner) as db:
                self._authorize(db)
                if expected is not _UNSEEN and self.inspect_in(db, *self._key) != expected:
                    raise RunConflict('原任务执行状态已改变')
                chat_job = self.run_id if self.scope == 'chat' else None
                row = db.query_one(ACQUIRE_RUN, (*self._key, self.writer, chat_job, self.owner, self.scope_id))
            if row is None:
                raise RunConflict('旧执行者不能重新领取任务')
            self._id, self._revision = row['id'], row['revision']
            return row['state']

    def check_in(self, db):
        self._authorize(db)
        if not db.query_one(LOCK_WRITER,
                            (self.owner, self._id, self.writer, self._revision, self._settlement_revision)):
            raise RunConflict('任务已结束或已由其他执行者接管')

    @contextmanager
    def _read(self):
        with self._gate, self.database.read(run_access_scope(self.database, self.owner), repeatable_read=True) as db:
            self._authorize(db)
            if not db.query_one(OBSERVE_WRITER,
                                (self.owner, self._id, self.writer, self._revision, self._settlement_revision)):
                raise RunConflict('任务已结束或已由其他执行者接管')
            yield db

    @contextmanager
    def _write(self):
        with self._gate:
            with self.database.write(run_access_scope(self.database, self.owner), advisory_lock_key=self.owner) as db:
                self.check_in(db)
                yield db
                revision = db.query_one(ADVANCE_RUN_REVISION, (self.owner, self._id))['revision']
            self._revision = revision
            self._settlement_revision = None

    def check(self):
        with self._read():
            pass

    def check_writer(self, authority: ExecutionAuthorityPort | None = None):
        with self._gate, self.database.read(run_access_scope(self.database, self.owner), repeatable_read=True) as session:
            if not self._scope_visible(session):
                raise RunConflict('任务作用域已失效')
            if not session.query_one(CURRENT_WRITER,
                                     (self.owner, self._id, self.writer, self._revision, self._settlement_revision)):
                raise RunConflict('任务已结束或已由其他执行者接管')
            if self.stream_scope:
                self.stream_scope.verify(session)
            if authority:
                authority.verify(session)

    def load(self):
        with self._read() as db:
            return db.query_one(LOAD_RUN, (self.owner, self._id))['state']

    def load_part(self, key):
        # This observation ends before external I/O; claim and confirm still lock and compare in their write transactions.
        with self._gate, self.database.read(run_access_scope(self.database, self.owner), repeatable_read=True) as db:
            self._authorize(db)
            row = db.query_one(LOAD_RUN_PART,
                (key, self.owner, self._id, self.writer, self._revision, self._settlement_revision))
            if row is None:
                raise RunConflict('任务已结束或已由其他执行者接管')
            return row['part']

    @staticmethod
    def _json(value):
        if not isinstance(value, dict):
            raise ValueError('任务状态必须是对象')
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)

    def save(self, state):
        with self._write() as db:
            db.execute(SAVE_RUN, (self._json(state), self.owner, self._id))

    def migrate(self, state, keep):
        with self._write() as db:
            db.execute(REPLACE_RUN_DRAFTS,
                       (self.owner, self._id, sorted(keep), _CHUNK_OVERHEAD, self._json(state), self.owner, self._id))

    def _patch(self, db, patch):
        if patch is not None:
            db.execute(PATCH_RUN, (self._json(patch), self.owner, self._id))

    def _expect(self, db, expected):
        if expected is not None:
            state = db.query_one(LOAD_RUN, (self.owner, self._id))['state']
            if any(state.get(k) != v for k, v in expected.items()):
                raise RunConflict('任务步骤已由其他执行者更新')

    def merge(self, patch, *, expected=None):
        with self._write() as db:
            self._expect(db, expected)
            self._patch(db, patch)

    @staticmethod
    def _draft(name):
        if not isinstance(name, str) or not name or len(name.encode()) > 256:
            raise ValueError('无效的草稿标识')
        return name

    def _last(self, db, name):
        return db.query_one(READ_LAST_RUN_CHUNK, (self.owner, self._id, self._draft(name)))

    def size(self, draft_id):
        with self._read() as db:
            last = self._last(db, draft_id)
            return last['end_byte'] if last else 0

    def _append(self, name, offset, data, binary, patch, expected=None):
        if type(offset) is not int or offset < 0:
            raise RunConflict('无效的草稿字节游标')
        with self._write() as db:
            last = self._last(db, name)
            size = last['end_byte'] if last else 0
            self._expect(db, expected)
            if last and (offset < size or binary or last['is_binary']):
                same = last['is_binary'] == binary and db.query_one(MATCH_EXISTING_RUN_CHUNK, (self.owner, self._id, name, offset, data))
                if same:
                    return size
                raise RunConflict('已提交的草稿分片不同')
            if offset != size:
                raise RunConflict('草稿字节游标已改变')
            if not data and not binary:
                return size
            if size + len(data) > draft_byte_limit(name, binary):
                raise RunCapacity('工具参数封装过大' if not binary and name.startswith(BATCH_PREFIX) else '单份草稿超过 100 MiB')
            self._write_chunks(db, name, [(offset, data)], binary)
            self._patch(db, patch)
            return size + len(data)

    def _write_chunks(self, db, name, chunks, binary):
        charge = sum(len(data) + len(name.encode()) + _CHUNK_OVERHEAD for _, data in chunks)
        used = db.query_one(MEASURE_OWNER_RUN_STORAGE, (self.owner,))['used']
        if used + charge > OWNER_STORAGE_BYTES:
            raise RunCapacity('账户临时草稿存储空间不足')
        db.executemany(INSERT_RUN_CHUNKS,
                       [(self.owner, self._id, name, offset, data, binary) for offset, data in chunks])
        db.execute(CHARGE_OWNER_RUN_STORAGE, (charge, self.owner, self._id))

    def archive(self, name, data, *, patch):
        if len(data) > draft_byte_limit(self._draft(name)):
            raise RunCapacity('单份回执超过 100 MiB')
        # The reference and its independently pageable rows commit under the same writer fence.
        chunks = []
        start = 0
        while start < len(data):
            end = min(start + 256 * 1024, len(data))
            while end < len(data) and data[end] & 0xc0 == 0x80:
                end -= 1
            chunks.append((start, data[start:end]))
            start = end
        with self._write() as db:
            last = self._last(db, name)
            if not last and chunks:
                self._write_chunks(db, name, chunks, False)
            elif last and (last['end_byte'] != len(data) or last['is_binary']):
                raise RunConflict('已归档回执的内容不一致')
            self._patch(db, patch)

    def append(self, draft_id, offset, text, *, patch=None):
        return self._append(draft_id, offset, text.encode('utf-8'), False, patch)

    def put_blob(self, name, data, *, patch=None, expected=None):
        if not isinstance(data, bytes):
            raise TypeError('工具输出必须是 bytes')
        self._append(name, 0, data, True, patch, expected)

    def read_blob(self, name):
        with self._read() as db:
            row = db.query_one(READ_RUN_BLOB,
                             (self.owner, self._id, self._draft(name)))
            if not row or not row['is_binary']:
                raise RunConflict('工具输出不存在')
            return row['content']

    def _text(self, draft_id, limit):
        with self._read() as db:
            last = self._last(db, draft_id)
            if not last:
                return ''
            if last['is_binary']:
                raise RunConflict('此草稿是二进制工具输出')
            start = 0 if limit is None else max(0, last['end_byte'] - limit)
            rows = db.query_all(READ_RUN_DRAFT, (start, self.owner, self._id, draft_id, self.owner, self._id, draft_id, start))
            # Every chunk is valid UTF-8; a byte-limited tail can start inside one character.
            return b''.join(row['content'] for row in rows).decode('utf-8', errors='ignore' if start else 'strict')

    def read_range(self, name, start, limit):
        if type(start) is not int or type(limit) is not int or start < 0 or not 0 < limit <= draft_byte_limit(self._draft(name)):
            raise ValueError('无效的回执读取范围')
        end = start + limit
        with self._read() as db:
            rows = db.query_all(READ_RUN_RANGE,
                (start,end,start,self.owner,self._id,self._draft(name),end,self.owner,self._id,name,start))
            return b''.join(row['content'] for row in rows)

    def read(self, draft_id):
        return self._text(draft_id, None)

    def tail(self, draft_id, limit):
        if type(limit) is not int or limit < 0:
            raise ValueError('无效的草稿尾段长度')
        return self._text(draft_id, limit)

    def discard(self, draft_id):
        with self._write() as db:
            db.execute(DISCARD_RUN_DRAFT, (self.owner, self._id, self._draft(draft_id), _CHUNK_OVERHEAD, self.owner, self._id))

    def clear(self):
        with self._gate, self.database.write(run_access_scope(self.database, self.owner), advisory_lock_key=self.owner) as db:
            self.check_in(db)
            self.clear_in(db, *self._key)



PEER_SESSION_SETTINGS = StatementSpec('peer_run_session_settings', """
    SELECT resource_conversation_id FROM agent_session_members WHERE session_id=%s AND user_id=%s AND NOT hidden
""")
PEER_TASK_SETTINGS = StatementSpec('peer_run_task_settings', """
    SELECT resource_conversation_id FROM agent_task_members WHERE task_id=%s AND user_id=%s AND NOT hidden
""")
PEER_SOURCE_VERSION = StatementSpec('peer_run_source_version', """
    SELECT c.tools_config,m.cleared_through,models.llm_checksum,models.embedding_checksum
    FROM chat_conversations c
    JOIN agent_session_members m ON m.user_id=c.user_id AND m.session_id=%s
    JOIN LATERAL avatar_model_fences(ARRAY[c.user_id]) models ON true
    WHERE c.id=%s AND c.user_id=%s
""")



def peer_source_version_row(db, owner, task, workspace):
    session_id = task['session_id']
    if task['delivery_mode'] == 'message':
        settings = db.query_one(PEER_SESSION_SETTINGS, (session_id, owner))
    else:
        settings = db.query_one(PEER_TASK_SETTINGS, (task['id'], owner))
    return db.query_one(PEER_SOURCE_VERSION, (
        session_id, settings['resource_conversation_id'] if settings else workspace, owner,
    ))
