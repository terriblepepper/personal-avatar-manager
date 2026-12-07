"""授权原件读取、PostgreSQL 混合检索与来源复核。"""
import asyncio
from avatar.core.execution import run_blocking
import hashlib
import json
import re
from dataclasses import replace
from avatar.core import execution
from avatar.core.database_access import account_database_access
from contextlib import aclosing, nullcontext
from fastapi import HTTPException
from langchain_core.documents import Document
from avatar.models.embedding import EmbeddingSettings,embedding_window
from avatar.rag.reading import MaterialToolResult, ReadRequest, read_has_content, read_original_tool
from avatar.rag.indexing.service import FileRag,revision
from avatar.rag.invalidation import signature
from avatar.files.library.catalog import fit_catalog, fit_text_rows
from avatar.rag.query import FileQuery, file_catalog
from avatar.rag.material_search import MaterialDiscovery
from avatar.rag.stores.repository import embedding_needed, index_inputs
from avatar.rag.access import read_scope
from avatar.profiles.repository import ProfileRepository
from avatar.files.rag_repository import rag_profile_documents, rag_selected_chat_documents, rag_live_originals
from avatar.files.library.folders import with_folder_captions


SearchMaterialRequest = FileQuery


def _read_revision(row):
    path = row.get('relative_path') or row['filename']
    return 'read:' + hashlib.sha256((revision(row)+'\0'+path).encode()).hexdigest()


class MaterialRag(FileRag):
    def __init__(self, chat, *, agent_answer=None, resources=None):
        super().__init__(chat, resources=resources)
        self.agent_answer = agent_answer


    @staticmethod
    def source_footer(context):
        if context[0].get('_omit_source_citations'):
            return ''
        sources=context[0].get('_material_sources',[])
        if not sources:return ''
        # 来源由本轮真正交给回答模型的证据生成；不把目录或未读取附件当作引用。
        rows=[]
        for source in sources:
            name=re.sub(r'[\r\n\x00-\x1f]+',' ',source['filename'])
            name=re.sub(r'([\\`*_{}\[\]()<>#!|])',r'\\\1',name)
            rows.append(name+' · '+source['type'])
        return '\n\n> 引用来源：\n'+''.join('> '+row+'  \n' for row in rows)

    def validate(self,context):
        proof=context[0].get('_rag_access')
        if not proof:return
        self._validate_revisions(proof['scope'], proof['revisions'], originals=proof.get('originals', False))

    async def validate_async(self, context):
        if context[0].get('_rag_access'):
            await run_blocking(self.validate, context)

    def _validate_revisions(self, scope, revisions, *, originals=False):
        expected = {tuple(key): value for key, value in revisions}
        rows = self.documents(*scope, file_keys=expected.keys(), revisions_only=True, originals=originals)
        fresh = {}
        for row in rows:
            key = (row['source'], row['id'])
            # Older checkpoints fingerprinted indexed fields only. New reads also pin their displayed path.
            fresh[key] = _read_revision(row) if expected[key].startswith('read:') else revision(row)
        if fresh != expected:
            raise HTTPException(409,'文件或访问权限已变化，请重发问题')

    async def search_tool(self, scope, arguments):
        plan = arguments if isinstance(arguments, FileQuery) else FileQuery.model_validate(arguments)
        catalog_filter = plan.model_copy(update={'section':'', 'page_start':None, 'page_end':None})

        def candidates():
            rows = self.documents(*scope)
            catalog = []
            visible = []
            for row in rows:
                item = file_catalog([row], plan.query)[0]
                if catalog_filter.matches(item) and self.original_available(
                    row['source'], row['user_id'], row['id'], row['size'], row.get('conversation_id')
                ):
                    visible.append(row)
                    catalog.append(item)
            return visible, catalog

        documents, catalog = await run_blocking(candidates)
        matches, notices = await self.retrieve(documents, plan.query, plan.model_copy(update={'filename':''}))
        evidence = fit_text_rows([{'text':item.page_content, **item.metadata} for item in matches], 4096, 'text')
        catalog = fit_catalog(catalog, plan.query, 2048)
        keys = {(item['source'], item['file_id']) for item in [*evidence, *catalog]}
        notices = [message for key, message in notices if key in keys]
        revisions = [((row['source'], row['id']), _read_revision(row)) for row in documents
                     if (row['source'], row['id']) in keys]
        if revisions:
            await run_blocking(self._validate_revisions, scope, revisions, originals=True)
        sources = {item['file_id']:{'file_id':item['file_id'], 'filename':item['filename'], 'type':'RAG'}
                   for item in evidence if item.get('text', '').strip()}
        return MaterialToolResult({'evidence':evidence, 'catalog':catalog, 'notices':notices},
                                  revisions, list(sources.values()))

    async def browse_tool(self, scope, request):
        rows = await run_blocking(self.documents, *scope, originals=True)
        found = await MaterialDiscovery(rows, self.retrieve).page(request)
        keys = {(item['source'], item['file_id']) for item in found['items']}
        revisions = [((row['source'], row['id']), _read_revision(row)) for row in rows
                     if (row['source'], row['id']) in keys]
        if revisions:
            await run_blocking(self._validate_revisions, scope, revisions, originals=True)
        return MaterialToolResult(found, revisions, [])

    async def read_tool(self, scope, arguments, *, vision=False, audio=False):
        request = arguments if isinstance(arguments, ReadRequest) else ReadRequest.model_validate(arguments)
        rows = await run_blocking(self.documents, *scope,
                                       file_keys={('profile', request.file_id), ('chat', request.file_id)},
                                       originals=True)
        if not rows:
            raise HTTPException(404, '资料文件不存在或未授权')
        row = rows[0]
        media_type = row.get('content_type', '')
        path = await run_blocking(self.original_path, row, row['source'])
        result, images, sounds = await read_original_tool(
            path, row['filename'],
            media_type, request, vision=vision, audio=audio)
        revisions = [((row['source'], row['id']), _read_revision(row))]
        await run_blocking(self._validate_revisions, scope, revisions, originals=True)
        sources = []
        if read_has_content(result) or images or sounds:
            sources.append({'file_id':row['id'], 'filename':row['filename'], 'type':'源文件'})
        content = {'file_id':row['id'], 'filename':row['filename'],
                   'relative_path':row.get('relative_path') or row['filename'], **result}
        return MaterialToolResult(content, revisions, sources, images, sounds)

    async def answer(self,context,message,*,progress=None,on_delta=None):
        await self.validate_async(context)
        if progress:
            for notice in dict.fromkeys(context[0].get('_workflow_notices',[])):
                if not notice.startswith('会话记忆已压缩，'):
                    progress({'type':'notice','message':notice})
        if context[0].get('_avatar_agent'):
            answer = await self.agent_answer(self, context, message, progress=progress, **({'on_delta':on_delta} if on_delta else {}))
        else:
            answer = await self.chat.model_client.generate(*context, message)
        await self.validate_async(context)
        if getattr(answer,'contact_draft',None) is not None or getattr(answer,'material_delivery',None) is not None:
            return answer
        return replace(answer,text=answer.text+self.source_footer(context),material_sources=tuple(context[0].get('_material_sources',[])))

    async def stream(self, context, message, *, progress=None):
        config = context[0]
        direct = config.get('_direct_chat')
        if not direct:
            await self.validate_async(context)
        if direct or not config.get('_avatar_agent'):
            async with aclosing(self.chat.model_client.stream(*context, message)) as source:
                async for event in source:
                    if not direct:
                        await self.validate_async(context)
                    yield event
            if not direct:
                await self.validate_async(context)
                if footer := self.source_footer(context):
                    yield {'type':'delta', 'text':footer}
            return

        events = asyncio.Queue()

        async def generate():
            delivered = 0
            digest = hashlib.sha256()

            def emit(text):
                nonlocal delivered
                delivered += len(text)
                digest.update(text.encode('utf-8', 'surrogatepass'))
                events.put_nowait({'type':'delta', 'text':text})

            def report(event):
                nonlocal delivered, digest
                if event.get('reset_reply'):
                    delivered = 0
                    digest = hashlib.sha256()
                    events.put_nowait(event)
                elif progress:
                    progress(event)

            try:
                result = await self.answer(context, message, progress=report, on_delta=emit)
                await self.validate_async(context)
                if progress:
                    progress({'type':'status', 'stage':'result_ready',
                              'message':'结果已生成'})
                if getattr(result, 'contact_draft', None) is not None:
                    events.put_nowait({'type':'contact_draft', 'document':result.contact_draft})
                if result.material_delivery is not None:
                    events.put_nowait({'type':'material_delivery', 'items':result.material_delivery})
                # Validate the provisional prefix without retaining every streamed token.
                confirmed = hashlib.sha256()
                chunk_chars = 8192
                if delivered <= len(result.text):
                    for start in range(0, delivered, chunk_chars):
                        confirmed.update(result.text[start:min(start+chunk_chars, delivered)].encode('utf-8', 'surrogatepass'))
                if delivered > len(result.text) or confirmed.digest() != digest.digest():
                    events.put_nowait({'type':'status', 'stage':'result_ready',
                                       'message':'已核实最终答复', 'reset_reply':True})
                    delivered = 0
                for start in range(delivered, len(result.text), chunk_chars):
                    events.put_nowait({'type':'delta', 'text':result.text[start:start+chunk_chars]})
                events.put_nowait({'type':'usage', 'usage':result.usage})
            finally:
                events.put_nowait(None)

        generator = asyncio.create_task(generate())
        try:
            while (event := await events.get()) is not None:
                yield event
            await generator
        finally:
            if not generator.done():
                generator.cancel()
            await asyncio.gather(generator, return_exceptions=True)

    def documents(self, owner_id, aic, session, selected, include_private, *, file_keys=None, revisions_only=False, originals=False):

        scope = execution.authorization()
        profile_ids = None if scope is None else scope.get('materials', [])
        chat_ids = None if scope is None else set(scope.get('files', []))
        public_cutoff = (scope.get('public_materials_cutoff') if scope is not None and
                         owner_id != scope.get('material_owner_id') else None)
        requested_ids = None if file_keys is None else [key for source,key in file_keys if source == 'profile']
        selected = [(item['id'], item['user_id']) for item in selected
                    if (chat_ids is None or item['id'] in chat_ids)
                    and (file_keys is None or ('chat', item['id']) in file_keys)]
        with self.database.read(read_scope()) as db:
            if ProfileRepository.public_avatar_owner(db, aic) != owner_id:
                raise HTTPException(404, '目标分身不存在')
            rows = []
            if requested_ids != [] and (profile_ids is None or profile_ids or public_cutoff):
                assets = rag_profile_documents(db, owner_id, profile_ids, requested_ids,
                                               include_private, revisions_only, public_cutoff)
                rows = with_folder_captions(db, assets, owner_id)
                for row in rows:
                    row.update(source='profile', public_only=not include_private)
            if selected:
                parent = session.get('parent_id') or session['id']
                identifiers, owners = map(list, zip(*selected, strict=True))
                chat_rows = rag_selected_chat_documents(db, parent, identifiers, owners, revisions_only)
                chats = {(row['id'], row['user_id']): dict(row, source='chat', caption=row['description']) for row in chat_rows}
                rows.extend(chats[pair] for pair in selected if pair in chats)
        if originals:
            return [row for row in rows if self.original_available(row['source'],row['user_id'],row['id'],row['size'],row.get('conversation_id'))]
        return rows

    def _query_models(self, by_owner):
        with self.database.read(read_scope()) as db:
            result = {}
            for owner,documents in by_owner.items():
                config = EmbeddingSettings.current(db, owner)
                if config.get('encrypted_key'):
                    model = self.chat.service.models.current(db, owner)
                    token = signature(config, model)
                    rows = list(documents.values())
                    need = embedding_needed(db, owner, [row['source'] for row in rows],
                                            [row['id'] for row in rows], [revision(row) for row in rows], token)
                    result[owner] = (config, token, need)
            return result

    def _live_search_keys(self, documents, *, connection=None, include_owner=False):
        if not documents:
            return set()
        columns = ([r['user_id'] for r in documents], [r['source'] for r in documents],
                   [r['id'] for r in documents], [r['sha256'] for r in documents],
                   [r.get('public_only', True) for r in documents], [r.get('conversation_id') for r in documents])
        with (nullcontext(connection) if connection is not None else self.database.read(read_scope())) as db:
            rows = rag_live_originals(db, columns)
            return {((r['owner'],r['source'],r['id']) if include_owner else (r['source'],r['id'])) for r in rows
                    if self.original_available(r['source'],r['owner'],r['id'],r['size'],r['conversation_id'])}

    def _rank_snapshot(self, by_owner, owners, vectors, queries, plan):
        candidates, notices = [], []
        with self.database.read(read_scope(),repeatable_read=True) as db:
            snapshots = {key: row for rows in by_owner.values() for key,row in rows.items()}
            live = self._live_search_keys(list(snapshots.values()),connection=db,include_owner=True)
            for uid,(_,token,_) in owners.items():
                owned = {key: row for key,row in by_owner[uid].items() if key in live}
                if not owned:
                    continue
                current = EmbeddingSettings.current(db, uid)
                model = self.chat.service.models.current(db, uid)
                current_token = signature(current, model)
                indexes = index_inputs(db, uid, list(owned.values()))
                groups = {}
                for (_,source,file_id),row in owned.items():
                    index = indexes.get((source,file_id))
                    if not index or index['status']!='ready' or index['revision']!=revision(row) or index['signature']!=current_token:
                        message = ('资料索引失败：'+index['error']+'；文件：' if index and index['status']=='failed'
                                   else '资料索引正在后台准备，可按需读取原件：')
                        notices.append(((source,file_id),message+row['filename']))
                    elif index['record_ids']:
                        groups.setdefault(index['collection'],[]).extend(index['record_ids'])
                for collection, identifiers in groups.items():
                    rows = self.store.search(uid,collection,identifiers,queries,
                        vectors.get(uid,[]) if current_token==token else [],plan,connection=db)
                    for row in rows:
                        metadata = row['metadata']
                        key = (uid,metadata['source'],metadata['file_id'])
                        if snapshot := owned.get(key):
                            candidates.append(Document(page_content=row['text'], metadata={**metadata,
                                'filename':snapshot['filename'],
                                'relative_path':snapshot.get('relative_path') or snapshot['filename']}))
        candidates.sort(key=lambda row:row.metadata['score'],reverse=True)
        return candidates[:12], list(dict.fromkeys(notices))

    async def retrieve(self,documents,query,plan=None):
        plan=plan or FileQuery(query=query)
        queries=list(dict.fromkeys([query,plan.query,*plan.alternatives]))[:3]
        by_owner = {}
        for row in documents:
            if plan.folder_matches(row):
                uid = row['user_id']
                by_owner.setdefault(uid,{})[(uid,row['source'],row['id'])] = row
        if not by_owner:
            return [], []
        owners = await run_blocking(self._query_models, by_owner)
        vectors = {}
        # 外部嵌入请求不占用数据库快照，搜索事务重新核验配置签名。
        for uid,(config,_,need) in owners.items():
            if not need:
                continue
            width=max(64,embedding_window(config)-128)
            try:
                chunks = [[text[start:start+width] for start in range(0,len(text),width)] for text in queries]
                # The viewer's scope verified index eligibility; bind the owner's query cache and usage.
                with account_database_access(uid):
                    values = await self.vectors(uid, config, [part for parts in chunks for part in parts], purpose='rag_query')
                offset = 0
                result = []
                for parts in chunks:
                    group = values[offset:offset + len(parts)]
                    result.append([sum(items) / len(group) for items in zip(*group, strict=True)])
                    offset += len(parts)
                vectors[uid] = result
            except HTTPException as error:
                if error.status_code not in (400,401,403,408,422,429,500,502,503,504):
                    raise
                # 嵌入不可用时继续使用已发布索引的全文检索分支。
                vectors[uid] = []
        return await run_blocking(self._rank_snapshot, by_owner, owners, vectors, queries,
                                  plan.model_copy(update={'folder':''}))
