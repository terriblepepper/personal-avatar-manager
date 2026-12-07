from avatar.core.user_storage import ConversationBlobs, UserBlobs
from avatar.files.repository import FilesRepository, attachment_exists
from avatar.models.repository import delete_parse_cache
from avatar.files.uploads.buffer import clean_removed, staged_removals, upload_work, write_original, recover_removed
# 模块说明：独立资料文件存储、归属、说明和隐私；用户保存立即生效，原件不进入公开静态目录。
import asyncio
import json
import uuid
from contextlib import nullcontext
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from avatar.accounts.roles import ADMIN_ROLES
from avatar.contracts.db import AccountScope, PublicReadScope, ServiceScope
from avatar.core.db import now, dump, event
from avatar.core.tokens import estimate
from avatar.core.revisions import next_modified_at
from avatar.core.revisions import ModifiedAt

from avatar.files.uploads.validation import TYPES, inspect_file
from avatar.files.library.batch import select
from avatar.files.library.catalog import fit_catalog
from avatar.files.library.folders import ensure_folders, ensure_filename_available, inherited, validate_path
from avatar.files.uploads.batches import audit_detail
from avatar.files.word_pdfs import discard_original

MAX_STORED_SIZE = 10 * 1024 ** 3


# 职责：定义个人资料中一个附件的关联与可见性。
# 输入：id 必须为服务端 UUID，visibility 默认私密，caption 为上传后填写的资料说明。
# 结果与约束：上传暂存允许空说明，保存和提交允许空说明；不接受路径、所有人和提取文字等伪造元数据。
class AttachmentRef(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    id: str = Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
    visibility: Literal['public', 'private'] = 'private'
    caption: str = Field(default='', max_length=2000)


# 职责：定义单个文件的说明与可见性保存请求。
# 输入：caption 为选填说明，updated_at 可选核对当前文件日期，last_modified_at 兼容核对文件集合日期。
# 结果与约束：只编辑本人文件，不接受文件路径或所有人；说明最多 2000 字，说明和可见性立即生效，不参与个人资料审核。
class AttachmentDescriptionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    caption: str | None = Field(default=None,max_length=2000)
    last_modified_at: ModifiedAt | None = None
    visibility: Literal['public','private'] | None = None
    updated_at: ModifiedAt | None = None


# 职责：统一管理附件原件、元数据与用户自行保存的公开投影。
# 输入：database 为应用唯一数据库，文件目录从其实际数据目录派生。
# 结果与约束：文件不可变、默认私密，说明选填，隐私保存立即生效；提取过程限并发、限大小与资源，不进行模型计费调用。
class AttachmentService:
    # 职责：配置当前数据目录下的受保护原件位置。
    # 输入：database 为 Database 实例。
    # 结果与约束：仅建立服务依赖和解析并发限制，实际写入时创建 0700 目录。
    def __init__(self, database, *, recover=True, avatar_revision=None, public_avatar_owner=None,
                 remove_profile_references=None, refresh_index=None, register_file=None, drop_files=None, refresh_file=None, avatar_aic=None,
                 detach_source_attachments=None, knowledge_original_locations=None):
        self.database = database
        self.avatar_revision = avatar_revision
        self.avatar_aic = avatar_aic
        self.public_avatar_owner = public_avatar_owner
        self.remove_profile_references = remove_profile_references
        self.refresh_index = refresh_index
        self.register_file = register_file
        self.drop_files = drop_files
        self.refresh_file = refresh_file
        self.detach_source_attachments = detach_source_attachments
        self.knowledge_original_locations = knowledge_original_locations
        self.directory = UserBlobs(database.data_dir, 'attachments')
        self.parsing = asyncio.Semaphore(2)
        if recover:
            recover_removed(database, self.directory, attachment_exists)

    inspect_file = staticmethod(inspect_file)

    # 职责：读取账户文件集合的独立修改日期。
    # 输入：user_id 为已授权文件所有人。
    # 结果与约束：无文件操作返回空字符串，与个人资料日期和审核状态独立。
    def collection_date(self, user_id, db=None):
        with (nullcontext(db) if db is not None else self.database.read(AccountScope(user_id))) as connection:
            row=FilesRepository.attachment_revision(connection, user_id)
        return (row['updated_at'] or '') if row else ''

    # 职责：在事务中推进文件集合日期，使旧文件记忆不再参与后续回答。
    # 输入：db 为写事务，user_id 为所有人。
    # 结果与约束：日期严格递增且晚于生效资料日期，不改变资料草稿、审核状态或资料日期。
    def touch(self, db, user_id):
        row=FilesRepository.attachment_revision(db, user_id)
        avatar_revision = self.avatar_revision(db, user_id) if self.avatar_revision else None
        modified = next_modified_at(max(row['updated_at'] or '' if row else '', avatar_revision or ''))
        FilesRepository.touch_collection(db, user_id, modified)
        return modified

    # 职责：核对账户文件集合的并发日期，不检查个人资料审核状态。
    # 输入：db 为事务，user_id 来自认证，last_modified_at 可选代表此前文件集合日期。
    # 结果与约束：资料待审核或执行时仍可管理文件；过期集合日期返回 409，不接受他人账号。
    @staticmethod
    def editable(db, user_id, last_modified_at=None):
        row=FilesRepository.attachment_revision(db, user_id)
        current = row['updated_at'] if row else None
        if last_modified_at is not None and (
            not current or datetime.fromisoformat(current) != datetime.fromisoformat(last_modified_at)
        ):
            raise HTTPException(409,'资料文件已变更，请刷新后再操作')
        return row

    @staticmethod
    def quota(db,user_id):
        total = FilesRepository.storage_usage(db, user_id)
        return {'used_bytes': total, 'limit_bytes': MAX_STORED_SIZE}

    def quota_for(self, user_id):
        with self.database.read(AccountScope(user_id)) as db:
            return self.quota(db, user_id)

    @staticmethod
    def collection_stats(db, user_id):
        row = FilesRepository.collection_stats(db, user_id)
        return {'quota': {'used_bytes':row['used_bytes'],'limit_bytes':MAX_STORED_SIZE}, 'updated_at':row['updated_at'] or ''}

    # 职责：接收有界原件并在隔离线程中解析入库。
    # 输入：user 为已认证账户，last_modified_at 可选核对文件集合日期，filename 与 data 为限长文件，caption 可留空后续填写。
    # 结果与约束：上传说明最多 2000 字符但允许空；说明选填，不影响索引或引用，每进程最多两个解析任务，未保存文件可立即删除。
    async def upload(self, user, last_modified_at, filename, data, caption='', *, relative_path='', deduplicate=False, batch_id='', generated=False, visibility=None, source=None):
        caption = caption.strip()
        if len(caption) > 2000:
            raise HTTPException(422, '资料说明最多 2000 字')
        if relative_path:
            parts=relative_path.split('/')
            if (len(relative_path)>1024 or len(parts)>21 or relative_path.startswith('/') or '\\' in relative_path
                    or any(':' in part for part in parts[:-1])
                    or any(part in ('','.','..') or any(ord(c)<32 or ord(c)==127 for c in part) for part in parts)
                    or parts[-1]!=filename):
                raise HTTPException(422,'文件夹路径无效，请使用相对目录且保留原文件名')
        async with self.parsing:
            extension = await upload_work(self.inspect_file, filename, data, max_size=MAX_STORED_SIZE, generated=generated)
            return await upload_work(self._store, user, last_modified_at, filename, data, extension, caption, relative_path, deduplicate, batch_id, visibility, source)

    # 职责：保存不可变原件并提交元数据，派生索引由后台更新。
    # 输入：校验后的用户、修改日期、名称、字节、扩展名及可为空的暂存说明。
    # 结果与约束：写入 0600 UUID 文件，最终事务重新检查日期与配额；失败删除未登记原件，解析失败仍保留文件供补充说明。
    def _store(self, user, last_modified_at, filename, data, extension, caption, relative_path='', deduplicate=False, batch_id='', visibility=None, source=None):
        with self.database.read(AccountScope(user['id'])) as db:
            self.editable(db, user['id'], last_modified_at)
        identifier = str(uuid.uuid4())
        path = self.directory.path(user['id'], identifier + '.blob', create=True)
        checksum, md5 = write_original(path, data, extension=extension, source=source, with_md5=source is not None)
        try:
            extracted,status='','rag_pending'
            with self.database.write(AccountScope(user['id'])) as db:
                self.editable(db,user['id'],last_modified_at)
                if deduplicate and FilesRepository.duplicate_attachment(db, user['id'], checksum):raise HTTPException(409,'相同内容已在资料库中，不能重复转存')
                quota = self.quota(db,user['id'])
                if quota['used_bytes']+len(data)>quota['limit_bytes']:
                    raise HTTPException(413,'资料文件总大小不能超过 10 GiB，请先删除不需要的文件')
                ensure_filename_available(db,user['id'],relative_path or filename)
                ensure_folders(db,user['id'],'/'.join(relative_path.split('/')[:-1]))
                modified=self.touch(db,user['id'])
                effective_visibility=visibility or inherited(db,user['id'],relative_path.rpartition('/')[0])
                FilesRepository.store_attachment(db, (
                    identifier, user['id'], filename, 'application/zip' if extension == '.zip' else TYPES[extension],
                    len(data), checksum, extracted, status, now(), caption, modified,
                ))
                saved_at = modified if visibility is not None or effective_visibility == 'public' else None
                FilesRepository.initialize_attachment_details(
                    db, user['id'], identifier, relative_path, effective_visibility, visibility is not None, saved_at,
                )
                if self.register_file:
                    self.register_file(db, user['id'], 'profile', identifier)
                event(db, user['id'], user['username'], '上传资料附件', audit_detail(identifier,batch_id), actor_id=user['id'])
        except BaseException:
            discard_original(path)
            raise
        ref = {'id': identifier, 'visibility': effective_visibility, 'caption': caption}
        result = {**self.metadata(user['id'], [ref])[0], 'last_modified_at': modified}
        if source is not None:
            result.update(sha256=checksum, md5=md5)
        return result

    # 职责：将引用解析为本人或管理员可查看的附件摘要。
    # 输入：user_id 固定所有人，references 来自独立文件清单或只读旧审核记录，admin 控制下载路由。
    # 结果与约束：返回文件摘要，不暴露磁盘路径；私密附件只用于本人/管理员界面，不用于公开模型背景。
    def metadata(self, user_id, references, admin=False):
        references = list(references or ())
        if not references:
            return []
        scope = ServiceScope('Read review attachment metadata') if admin else AccountScope(user_id)
        with self.database.read(scope) as db:
            rows = FilesRepository.attachments(db, user_id, sorted({ref['id'] for ref in references}))
            by_id = {row['id']: self._summary(row, admin, user_id) for row in rows}
        return self.resolve_refs(by_id, references)

    @staticmethod
    def resolve_refs(by_id, references):
        return [{**by_id[ref['id']], 'visibility': ref.get('visibility','private'), 'caption': ref.get('caption','')}
                for ref in references if ref['id'] in by_id]

    summary_fields = FilesRepository.attachment_fields

    @staticmethod
    def submission_summaries(db, ids, owners):
        return FilesRepository.attachment_summaries(db, owners, ids)

    @staticmethod
    def admin_inventory(db, owners):
        return FilesRepository.attachment_summaries(db, owners)

    @staticmethod
    def _summary(row, admin=False, user_id=None):
        item = dict(row)
        item.update(json.loads(item.pop('animation_metadata')))
        item.update(relative_path=item['relative_path'] or item['filename'],
                    visibility_override=bool(item['visibility_override']), lifecycle='saved' if item['saved_at'] else 'staged',
                    download_url=('/api/admin/attachments/' if admin else '/api/me/attachments/') + item['id'])
        if admin:
            item['download_url'] += '?' + urlencode({'user_id': user_id or row['user_id']})
        return item

    @staticmethod
    def prompt_catalog(db, user_id, question, *, include_private=False):
        rows = FilesRepository.material_catalog(db, user_id, question, include_private)
        candidates = [{'id':r['id'], 'filename':r['filename'],
                       **({'description':r['caption']} if r['caption'] else {})} for r in rows]
        total = rows[0]['total'] if rows else 0
        summary = {'total':total, 'shown':len(rows), 'hint':'其余资料可用 search_materials 检索或按文件分页浏览。'}
        overhead = estimate(dump({'attachments':[], 'attachments_summary':summary}))
        shown = fit_catalog(candidates, question, 800 - overhead)
        result = {'attachments':shown}
        if total > len(shown):
            result['attachments_summary'] = {**summary, 'shown':len(shown)}
        return result

    def public_context(self,user_id,references=None,question='',db=None,*,target_aic=None,include_private=False):
        scope = AccountScope(user_id) if include_private else PublicReadScope()
        with (nullcontext(db) if db is not None else self.database.read(scope)) as connection:
            if target_aic is not None and (
                self.public_avatar_owner is None or self.public_avatar_owner(connection, target_aic) != user_id
            ):
                raise HTTPException(404, '目标分身不存在')
            rows = FilesRepository.material_context(connection, user_id, include_private)
            return [{'id': row['id'], 'filename': row['filename'], 'caption': row['caption'][:300],
                     'text_excerpt': '', 'excerpt_only': True} for row in rows]

    # 职责：列出本人独立管理的所有文件。
    # 输入：user_id 为当前认证账户，文件设置来自附件表而非审核快照。
    # 结果与约束：包含暂存和已保存文件、说明、可见性和并发日期，不暴露路径或他人内容。
    def inventory(self, user_id, admin=False, db=None):
        scope = ServiceScope('Read administrator attachment inventory') if admin else AccountScope(user_id)
        with (nullcontext(db) if db is not None else self.database.read(scope)) as db:
            return [self._summary(row, admin, user_id) for row in FilesRepository.attachments(db, user_id)]

    # 职责：保存单文件说明和公开性，立即供后续检索或下载使用。
    # 输入：user 为所有人，identifier 为文件 ID，request 含选填说明、可选可见性及文件并发日期。
    # 结果与约束：无需审核，空说明允许保存；只修改独立文件设置，不改变个人资料日期或申请状态；私密设置立即撤销公开访问并排除旧记忆。
    def update_description(self, user, identifier, request):
        with self.database.write(AccountScope(user['id'])) as db:
            row=FilesRepository.attachment(db, user['id'], identifier)
            if not row:
                raise HTTPException(404,'附件不存在')
            if request.updated_at is not None and request.updated_at!=row['updated_at']:
                raise HTTPException(409,'文件设置已变更，请刷新后再保存')
            self.editable(db,user['id'],request.last_modified_at)
            modified=self.touch(db,user['id'])
            FilesRepository.update_attachment_details(
                db, user['id'], identifier, row['caption'] if request.caption is None else request.caption,
                request.visibility or row['visibility'], bool(request.visibility is not None or row['visibility_override']),
                modified,
            )
            if self.refresh_index and request.caption is not None and request.caption != row['caption']:
                self.refresh_index(db, user['id'], [identifier])
            event(db,user['id'],user['username'],'保存资料文件设置（立即生效）',identifier, actor_id=user['id'])
        return {'last_modified_at':modified,'files':self.inventory(user['id'])}

    # 职责：授权本人或管理员读取不可变文件原件。
    # 输入：user 为当前账户，identifier 为文件 ID，admin 仅由管理权限路由设为 True。
    # 结果与约束：普通路径不能读取他人文件，返回 404 避免枚举；原件始终作为下载附件响应。
    def file_for(self, user, identifier, admin=False, *, user_id=None):
        review = admin and user['role'] in ADMIN_ROLES
        scope = ServiceScope('Download an attachment for review') if review else AccountScope(user['id'])
        with self.database.read(scope) as db:
            owner = user_id if review else user['id']
            if owner is None:
                owner = FilesRepository.attachment_owner(db, identifier)
            row = FilesRepository.attachment(db, owner, identifier) if owner is not None else None
        if not row:
            raise HTTPException(404, '附件不存在')
        return self._original(row)

    def _original(self, row):
        if not self.directory.available(row['user_id'], row['id']):
            raise HTTPException(404, '附件原件缺失，请联系管理员恢复备份')
        return self.directory.path(row['user_id'], row['id'] + '.blob'), dict(row)

    # 职责：确认公开下载链接仍对应所有人当前已保存公开文件。
    # 输入：aic 为已生效分身身份，identifier 为具体附件 ID。
    # 结果与约束：暂存文件不开放下载；独立保存为私密或删除后旧公开链接立即失效；不依赖仅凭随机 ID 的公开访问。
    def public_file(self, aic, identifier):
        with self.database.read(PublicReadScope()) as db:
            owner = self.public_avatar_owner(db, aic) if self.public_avatar_owner else None
            row = FilesRepository.published_attachment(db, owner, identifier) if owner else None
        if not row:
            raise HTTPException(404,'公开附件不存在')
        return self._original(row)

    # 职责：彻底删除本人文件及所有资料/审核快照中的引用和说明。
    # 输入：user 为所有人，identifier 为文件 ID，last_modified_at 可选核对此前文件集合日期。
    # 结果与约束：历史文件也立即物理删除；撤销公开链接并推进独立文件日期排除旧记忆，删除失败回滚引用和原件，其他资料及聊天原文保留。
    def remove(self,user,identifier=None,last_modified_at=None,*,folder_path=None,recursive=False,selection=None):
        reference_paths=[]
        with staged_removals() as stage:
            with self.database.write(AccountScope(user['id'])) as db:
                self.editable(db,user['id'],last_modified_at)
                if selection is not None:
                    rows,folders=select(db,user['id'],selection)
                    FilesRepository.remove_folders(db, user['id'], sorted(folders))
                elif folder_path is None:
                    rows=FilesRepository.selected_files(db, user['id'], [identifier], [])
                    if not rows:raise HTTPException(404,'附件不存在')
                else:
                    validate_path(folder_path)
                    if not FilesRepository.folder(db, user['id'], folder_path):
                        raise HTTPException(404, '文件夹不存在')
                    rows = FilesRepository.folder_contents(db, user['id'], folder_path + '/')
                    folders = FilesRepository.selected_folders(db, user['id'], [folder_path])
                    if (rows or len(folders) > 1) and not recursive:
                        raise HTTPException(409, '文件夹非空，请确认删除全部文件与子目录')
                    FilesRepository.remove_folders(db, user['id'], sorted(folders))
                identifiers={row['id'] for row in rows}
                modified=self.touch(db,user['id'])
                if identifiers:
                    checksums = FilesRepository.attachment_checksums(db, user['id'], sorted(identifiers))
                    if self.detach_source_attachments is not None:
                        self.detach_source_attachments(db, user['id'], sorted(identifiers))
                    if self.remove_profile_references is not None:
                        self.remove_profile_references(db, user['id'], identifiers)
                    chat_directory = ConversationBlobs(self.database)
                    copies = FilesRepository.derived_chat_files(db, user['id'], sorted(identifiers))
                    reference_paths = [chat_directory.path(user['id'], row['conversation_id'], row['id'] + '.blob')
                                       for row in copies]
                    if self.drop_files:
                        self.drop_files(db, user['id'], 'profile', sorted(identifiers))
                        self.drop_files(db, user['id'], 'chat', [row['id'] for row in copies])
                    FilesRepository.delete_attachments(db, user['id'], sorted(identifiers))
                    missing_hashes = FilesRepository.missing_parse_sources(db, user['id'], checksums)
                    delete_parse_cache(db, user['id'], missing_hashes)
                event(db,user['id'],user['username'],'删除资料文件夹及全部内容' if folder_path is not None else '删除资料文件及全部说明',folder_path if folder_path is not None else identifier or str(len(identifiers)),actor_id=user['id'])
                # 原件只在磁盘暂存；提交失败原路恢复，避免大文件回滚占用内存。
                for item in sorted(identifiers):
                    path=self.directory.path(user['id'], item + '.blob')
                    stage(path)
        clean_removed((None,path) for path in reference_paths)
        return {'changed_count':len(identifiers),'retained':False,'deleted':True,'last_modified_at':modified,'updated_at':modified}
