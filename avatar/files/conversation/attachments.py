from avatar.core.user_storage import ConversationBlobs
# 模块说明：会话私有附件、受限解析、模型输入和个人资料转存；原件随会话清理，转存副本独立保留。
import asyncio
import json
import os
import uuid
from weakref import WeakValueDictionary
from contextlib import contextmanager, nullcontext
from collections import defaultdict
from fastapi import HTTPException
from avatar.contracts.db import AccountScope, PairAccountScope, ServiceScope
from avatar.core.database_access import database_access
from avatar.core.db import now
from avatar.core.execution import finish_on_cancel
from avatar.files.library.attachments import AttachmentService
from avatar.files.repository import FilesRepository
from avatar.models.repository import delete_parse_cache
from avatar.files.uploads.validation import check_chat_upload_size, inspect_file
from avatar.files.conversation.resources import ConversationResources, original_hashes, reference_count, OUTPUT_TYPES
from avatar.files.uploads.buffer import upload_buffer, upload_work, write_original, clean_removed
from avatar.files.library.folders import validate_path, renamed_filename
from avatar.files.parsing.images import jpeg_bytes
from avatar.files.word_pdfs import discard_original


# 职责：管理本人 Web 会话的文件及发送关联，不把临时文件混入个人资料库。
# 输入：database 为业务库，attachments 为可复用的个人资料文件服务。
# 结果与约束：按登录用户和会话双重授权；最多同时引用五份。
class ChatFiles(ConversationResources):
    # 职责：保存依赖并确定私有文件目录。
    # 输入：attachments 可省略，仅清理路径时无需共享解析器。
    # 结果与约束：构造不创建原件，不扫描其他账户。
    def __init__(self, database, attachments=None, *, workspace_access=None):
        self.database=database
        self.workspace_access = workspace_access
        self.attachments=attachments or AttachmentService(database, recover=False)
        self.directory=ConversationBlobs(database)
        self.promotion_locks=WeakValueDictionary()

    # 职责：确认会话属于当前用户且为可见的 Web 父会话。
    # 输入：db 为当前事务，conversation_id 来自页面选择。
    # 结果与约束：不能用子会话、协议会话或他人 ID 上传、管理附件；占用中的会话拒绝变更。
    def session(self, db, user_id, conversation_id, editable=False):
        return self.workspace_access.authorize(db, user_id, conversation_id, editable)

    @staticmethod
    def _write_scope(user_id, owner):
        return AccountScope(user_id) if user_id == owner else PairAccountScope(user_id, owner)

    def _storage_write(self, user_id, owner):
        if database_access()[0] != user_id:
            raise HTTPException(404, '会话不存在')
        if owner == user_id:
            return self.database.write(AccountScope(user_id))
        return self.database.write(ServiceScope('Edit an authorized shared chat original'), advisory_lock_key=owner)

    def require_editable(self, user_id, conversation_id):
        with self.database.read(AccountScope(user_id)) as db:
            self.session(db, user_id, conversation_id, editable=True)

    def require_owned(self, user_id, conversation_id, file_id):
        with self.database.read(AccountScope(user_id)) as db:
            return self.owned(db, user_id, conversation_id, file_id)

    def model_catalog(self, db, owner, conversation):
        owner=self.session(db, owner, conversation)["user_id"]
        cards = []
        offset = 0
        while len(cards) < 20:
            rows = FilesRepository.chat_catalog(db, owner, conversation, offset)
            cards.extend(dict(row) for row in rows if self.directory.available_in(owner,conversation,row['id'],row['size']))
            if len(rows)<20:
                break
            offset+=len(rows)
        return cards[:20]

    def discover(self, owner, conversation, query, offset, outputs=(), *, grants=None):
        # Material cards keep the library original; uploaded and generated cards live in chat_files.
        def page(db, term, start):
            staged=[{'id':item['id'],'filename':item['filename'],'origin':'generated','source':'chat',
                     'delivery_state':'staged','can_read':False}
                    for item in reversed(outputs) if item['id'] not in committed and
                    term.casefold() in (item['filename']+' '+item['id']).casefold()]
            items=staged[start:start+10]
            cursor=start+len(items)
            if cursor<len(staged):
                return {'items':items,'next_offset':cursor}
            while True:
                rows = FilesRepository.discover_chat_originals(
                    db, owner, storage_owner, conversation, term, 11, max(0, cursor-len(staged)), verified_grants,
                )
                for row in rows:
                    present = (self.attachments.directory.available(owner,row['id'],row['size']) if row['source']=='profile'
                               else self.directory.available_in(storage_owner,conversation,row['id'],row['size']))
                    if present:
                        if len(items)==10:
                            return {'items':items,'next_offset':cursor}
                        items.append({**dict(row),'delivery_state':'available','can_read':True})
                    cursor+=1
                if len(rows)<11:
                    return {'items':items,'next_offset':None}
        with self.database.read(AccountScope(owner)) as db:
            storage_owner=self.session(db,owner,conversation)['user_id']
            verified_grants = json.dumps(grants(db)) if grants is not None else None
            committed = set()
            if outputs:
                ids = [item['id'] for item in outputs]
                rows = FilesRepository.chat_originals(db, storage_owner, conversation, ids)
                committed = {row['id'] for row in rows}
            result=page(db,query.strip(),offset)
            if query.strip() and offset==0 and not result['items']:
                result=page(db,'',0)
                result['browse_instead']=True
            return result

    # 职责：以有限字段列出本人某会话的全部附件。
    # 输入：user_id/conversation_id 为已登录账户和父会话。
    # 结果与约束：不输出提取全文、原件路径或其他会话内容；提供引用、发送和转存状态。
    def list(self, user_id, conversation_id):
        with self.database.read(AccountScope(user_id)) as db:
            storage_owner=self.session(db,user_id,conversation_id)['user_id']
            rows = FilesRepository.chat_list(db, user_id, storage_owner, conversation_id)
            attachments = [row['id'] for row in rows if row['origin'] == 'attachment']
            shared = self.workspace_access.shared_attachment_ids(
                db, storage_owner, conversation_id, attachments,
            ) if attachments else set()
            items = []
            for row in rows:
                if not self.directory.available_in(storage_owner,row['conversation_id'],row['id'],row['size']):
                    continue
                item = dict(row)
                item.pop('conversation_id')
                item['shared_attachment'] = row['id'] in shared
                if item['promoted_id'] and not self.attachments.directory.available(user_id,item['promoted_id']):
                    item['promoted_id']=None
                item.update(json.loads(item.pop('animation_metadata')))
                item.update(referenced=bool(item['referenced']), download_url='/api/conversations/'+conversation_id+'/files/'+item['id'])
                items.append(item)
        return items

    # 职责：接收已限长原件并在后台线程中执行解析与入库。
    # 输入：user、conversation_id 为登录作用域，filename/data 是上传文件。
    # 结果与约束：复用个人文件格式校验与解析并发限制，不执行脚本或宏；解析时不持有数据库写锁。
    async def upload(self, user, conversation_id, filename, data, *, origin='upload', description='', source_label='本地上传',temporary=False,html_mode=None,source=None):
        # References copy an already authorized library original and retain its storage policy.
        if origin != 'reference':
            check_chat_upload_size(len(data))
        async with self.attachments.parsing:
            extension = await upload_work(inspect_file, filename, data, chat_archive=True)
            return await upload_work(self._store,user,conversation_id,filename,data,extension,origin,description,source_label,temporary,html_mode,source)

    # 职责：保存会话原件并解析文字，图片生成有尺寸限制的 JPEG 视觉输入副本。
    # 输入：格式已校验，最终事务再次核对会话与引用槽，处理并发删除或上传。
    # 结果与约束：原件 0600/目录 0700；失败清除本次文件；引用槽满时，本地上传仍可保存。
    def _store(self, user, conversation_id, filename, data, extension, origin='upload', description='', source_label='本地上传',temporary=False,html_mode=None,source=None):
        html_animation = extension in ('.html','.htm') and html_mode in ('2d','3d')
        metadata = {}
        if html_animation:
            metadata['html_mode'] = html_mode
        with self.database.read(AccountScope(user['id'])) as db:
            storage_owner=self.session(db,user['id'],conversation_id,editable=True)['user_id']
        identifier=str(uuid.uuid4())
        path=self.directory.path(storage_owner,conversation_id,identifier+'.blob',create=True)
        preview=path.with_suffix('.jpg')
        sha, md5 = write_original(path, data, extension=extension, source=source, with_md5=True)
        try:
            extracted, status = '', 'metadata_only' if extension == '.zip' else 'rag_pending'
            mime = OUTPUT_TYPES[extension]
            if mime.startswith('image/'):
                encoded=jpeg_bytes(path)
                with os.fdopen(os.open(preview,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:stream.write(encoded)
                status='vision_ready'
            with self._storage_write(user['id'], storage_owner) as db:
                if self.session(db,user['id'],conversation_id,editable=True)['user_id']!=storage_owner:
                    raise HTTPException(409,'文件工作区已改变，请重试')
                candidates = FilesRepository.chat_duplicate_candidates(db, storage_owner, conversation_id, sha)
                for candidate in candidates:
                    old_md5=candidate['md5']
                    if not old_md5 or not candidate['sha256'] or old_md5!=md5:
                        original=self.directory.path(storage_owner,conversation_id,candidate['id']+'.blob')
                        if not original.exists():continue
                        previous_sha,old_md5=original_hashes(original,candidate['size'])
                        if previous_sha!=sha:continue
                        FilesRepository.chat_digests(db, storage_owner, candidate['id'], sha, old_md5)
                        if self.attachments.refresh_file:
                            self.attachments.refresh_file(db, storage_owner, 'chat', [candidate['id']])
                    if old_md5==md5:raise HTTPException(409,'该文件已在当前会话中，无需重复引用或上传')
                referenced = not temporary and reference_count(db,storage_owner,conversation_id)<5
                if not temporary and not referenced and origin=='reference':
                    raise HTTPException(413,'同时引用文件最多五个，请先关闭不需要的引用')
                FilesRepository.store_chat_file(
                    db, identifier=identifier, owner=storage_owner, conversation=conversation_id, filename=filename,
                    mime=mime, size=len(data), extracted=extracted, status=status, created=now(),
                    origin='attachment' if temporary else origin, description=description, source_label=source_label,
                    sha=sha, md5=md5, referenced=referenced, parse_checked=True, extraction_version=1,
                    metadata=json.dumps(metadata, ensure_ascii=False),
                    expiring=temporary or self.session(db, user['id'], conversation_id)['channel'] == 'peer',
                )
                if self.attachments.register_file:
                    self.attachments.register_file(db, storage_owner, 'chat', identifier)
        except BaseException:
            discard_original(path)
            preview.unlink(missing_ok=True)
            raise
        return {'items':self.list(user['id'],conversation_id),'file_id':identifier}

    # 职责：取得本人当前会话原件，供下载、删除与转存共同使用。
    # 输入：file_id 必须归属于 user_id 和 conversation_id。
    # 结果与约束：无权限与不存在均返回 404，不授予非所有人管理员读取权限。
    def owned(self, db, user_id, conversation_id, file_id):
        return self.owned_many(db, user_id, conversation_id, [file_id])[0]

    def owned_many(self, db, user_id, conversation_id, identifiers):
        owner = self.session(db,user_id,conversation_id)['user_id']
        rows = {row['id']: row for row in FilesRepository.chat_originals(db, owner, conversation_id, identifiers)}
        result = []
        for identifier in identifiers:
            row = rows.get(identifier)
            if not row or not self.directory.available_in(owner,conversation_id,identifier,row['size']):
                raise HTTPException(404,'会话附件不存在')
            result.append(dict(row))
        return result

    # 职责：在调用方事务期间移除选中文件，并在事务失败时恢复原件。
    # 输入：rows 必须由已授权查询取得，元数据在同一事务删除。
    # 结果与约束：只删除会话原件和预览，转存后的独立个人文件不受影响；内存恢复不留下磁盘备份。
    @contextmanager
    def deleting(self, db, rows, *, workspaces=()):
        paths = []
        checksums = defaultdict(set)
        for row in rows:
            for suffix in ('.blob','.jpg'):
                paths.append(self.directory.path(row['user_id'],row['conversation_id'],row['id']+suffix))
            if self.attachments.drop_files:
                self.attachments.drop_files(db, row['user_id'], 'chat', [row['id']])
            FilesRepository.delete_chat_file(db, row['user_id'], row['id'])
            if row['sha256']:
                checksums[row['user_id']].add(row['sha256'])
        for owner, candidates in checksums.items():
            delete_parse_cache(db, owner, FilesRepository.missing_parse_sources(db, owner, candidates))
        # Callers exit the DB transaction before this context. A rollback leaves originals in place.
        yield
        clean_removed((None,path) for path in paths)
        for owner, conversation in workspaces:
            self.directory.remove_workspace(owner,conversation)

    # 职责：把会话附件复制为本人独立个人资料文件，保留会话原件直到会话删除。
    # 输入：caption 选填，visibility 默认私密；调用方持有父会话租约阻止并发删除。
    # 结果与约束：复用资料配额、说明及公开规则；失败回收新副本，重复内容禁止再次转存，不触发审核。
    async def promote(self,user,conversation_id,file_id,caption,visibility,folder='',new_name=None):
        validate_path(folder,root=True)
        async with self.promotion_locks.setdefault(user['id'],asyncio.Lock()):
            def owned():
                with self.database.read(AccountScope(user['id'])) as db:return self.owned(db,user['id'],conversation_id,file_id)
            row=await asyncio.to_thread(owned)
            filename=row['filename'] if new_name is None else renamed_filename(row['filename'],new_name)
            try:
                source_path = self.directory.path(row['user_id'],row['conversation_id'],file_id+'.blob')
                original = source_path.open('rb')
            except FileNotFoundError:
                raise HTTPException(410,'会话原件已删除或过期') from None
            created=None
            linked=False
            try:
                with original, upload_buffer(original) as data:
                    async def store_original():
                        nonlocal created
                        created=await self.attachments.upload(user,None,filename,data,caption,
                            relative_path=folder+'/'+filename if folder else '',deduplicate=True,
                            generated=row['origin']=='generated',visibility=visibility,source=(source_path,row))
                    await finish_on_cancel(store_original())
                    digest, md5 = created['sha256'], created['md5']
                def mark_promoted():
                    nonlocal linked
                    with self.database.write(self._write_scope(user['id'], row['user_id'])) as db:
                        self.owned(db,user['id'],conversation_id,file_id)
                        if row['content_type'] == 'text/html' and json.loads(row['animation_metadata']).get('html_mode') in ('2d','3d'):
                            FilesRepository.set_attachment_animation(
                                db, user['id'], created['id'], row['animation_metadata'],
                            )
                        if row['user_id']==user['id']:
                            FilesRepository.chat_digests(db, row['user_id'], file_id, digest, md5,
                                                         promoted_id=created['id'])
                        elif not row['sha256'] or not row.get('md5'):
                            FilesRepository.chat_digests(db, row['user_id'], file_id, digest, md5)
                    linked=True
                await upload_work(mark_promoted)
            except BaseException:
                if created and not linked:await upload_work(self.attachments.remove,user,created['id'])
                raise
            return {'attachment_id':created['id']}

    # 职责：读取当前启用的引用；本人会话使用持久开关，访客只使用显式发送及同目标历史，关闭的原件不会被历史带回。
    # 输入：selected 兼容旧客户端本轮 ID；persistent 仅由已核验的本人访问决定。
    # 结果与约束：跨账户/不存在 ID 返回 404，已关闭引用的旧请求返回 409；最多五份。
    def selected(self, user_id, session, selected, *, persistent=True, db=None):
        parent=session['parent_id'] or session['id']
        with (self.database.read(AccountScope(user_id)) if db is None else nullcontext(db)) as db:
            self.session(db,user_id,parent)
            current=[self.owned(db,user_id,parent,identifier) for identifier in dict.fromkeys(selected)]
            if any(not row['referenced'] or row['origin']=='attachment' for row in current):raise HTTPException(409,'文件引用已关闭，请刷新会话后重新发送')
            if persistent:
                return [row for row in FilesRepository.chat_selected(db, user_id, parent)
                        if self.directory.available_in(user_id,row['conversation_id'],row['id'],row['size'])]
            history = FilesRepository.history_references(db, user_id, parent, session['id'])

        return (current+[dict(row) for row in history if row['id'] not in selected and self.directory.available_in(user_id,row['conversation_id'],row['id'],row['size'])])[:5]

    @contextmanager
    def edit_session(self, user_id, conversation_id):
        with self.database.read(AccountScope(user_id)) as db:
            owner = self.session(db,user_id,conversation_id,editable=True)['user_id']
        with self._storage_write(user_id, owner) as db:
            if self.session(db,user_id,conversation_id,editable=True)['user_id'] != owner:
                raise HTTPException(409,'文件工作区已改变，请重试')
            yield db

    # 职责：保存本人文件的引用开关；发送成功不修改此字段，刷新或再次登录后仍保持用户选择。
    def reference_enabled(self,user_id,conversation_id,file_id,enabled):
        with self.edit_session(user_id,conversation_id) as db:
            row=self.owned(db,user_id,conversation_id,file_id)
            if row['origin']=='attachment':raise HTTPException(409,'发送附件不能设置为持续引用，请先转存到资料库')
            if enabled and not row['referenced'] and reference_count(db,row['user_id'],conversation_id)>=5:
                raise HTTPException(413,'同时引用文件最多五个')
            if FilesRepository.set_chat_reference(db, row['user_id'], file_id, enabled) and self.attachments.refresh_file:
                self.attachments.refresh_file(db, row['user_id'], 'chat', [file_id])
        return self.list(user_id,conversation_id)

    # 职责：保存会话原件的补充说明，作为无法 OCR 时的用户文字依据。
    # 输入：已认证账户、父会话、附件及最多两千字说明。
    # 结果与约束：归属和租约再次校验，不宣称说明代表文件真实内容，不改个人资料副本。
    def describe(self,user_id,conversation_id,file_id,description):
        with self.edit_session(user_id,conversation_id) as db:
            row = self.owned(db,user_id,conversation_id,file_id)
            if FilesRepository.set_chat_description(db, row['user_id'], file_id, description) and self.attachments.refresh_file:
                self.attachments.refresh_file(db, row['user_id'], 'chat', [file_id])
        return self.list(user_id,conversation_id)
