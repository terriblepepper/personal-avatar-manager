"""账户隔离的有界派生缓存；只缓存成功结果，不缓存凭据或失败。"""
import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from itertools import batched
from weakref import WeakValueDictionary
import hashlib
import json
from avatar.core.db import dump,now
from avatar.core.execution import run_blocking


def fingerprint(value):return hashlib.sha256(dump(value).encode()).hexdigest()


MAX_ITEMS = 4096
MAX_BYTES = 64 * 1024 * 1024
UPSERT = """INSERT INTO model_artifact_cache(user_id,kind,signature,digest,source_hash,value,updated_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id,kind,signature,digest) DO UPDATE SET
    source_hash=excluded.source_hash, value=excluded.value, updated_at=excluded.updated_at"""


def prune(db, user_id):
    count, size = db.raw.execute("""SELECT count(*), coalesce(sum(byte_size),0)
        FROM model_artifact_cache WHERE user_id=%s""", (user_id,)).fetchone()
    if count <= MAX_ITEMS and size <= MAX_BYTES:
        return
    db.raw.execute("""WITH ranked AS (
        SELECT kind,signature,digest, row_number() OVER recent AS position,
            sum(byte_size) OVER recent AS used_bytes
        FROM model_artifact_cache WHERE user_id=%s
        WINDOW recent AS (ORDER BY updated_at DESC,kind,signature,digest ROWS UNBOUNDED PRECEDING))
        DELETE FROM model_artifact_cache c USING ranked r
        WHERE c.user_id=%s AND (c.kind,c.signature,c.digest)=(r.kind,r.signature,r.digest)
          AND (r.position>%s OR r.used_bytes>%s)""", (user_id,user_id,MAX_ITEMS,MAX_BYTES))


class ArtifactCache:
    def __init__(self,database):self.database=database;self.locks=WeakValueDictionary()

    def _read(self, user_id, kind, signature, digests):
        found = {}
        stale = []
        cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        with self.database.connect() as db:
            for group in batched(digests, 8):
                with db.raw.execute("""SELECT digest,value,updated_at FROM model_artifact_cache
                    WHERE user_id=%s AND kind=%s AND signature=%s AND digest=ANY(%s::text[])""",
                    (user_id, kind, signature, list(group))) as rows:
                    for digest, value, updated_at in rows:
                        found[digest] = json.loads(value)
                        if updated_at < cutoff:
                            stale.append(digest)
        if stale:
            with self.database.connect(write=True, account_scope=user_id) as db:
                db.raw.execute("""UPDATE model_artifact_cache SET updated_at=%s WHERE user_id=%s
                    AND kind=%s AND signature=%s AND digest=ANY(%s::text[]) AND updated_at<%s""",
                    (now(), user_id, kind, signature, stale, cutoff))
        return found

    def get(self, user_id, kind, signature, key):
        digest = fingerprint(key)
        return self._read(user_id, kind, signature, [digest]).get(digest)

    def _put_batch(self, user_id, kind, signature, pairs, source_hash=''):
        stamp = now()
        rows = []
        for key, value in pairs:
            encoded = dump(value).encode()
            if len(encoded) <= 8 * 1024 * 1024:
                rows.append((user_id, kind, signature, fingerprint(key), source_hash, encoded, stamp))
        if not rows:
            return
        with self.database.connect(write=True, account_scope=user_id) as db:
            if kind == 'parse' and not db.raw.execute("""SELECT 1 FROM attachments WHERE user_id=%s AND sha256=%s
                UNION ALL SELECT 1 FROM chat_files WHERE user_id=%s AND sha256=%s LIMIT 1""",
                (user_id, source_hash, user_id, source_hash)).fetchone():
                return
            with db.raw.cursor() as cursor:
                cursor.executemany(UPSERT, rows)
            prune(db, user_id)

    def put(self, user_id, kind, signature, key, value, source_hash=''):
        self._put_batch(user_id, kind, signature, [(key, value)], source_hash)

    async def vectors(self,user_id,config,inputs,generate,kind='vector',*,record_usage=None):
        # 完整重构使用独立缓存代次；普通增量仍复用同一代次的成功向量。
        target={key:config.get(key) for key in ('provider','api_format','base_url','model','dimensions')}
        if config.get('_cache_epoch'):target['cache_epoch']=config['_cache_epoch']
        signature=fingerprint(target)
        keys=[fingerprint(value) for value in inputs]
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
                self._put_batch(user_id, kind, signature, pairs)
                found.update(pairs)
            for start in range(0,len(items),8):
                batch=items[start:start+8];vectors=await generate([value for _,value in batch])
                # Finish caching every successful paid result before releasing these input locks.
                await run_blocking(save_batch,batch,vectors)
            return [found[key] for key in keys]
