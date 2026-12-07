# 模块说明：会话资源引用及生成文件落盘；复用会话文件表、下载接口和删除事务。
from contextlib import contextmanager
import os
import hashlib
import json
from pathlib import Path, PurePosixPath
import uuid
from fastapi import HTTPException
from avatar.contracts.db import AccountScope
from avatar.core.db import now
from avatar.files.uploads.validation import TYPES, is_zip_archive
from avatar.core.artifact_limits import MAX_SOURCE_BYTES
from avatar.files.uploads.buffer import store_word_pdf, upload_buffer, upload_work
from avatar.files.word_pdfs import WORD_SUFFIXES
from avatar.files.library.folders import validate_path, with_folder_caption
from avatar.files.library.public import PublicMaterials
from avatar.files.repository import FilesRepository
from avatar.files.library_repository import attachment_page, folder_page
from avatar.files.parsing.images import jpeg_bytes

OUTPUT_TYPES = {**TYPES, '.zip': 'application/zip'}

# A shared file records the storage owner's promotion; each viewer sees their own matching original.
PROMOTED_ID = """(SELECT a.id FROM attachments a WHERE a.user_id=?
    AND (a.id=f.promoted_id OR (f.sha256<>'' AND a.sha256=f.sha256))
    ORDER BY (a.id IS NOT DISTINCT FROM f.promoted_id) DESC,a.created_at,a.id LIMIT 1)"""


def original_hashes(path, size, destination=None):
    sha, md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    remaining = size
    with path.open('rb') as source:
        if os.fstat(source.fileno()).st_size != size:
            raise HTTPException(409,'会话原件大小已改变')
        while remaining:
            chunk = source.read(min(remaining,1024*1024))
            if not chunk:
                raise HTTPException(409,'会话原件不完整')
            remaining -= len(chunk)
            sha.update(chunk)
            md5.update(chunk)
            if destination is not None:
                destination.write(chunk)
        if source.read(1):
            raise HTTPException(409,'会话原件大小已改变')
    return sha.hexdigest(), md5.hexdigest()


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def scan_input(stream, maximum, *, keep=False, expected=None, cache=None):
    stamp = file_stamp(os.fstat(stream.fileno()))
    size = stamp[2]
    if maximum is not None and size > maximum:
        raise HTTPException(413, '沙箱原件超出单容器存储上限')
    if keep is False and cache is not None and stamp in cache:
        digest = cache[stamp]
        if expected and digest != expected:
            raise HTTPException(409, '沙箱原件已改变')
        return digest, size, None
    if keep is True:
        data = stream.read(size + 1)
        digest = hashlib.sha256(data).hexdigest()
        observed = len(data)
    else:
        data = None
        hasher = hashlib.sha256()
        observed = 0
        while observed < size:
            chunk = stream.read(min(1024**2, size - observed))
            if not chunk:
                break
            hasher.update(chunk)
            if keep:
                keep.write(chunk)
            observed += len(chunk)
        digest = hasher.hexdigest()
    if (observed != size or stream.read(1) or (expected and digest != expected)
            or file_stamp(os.fstat(stream.fileno())) != stamp):
        raise HTTPException(409, '沙箱原件已改变')
    if cache is not None:
        if len(cache) >= 512:
            cache.clear()
        cache[stamp] = digest
    return digest, size, data


def reference_count(db, user_id, conversation_id):
    return FilesRepository.chat_reference_count(db, user_id, conversation_id)


# 职责：校验沙箱回传的新文件，路径只用于命名，宿主保存路径始终由服务端 UUID 决定。
def validate_output(filename,data,maximum=MAX_SOURCE_BYTES):
    if (not isinstance(filename,str) or not filename or len(filename)>200 or PurePosixPath(filename).name!=filename
            or filename in ('.','..') or any(ord(c)<32 for c in filename) or '\\' in filename or ':' in filename
            or Path(filename).suffix.lower() not in OUTPUT_TYPES):
        raise ValueError('生成文件名或格式不支持')
    if not isinstance(data,bytes) or len(data)>maximum:
        raise ValueError('生成文件超过大小限制')
    mime = OUTPUT_TYPES[Path(filename).suffix.lower()]
    if mime == 'application/zip' and not is_zip_archive(data):
        raise ValueError('生成的 ZIP 文件格式无效')
    return mime


# 职责：作为 ChatFiles 的资源扩展，所有文件引用均生成独立会话副本，不授予跨账户链接。
class ConversationResources:
    # 引用目录只包含长期资料；会话临时文件须先转存为独立资料。
    def library(self,user_id,conversation_id,search='',offset=0,folder='',recursive=False):
        validate_path(folder,root=True)
        prefix=folder+'/' if folder else ''
        limit=100 if recursive else 10
        with self.database.read(AccountScope(user_id)) as db:
            scope = self.session(db, user_id, conversation_id)
            folder_count, directories = (0, []) if search or recursive else folder_page(
                db, user_id, folder, prefix, offset, limit,
            )
            items = [{'id': 'folder:' + row['path'], 'filename': row['path'][len(prefix):],
                      'path': row['path'], 'source': 'folder', 'description': row['caption'],
                      'count': row['count'], 'size': row['size']} for row in directories]
            file_count, rows = attachment_page(
                db, user_id, scope['user_id'], conversation_id, search, recursive, prefix,
                max(0, offset - folder_count), limit - len(items),
            )
            for item in rows:
                item.update(json.loads(item.pop('animation_metadata')))
                items.append(item)
        return {'items':items,'total':folder_count+file_count,'offset':offset,'limit':limit,'folder':folder}

    # 将已保存资料复制为当前会话的独立附件，源资料与会话副本各自管理。
    async def reference(self,user,conversation_id,source,identifier,*,temporary=False):
        def source_row():
            with self.database.read(AccountScope(user['id'])) as db:
                self.session(db,user['id'],conversation_id,editable=True)
                if source=='profile':
                    row=FilesRepository.attachment(db, user['id'], identifier)
                    directory=self.attachments.directory
                elif source=='chat':raise HTTPException(422,'会话临时文件不属于资料库，请先转存为独立资料文件')
                else:raise HTTPException(422,'文件来源无效')
                if row:
                    row=with_folder_caption(db,row)
            if not row:raise HTTPException(404,'文件不存在')
            return row,directory
        row,directory=await upload_work(source_row)
        # 原件只按数据库 ID 定位；复制前验证大小及 SHA-256。
        try:
            path = directory.path(user['id'], row['id'] + '.blob')
            original = path.open('rb')
        except FileNotFoundError:
            raise HTTPException(404,'源文件已删除') from None
        with original, upload_buffer(original) as data:
            if not row['sha256']:
                raise HTTPException(409,'源文件校验失败，请重新保存资料文件')
            return await self.upload(user,conversation_id,row['filename'],data,origin='reference',
                description=row['caption'][:2000],source_label='个人资料文件',temporary=temporary,
                html_mode=json.loads(row['animation_metadata']).get('html_mode'),source=(path,row))

    # 职责：与成功回答共用事务保存生成文件；提交失败或取消时删除本次原件和预览。
    # 结果与约束：生成文件保留单轮处理边界，原上传文件不被覆盖。
    @contextmanager
    def storing_outputs(self,db,user_id,conversation_id,message_id,outputs):
        paths=[]
        try:
            storage_owner=self.session(db,user_id,conversation_id)['user_id']
            generated=[item for item in outputs if not item.get('public_material_id')]
            if sum(len(item['data']) for item in generated)>MAX_SOURCE_BYTES:
                raise HTTPException(413,'单次会话交付的生成文件合计不能超过 100 MiB')
            sources={item['id']:PublicMaterials.validate(db,user_id,item) for item in outputs if item.get('public_material_id')}
            for item in outputs:
                source=sources.get(item['id'])
                if source and item.get('reuse'):
                    existing=self.owned(db,user_id,conversation_id,item['id'])
                    if existing['sha256']!=source['sha256'] or existing['filename']!=source['filename']:
                        raise HTTPException(409,'已有会话副本已改变，请重试')
                    try:actual,_=original_hashes(self.attachments.directory.path(user_id, source['id'] + '.blob'),source['size'])
                    except FileNotFoundError:raise HTTPException(410,'公开资料原件已删除') from None
                    if actual!=source['sha256']:raise HTTPException(409,'公开资料原件校验失败，文件未发送')
                    continue
                metadata, digest = '{}', ''
                if source:
                    mime, metadata, digest = source['content_type'], source['animation_metadata'], source['animation_digest']
                    size=source['size']
                else:
                    mime = validate_output(item['filename'], item['data'])
                    size = len(item['data'])
                    if item.get('html_mode'):
                        metadata = json.dumps({'html_mode': item['html_mode']})
                identifier=str(uuid.UUID(item['id']))
                path=self.directory.path(storage_owner,conversation_id,identifier+'.blob',create=True)
                with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
                    paths.append(path)
                    if source:
                        original=self.attachments.directory.path(user_id, source['id'] + '.blob')
                        try:sha,md5=original_hashes(original,size,stream)
                        except FileNotFoundError:raise HTTPException(410,'公开资料原件已删除') from None
                        if sha!=source['sha256']:raise HTTPException(409,'公开资料原件校验失败，文件未发送')
                    else:
                        stream.write(item['data'])
                        sha=hashlib.sha256(item['data']).hexdigest()
                extension = Path(item['filename']).suffix.lower()
                if extension in WORD_SUFFIXES:
                    paths.append(store_word_pdf(path, extension, original if source else None))
                if mime.startswith('image/'):
                    encoded=jpeg_bytes(path);preview=path.with_suffix('.jpg')
                    with os.fdopen(os.open(preview,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
                        paths.append(preview);stream.write(encoded)
                FilesRepository.store_chat_file(
                    db, identifier=identifier, owner=storage_owner, conversation=conversation_id,
                    filename=item['filename'], mime=mime, size=size, status='rag_pending', created=now(),
                    origin='reference' if source else 'generated', description=source['caption'] if source else '',
                    source_label='公开资料原件' if source else '分身生成', sha=sha, md5=md5 if source else '',
                    referenced=False, metadata=metadata, animation_digest=digest, message_id=message_id,
                    expiring=True,
                )
                if self.attachments.register_file:
                    self.attachments.register_file(db, storage_owner, 'chat', identifier)
            yield paths
        except BaseException:
            for path in paths:path.unlink(missing_ok=True)
            raise
