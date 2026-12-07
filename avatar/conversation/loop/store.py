"""Run-local checkpoint API and durable repository exports."""
from copy import deepcopy

from avatar.contracts.ports import RunConflict
from avatar.conversation.loop.repository import (
    BATCH_PREFIX, OWNER_STORAGE_BYTES, RunCapacity, RunStore, _CHUNK_OVERHEAD, draft_byte_limit,
)


class MemoryRunStore:
    """Run-local storage for entries without a durable checkpoint."""
    def __init__(self):
        self.state = {}
        self.chunks = {}
        self.storage_bytes = 0

    def check(self):
        pass

    def load(self):
        return deepcopy(self.state)

    def save(self, state):
        self.state = deepcopy(state)

    def migrate(self, state, keep):
        for name in self.chunks.keys() - keep:
            self.discard(name)
        self.save(state)

    def merge(self, patch, *, expected=None):
        if expected and any(self.state.get(key) != value for key, value in expected.items()):
            raise RunConflict('任务步骤已由其他执行者更新')
        self.state.update(deepcopy(patch))

    def append(self, name, offset, text, *, patch=None):
        return self._append(name, offset, text.encode('utf-8'), patch)

    def _append(self, name, offset, data, patch):
        current = self.chunks.get(name, {})
        size = sum(map(len, current.values()))
        if offset != size:
            if current.get(offset) == data:
                return size
            raise RunConflict('草稿字节游标已改变')
        if size + len(data) > draft_byte_limit(name):
            raise RunCapacity('单份草稿超过存储上限')
        if data:
            charge = len(data) + len(name.encode()) + _CHUNK_OVERHEAD
            if self.storage_bytes + charge > OWNER_STORAGE_BYTES:
                raise RunCapacity('临时草稿存储空间不足')
            self.chunks.setdefault(name, {})[offset] = data
            self.storage_bytes += charge
        if patch:
            self.merge(patch)
        return size + len(data)

    def archive(self, name, data, *, patch):
        self._append(name, 0, data, None)
        self.merge(patch)

    def read_range(self, name, start, limit):
        return b''.join(self.chunks.get(name, {}).values())[start:start + limit]

    def read(self, name):
        return b''.join(self.chunks.get(name, {}).values()).decode('utf-8')

    def discard(self, name):
        chunks = self.chunks.pop(name, {})
        self.storage_bytes -= sum(len(data) + len(name.encode()) + _CHUNK_OVERHEAD for data in chunks.values())
