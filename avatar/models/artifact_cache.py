"""账户隔离的有界派生缓存；只缓存成功结果，不缓存凭据或失败。"""
import asyncio
from collections import OrderedDict
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from itertools import batched
from threading import Lock
from weakref import WeakKeyDictionary, WeakValueDictionary
import hashlib
import json
from avatar.contracts.db import AccountScope
from avatar.core.db import dump,now
from avatar.core.execution import run_blocking
from avatar.models import repository


def fingerprint(value):return hashlib.sha256(dump(value).encode()).hexdigest()


MAX_ITEMS = 4096
MAX_BYTES = 64 * 1024 * 1024
EMBEDDING_REQUEST_BYTES = 768 * 1024


def _embedding_batches(items):
    # shortcut: request budget assumes 1 MiB upstream body limit; revisit if provider limit changes.
    batch=[]
    for item in items:
        # Compressed bytes do not bound visual tokens. Keep each image in its own request.
        if isinstance(item[1],dict):
            if batch:
                yield batch
                batch=[]
            yield [item]
            continue
        candidate=[*batch,item]
        payload={'model':'x'*160,'input':[value for _,value in candidate],'encoding_format':'float'}
        if batch and (len(candidate)>8 or
                      len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())>EMBEDDING_REQUEST_BYTES):
            yield batch
            batch=[item]
        else:
            batch=candidate
    if batch:yield batch


_samples = WeakKeyDictionary()
_samples_lock = Lock()


def prune(db, user_id, database):
    if not repository.cache_over_budget(db, user_id, MAX_ITEMS, MAX_BYTES):
        return
    with _samples_lock:
        recent = [(*key[1:], stamp) for key, stamp in _samples.get(database, {}).items()
                  if key[0] == user_id]
    repository.trim_cache(db, user_id, MAX_ITEMS, MAX_BYTES, recent)


class ArtifactCache:
    def __init__(self, database, *, parse_source_exists=None):
        self.database = database
        self.parse_source_exists = parse_source_exists
        self.locks = WeakValueDictionary()

    def _read(self, user_id, kind, signature, digests):
        found = {}
        stale = []
        stamp = datetime.now(UTC)
        cutoff = stamp - timedelta(hours=1)
        with self.database.read(AccountScope(user_id)) as db:
            for group in batched(digests, 8):
                for row in repository.cache_entries(db, user_id, kind, signature, list(group)):
                    found[row['digest']] = json.loads(row['value'])
                    if row['last_used_at'] < cutoff:
                        stale.append(row['digest'])
        if stale:
            # Keep approximate LRU recency without a write transaction on hits.
            with _samples_lock:
                recent = _samples.setdefault(self.database, OrderedDict())
                for digest in stale:
                    key = (user_id, kind, signature, digest)
                    recent[key] = max(stamp, recent.get(key, stamp))
                    recent.move_to_end(key)
                    if len(recent) > MAX_ITEMS:
                        recent.popitem(last=False)
        return found

    def get(self, user_id, kind, signature, key):
        digest = fingerprint(key)
        return self._read(user_id, kind, signature, [digest]).get(digest)

    def _put_batch(self, user_id, kind, signature, pairs, source_hash='', *, trim=True):
        stamp = now()
        rows = []
        for key, value in pairs:
            encoded = dump(value).encode()
            if len(encoded) <= 8 * 1024 * 1024:
                rows.append((user_id, kind, signature, fingerprint(key), source_hash, encoded, stamp))
        if not rows:
            return
        with self.database.write(AccountScope(user_id)) as db:
            if kind == 'parse' and (self.parse_source_exists is None or
                                    not self.parse_source_exists(db, user_id, source_hash)):
                return
            repository.store_cache_entries(db, rows)
            if trim:
                prune(db, user_id, self.database)

    def put(self, user_id, kind, signature, key, value, source_hash=''):
        self._put_batch(user_id, kind, signature, [(key, value)], source_hash)

    async def vectors(self,user_id,config,inputs,generate,kind='vector',*,record_usage=None):
        # 完整重构使用独立缓存代次；普通增量仍复用同一代次的成功向量。
        target={key:config.get(key) for key in ('provider','api_format','base_url','model','dimensions')}
        if config.get('_cache_epoch'):target['cache_epoch']=config['_cache_epoch']
        signature=fingerprint(target)
        # Unversioned image entries may have been produced by either wire format.
        keys=[fingerprint([config['_embedding_image_format'],value] if isinstance(value,dict) else value)
              for value in inputs]
        if not keys:return []
        unique_keys=sorted(set(keys))
        locks=[self.locks.setdefault((user_id,signature,key),asyncio.Lock()) for key in unique_keys]
        async with AsyncExitStack() as stack:
            for lock in locks:await stack.enter_async_context(lock)
            # Existing vector entries store the fingerprint of the already fingerprinted input.
            by_digest = {fingerprint(key): key for key in unique_keys}
            cached = await asyncio.to_thread(self._read, user_id, kind, signature, by_digest)
            found = {by_digest[digest]: vector for digest, vector in cached.items()}
            missing={}
            for key,value in zip(keys,inputs,strict=True):
                if found.get(key) is None:missing.setdefault(key,value)
            items=list(missing.items())
            def save_batch(batch,vectors):
                if record_usage is not None:record_usage()
                pairs = [(key, vector) for (key, _), vector in zip(batch, vectors, strict=True)]
                self._put_batch(user_id, kind, signature, pairs, trim=False)
                found.update(pairs)
            wrote = False
            def trim_cache():
                with self.database.write(AccountScope(user_id)) as db:
                    prune(db, user_id, self.database)
            try:
                for batch in _embedding_batches(items):
                    vectors = await generate([value for _, value in batch])
                    # Finish caching every successful paid result before releasing these input locks.
                    wrote = True
                    await run_blocking(save_batch, batch, vectors)
            finally:
                if wrote:
                    await run_blocking(trim_cache)
            return [found[key] for key in keys]
