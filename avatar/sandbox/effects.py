"""Private sandbox intents and confirmed outputs, bound to one authorized run."""
import hashlib
import json
import re
from copy import deepcopy

from fastapi import HTTPException

from avatar.core.execution import AgentNeedsInput, check_execution
from avatar.sandbox.backend import VerifiedInput
from avatar.sandbox.https_inputs import configured_resources
from avatar.skills.policy import require_skills_enabled


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def file_versions(inputs, ids, resources=None, maximum=None):
    versions = {}
    for identifier in ids:
        item = inputs.get(identifier)
        if not item:
            raise HTTPException(409, '沙箱原件已删除或不再授权，未使用结果')
        if scan := item.get('scan'):
            digest, size, _ = scan(maximum, False)
            if resources is not None:
                def load(destination, scan=scan, expected=digest, size=size):
                    try:
                        actual, _, data = scan(size, destination)
                    except HTTPException as exc:
                        if exc.status_code == 413:
                            raise HTTPException(409, '沙箱原件大小已改变') from exc
                        raise
                    if actual != expected:
                        raise HTTPException(409, '沙箱原件版本已改变')
                    return data
                resources[item['path']] = VerifiedInput(size, load, digest)
        else:
            data = item['read']()
            size, digest = len(data), _digest(data)
            if resources is not None:
                resources[item['path']] = data
        versions[identifier] = digest
        if maximum is not None:
            maximum -= size
            if maximum < 0:
                raise HTTPException(413, '沙箱原件超出单容器存储上限')
    return versions


def https_versions(names):
    allowed = configured_resources() if names else {}
    if any(name not in allowed for name in names):
        raise HTTPException(409, '沙箱 HTTPS 资源授权已改变')
    return {name: _digest(allowed[name].encode()) for name in names}


class SandboxEffects:
    def __init__(self, store, scope, checkpoint):
        self.store = store
        self.scope = scope
        self.state = self._snapshot()
        if self.state and self.state.get('scope') != scope:
            raise HTTPException(409, '沙箱任务的账户、会话或发言人已变化')
        for effect in [*self.receipts, ((self.state or {}).get('in_flight') or {})]:
            if effect.get('sources', {}).get('skill') or effect.get('record', {}).get('skill_id'):
                require_skills_enabled()
        if self.state and self.state.get('in_flight'):
            raise AgentNeedsInput('上次沙箱操作结果未确认，已暂停等待核对', checkpoint=checkpoint)
        if self.state is None and checkpoint['sandbox_attempted']:
            raise AgentNeedsInput('此前沙箱操作缺少可核验的回执，请结束任务后重新提交', checkpoint=checkpoint)

    @property
    def receipts(self):
        return (self.state or {}).get('receipts', [])

    def claim(self, token, sources, *, invocation=None, action_kind='python'):
        check_execution()
        effect = {'token': token, 'action_kind': action_kind, 'sources': sources}
        if invocation is not None:
            effect['invocation'] = invocation
        pending = {**(self.state or {}), 'scope': self.scope, 'receipts': self.receipts, 'in_flight': effect}
        self.store.merge({'sandbox': pending}, expected={'sandbox': self.state})
        self.state = pending

    def _snapshot(self):
        if load_part := getattr(self.store, 'load_part', None):
            return load_part('sandbox')
        return self.store.load().get('sandbox')

    def check_current(self):
        if self._snapshot() != self.state:
            raise HTTPException(409, '沙箱操作已失效，未执行或使用结果')

    def abandon_unstarted(self, token):
        pending = self.state['in_flight']
        if pending['token'] != token:
            raise RuntimeError('沙箱租约与待确认操作不一致')
        cleared = {**self.state, 'in_flight': None, 'start_failures':self.state.get('start_failures', 0) + 1}
        self.store.merge({'sandbox': cleared}, expected={'sandbox': self.state})
        self.state = cleared

    def confirm(self, token, record, files, usage):
        pending = self.state['in_flight']
        if pending['token'] != token:
            raise RuntimeError('沙箱操作与待确认记录不一致')
        stored = deepcopy(record)
        # PostgreSQL jsonb cannot represent NUL or lone surrogates from script output.
        escaped = [key for key,value in stored.items() if isinstance(value,str) and re.search(r'[\x00\ud800-\udfff]',value)]
        for key in escaped:
            stored[key] = json.dumps(stored[key], ensure_ascii=True)
        receipt = {**pending, 'record': stored, 'sizes': [len(item['data']) for item in files]}
        if escaped:
            receipt['escaped'] = escaped
        if usage:
            receipt['usage'] = {k:v for k,v in usage.items() if isinstance(v,int)}
        confirmed = {**self.state, 'in_flight': None, 'receipts': [*self.receipts, receipt]}
        check_execution()
        if files:
            self.store.put_blob('sb-'+token[:32], b''.join(item['data'] for item in files),
                                patch={'sandbox': confirmed}, expected={'sandbox': self.state})
        else:
            self.store.merge({'sandbox': confirmed}, expected={'sandbox': self.state})
        self.state = confirmed

    @staticmethod
    def read_record(receipt):
        record = deepcopy(receipt['record'])
        for key in receipt.get('escaped', ()):
            record[key] = json.loads(record[key])
        for item in record.get('outputs', ()):
            item.pop('download_url', None)
        return record

    def restore(self, inputs, authorize, saved, persisted):
        results, outputs = [], []
        for receipt in self.receipts:
            authorize(receipt['sources'])
            record = self.read_record(receipt)
            files = record.get('outputs', [])
            sizes = receipt['sizes']
            if len(sizes) != len(files):
                raise RuntimeError('沙箱文件回执损坏')
            ids = {item['id'] for item in files}
            if ids & (persisted - saved):
                raise HTTPException(409, '已保存的沙箱文件被移除或过期，未恢复原件')
            if ids - saved:
                data = self.store.read_blob('sb-'+receipt['token'][:32])
                if sum(sizes) != len(data):
                    raise RuntimeError('沙箱文件回执与原件大小不符')
                offset = 0
                for item, size in zip(files, sizes):
                    identifier = item['id']
                    if identifier not in saved:
                        body = data[offset:offset+size]
                        outputs.append({'id':identifier, 'filename':item['filename'], 'data':body})
                        inputs[identifier] = {'path':f"inputs/{identifier}/{item['filename']}", 'read':lambda data=body:data}
                    offset += size
            results.append(record)
        return results, outputs
