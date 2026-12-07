"""配对会话资源授权；使用现有聊天文件格式、解析器、下载及资料转存接口。"""
import json
import logging
import os
import re
import stat
import time
import uuid
from pathlib import Path
from contextlib import ExitStack
from datetime import datetime, timezone
from fastapi import HTTPException
from avatar.contracts.db import ServiceScope
from avatar.core.db import now
from avatar.files.conversation.resources import original_hashes, reference_count
from avatar.files.uploads.validation import MAX_FILE
from avatar.files.word_pdfs import WORD_SUFFIXES, WORD_PDF_SUFFIXES, link_word_pdf
from avatar.files.uploads.buffer import store_word_pdf
from avatar.files.conversation.session_files import SessionFiles
from avatar.files.repository import FilesRepository, wire_row
from avatar.files.peer_metadata_repository import linked_files


def _file_origin(row, generated_sources):
    key = (row['task_id'],row['source_user_id'],row['message_id'],row['sha256'])
    return 'generated' if row['origin'] == 'reference' and key in generated_sources else row['origin']


def _expired_card(row):
    return {
        'id': row['source_file_id'] or row['id'],
        'filename': row['filename'],
        'content_type': row['content_type'],
        'size': row['size'],
        'sender_user_id': row['source_user_id'],
        'message_id': row['message_id'],
        'origin': 'generated',
        'expired': True,
    }



def workspace_expired(task):
    deadline = task and task['delivery_mode']!='message' and task['status']=='ended' and task['expires_at']
    if isinstance(deadline, str):
        deadline = datetime.fromisoformat(deadline)
    return bool(deadline and deadline.timestamp() <= time.time())


class PeerResources:
    """配对消息与独立任务各有共享原件，工具设置仍属于参与者。"""
    def __init__(self, dialogues, *, workspace_access):
        """复用分身领域服务及现有文件存储，不另建解析器或下载通道。"""
        self.orphan_scan = None
        self.workspace_access = workspace_access
        self.dialogues=dialogues;self.files=dialogues.chat.chat_files;self.database=dialogues.database

    def new_workspace(self,db,user_id,title,*,files=True):
        """创建不继承聊天、文件、工具设置的工作区。"""
        identifier = str(uuid.uuid4())
        avatar = self.files.attachments.avatar_aic(db, user_id)
        if not avatar:
            raise HTTPException(404, '本人分身不存在')
        self.workspace_access.create(db, identifier, user_id, avatar['aic'], title)
        if files:self.files.directory.workspace(user_id,identifier,create=True)
        return identifier

    def settings_workspace(self,db,user_id,session_id,task_id=None,*,create=True):
        """沿用本人设置和旧私有文件的会话编号。"""
        if task_id:
            task=self.dialogues.session_store.owned(db,{'id':user_id},task_id)
            if task['session_id']!=session_id:raise HTTPException(404,'任务不存在')
            if task['delivery_mode']=='message':task_id=None
        scope = 'task' if task_id else 'session'
        identifier = task_id or session_id
        member = self.workspace_access.settings(db, scope, identifier, user_id)
        if not member:raise HTTPException(404,'分身会话不存在')
        if member['resource_conversation_id']:
            return member['resource_conversation_id']
        if not create:
            return None
        if task_id and task['status']=='ended':
            raise HTTPException(409,'任务已结束，无法创建工作区')
        workspace=self.new_workspace(db,user_id,'分身任务设置' if task_id else '分身间会话设置',files=False)
        self.workspace_access.set_settings(db, scope, identifier, user_id, workspace)
        return workspace

    def shared_id(self, db, session_id, task_id=None):
        return self.workspace_access.shared(db, 'task' if task_id else 'session', task_id or session_id)

    def workspace(self, db, user_id, session_id, task_id=None, *, create=True):
        task=self.dialogues.session_store.owned(db,{'id':user_id},task_id) if task_id else None
        if task and task['session_id']!=session_id:
            raise HTTPException(404,'任务不存在')
        if task and task['delivery_mode']=='message':
            task_id=None
        self.dialogues.session_store.member(db,{'id':user_id},session_id,hidden=bool(task_id))
        if task_id and workspace_expired(task):
            raise HTTPException(410,'任务工作区已过期')
        if workspace:=self.shared_id(db,session_id,task_id):
            return workspace
        if not create:
            return None
        workspace=self.new_workspace(db,user_id,'分身任务资源' if task_id else '分身间会话资源')
        self.workspace_access.register_shared(db, 'task' if task_id else 'session', task_id or session_id, user_id, workspace)
        self.import_shared_history(db,session_id,task_id,user_id,workspace)
        return workspace

    def import_shared_history(self,db,session_id,task_id,owner,workspace):
        # A task-file link records explicit sharing. Private files without that link stay in their original workspace.
        scope = 'task' if task_id else 'session'
        links = self.workspace_access.links_for_workspace(db, scope, task_id or session_id)
        rows = [row for row in self._linked_rows(db, links) if row['conversation_id'] != workspace and self._unexpired(row)]
        rows.sort(key=lambda row: (row['user_id'] != row['source_user_id'], row['created_at'], row['id']))
        originals={}
        for file in rows:
            if not self.files.directory.available_in(file['user_id'],file['conversation_id'],file['id'],file['size']):
                continue
            source=file['source_file_id'] or file['sha256'] or file['id']
            key=(source,file['filename'],file['sha256'])
            if key not in originals:
                identifier=str(uuid.uuid5(uuid.UUID(workspace),json.dumps(key)))
                try:
                    self.copy_in(db,file,owner,workspace,identifier,file['origin'],bool(file['referenced']),link=True)
                except (HTTPException,FileNotFoundError) as exc:
                    logging.getLogger(__name__).warning('Legacy shared file import skipped: id=%s type=%s',file['id'],type(exc).__name__)
                    continue
                originals[key]=identifier
            self.workspace_access.link_file(
                db, file['task_owner'], file['task_id'], owner, originals[key], file['source_user_id'],
                file['source_file_id'] or file['id'], file['message_id'],
            )

    def copy_in(self,db,row,owner,workspace,identifier,origin,referenced,*,link=False):
        paths=[]
        try:
            for suffix in ('.blob','.jpg'):
                original=self.files.directory.path(row['user_id'],row['conversation_id'],row['id']+suffix)
                if suffix=='.jpg' and not original.is_file():
                    continue
                path=self.files.directory.path(owner,workspace,identifier+suffix,create=True)
                size=row['size'] if suffix=='.blob' else original.stat().st_size
                if suffix=='.jpg' and size>MAX_FILE:
                    raise HTTPException(413,'图片预览过大')
                if link:
                    os.link(original,path,follow_symlinks=False)
                    paths.append(path)
                    digest,md5=original_hashes(path,size)
                else:
                    with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
                        paths.append(path)
                        digest,md5=original_hashes(original,size,stream)
                if suffix=='.blob':
                    if (row['sha256'] and row['sha256']!=digest) or (row['md5'] and row['md5']!=md5):
                        raise HTTPException(409,'会话文件校验失败，未发送原件')
                    sha, original_md5 = digest, md5
                    source_blob, target_blob = original, path
            extension = Path(row['filename']).suffix.lower()
            if extension in WORD_SUFFIXES:
                if link:
                    # Legacy migration keeps the verified download even when its preview needs repair.
                    try:
                        pdf = link_word_pdf(source_blob, target_blob, extension, existing_only=True)
                    except OSError:
                        pdf = None
                        logging.getLogger(__name__).warning('Deferred migrated Word preview for %s', identifier)
                else:
                    pdf = store_word_pdf(target_blob, extension, source_blob)
                if pdf:
                    paths.append(pdf)
            FilesRepository.store_chat_file(
                db, identifier=identifier, owner=owner, conversation=workspace, filename=row['filename'],
                mime=row['content_type'], size=row['size'], extracted=row['extracted_text'],
                status=row['extraction_status'], created=now(), origin=origin, description=row['description'],
                source_label='分身会话授权文件', sha=sha, md5=original_md5, referenced=referenced,
                parse_checked=bool(row['parse_checked']), extraction_version=row['extraction_version'],
                metadata=row['animation_metadata'], animation_digest=row['animation_digest'], expiring=True,
            )
            if self.files.attachments.register_file:
                self.files.attachments.register_file(db, owner, 'chat', identifier)
            return paths
        except BaseException as error:
            for path in paths:
                path.unlink(missing_ok=True)
            if isinstance(error, FileNotFoundError):
                raise HTTPException(410, '会话原件已删除或过期') from None
            raise

    @staticmethod
    def _unexpired(row):
        deadline = row['expires_at']
        if isinstance(deadline, str):
            deadline = datetime.fromisoformat(deadline)
        return deadline is None or deadline > datetime.now(timezone.utc)

    @staticmethod
    def _linked_rows(db, links):
        files = FilesRepository.linked_chat_files(db, {(link['file_owner_id'], link['file_id']) for link in links})
        return [{**link, **files[key], 'task_owner': link['user_id']} for link in links
                if (key := (link['file_owner_id'], link['file_id'])) in files]

    def sync_task_expiry(self, db, task_id):
        FilesRepository.mark_workspace_expiry(db, self.workspace_access.task_expiry_workspaces(db, task_id))

    def _peer_file_rows(self, db, user_id, task_ids, *, message_id=None):
        if not task_ids:
            return []
        links = self.workspace_access.links(db, task_ids, message_id=message_id)
        files = linked_files(db, user_id, {(item['file_owner_id'],item['file_id']) for item in links})
        rows = []
        for link in links:
            if file := files.get((link['file_owner_id'],link['file_id'])):
                rows.append({**link,'task_owner': link['user_id'],**file})
        return sorted(rows,key=lambda row:(row['created_at'],row['id']))

    @staticmethod
    def _generated_sources(rows):
        return {(r['task_id'],r['source_user_id'],r['message_id'],r['sha256']) for r in rows
                if r['origin']=='generated' and r['user_id']==r['source_user_id'] and r['sha256'] and r['message_id'] is not None}

    def expired_cards(self, db, task_id, user_id):
        known = self.workspace_access.expired_file_cards(db,[task_id],user_id)
        if not known:
            return []
        archived = json.loads(known[0]['expired_files'])
        if archived:
            return archived
        windows = self.workspace_access.file_workspaces(db,[task_id],user_id)
        window = windows.get(task_id, {})
        workspace = window.get('shared_workspace') or window.get('viewer_workspace')
        if workspace is None:
            return []
        rows = self._peer_file_rows(db,user_id,[task_id])
        generated = self._generated_sources(rows)
        return [_expired_card(row) for row in rows if row['conversation_id']==workspace
                and row['message_id'] is not None and _file_origin(row,generated)=='generated']

    def release_workspaces(self, db, stack, workspaces):
        for owner, conversation in set(workspaces):
            if not conversation or not self.workspace_access.lock_for_removal(db, owner, conversation):
                continue
            rows = FilesRepository.entire_workspace(db, owner, conversation)
            stack.enter_context(self.files.deleting(db,rows,workspaces=[(owner,conversation)]))
            # Keep archived draft messages after cleaning their file workspace.
            self.workspace_access.detach_messages(db, owner, conversation)
            self.workspace_access.delete(db, owner, conversation)

    def release_task_workspaces(self,db,stack,workspaces):
        candidates=[]
        for owner, workspace in set(workspaces):
            if workspace and not self.workspace_access.has_visible_settings(db, owner, workspace):
                candidates.append((owner,workspace))
        self.release_workspaces(db,stack,candidates)

    def release_shared(self,db,stack,scope,scope_id):
        row = self.workspace_access.unused_shared(db, scope, scope_id)
        if row:
            self.release_workspaces(db,stack,[(row['user_id'],row['id'])])

    def share(self,db,user,task_id,file_ids,source=None,generated=False,authorize_ids=(),*,attachments=False):
        """Use a single authorized original for both members of this workspace."""
        identifiers=list(dict.fromkeys(file_ids))
        if not generated and len(identifiers)>5:raise HTTPException(422,'一次最多发送五个文件')
        if not identifiers:return []
        task=self.dialogues.session_store.owned(db,user,task_id)
        workspace=self.workspace(db,user['id'],task['session_id'],task_id)
        source=source or workspace
        owner=self.files.session(db,user['id'],workspace)['user_id']
        rows = self.files.owned_many(db, user['id'], source, identifiers)
        if not (generated or attachments) and any(not row['referenced'] or row['origin']=='attachment' for row in rows):
            raise HTTPException(409,'请先开启文件引用')
        paths=[]
        try:
            for row in rows:
                identifier=row['id']
                if not self.files.directory.available_in(row['user_id'],source,identifier,row['size']):
                    raise HTTPException(410,'发送文件已删除或过期')
                if workspace==source:
                    digest,md5=original_hashes(self.files.directory.path(owner,workspace,identifier+'.blob'),row['size'])
                    if (row['sha256'] and row['sha256']!=digest) or (row['md5'] and row['md5']!=md5):
                        raise HTTPException(409,'会话文件校验失败，未发送原件')
                else:
                    existing = FilesRepository.reusable_chat_file(db, owner, workspace, row['filename'], row['sha256'])
                    if existing and self.files.directory.available_in(owner,workspace,existing['id'],row['size']):
                        original=self.files.directory.path(row['user_id'],source,identifier+'.blob')
                        candidate=self.files.directory.path(owner,workspace,existing['id']+'.blob')
                        digest=original_hashes(original,row['size'])
                        if digest[0]!=row['sha256'] or (row['md5'] and digest[1]!=row['md5']) or original_hashes(candidate,row['size'])!=digest:
                            raise HTTPException(409,'会话原件已改变，请重新选择文件')
                        identifier=existing['id']
                    else:
                        origin='attachment' if attachments else 'reference'
                        identifier=str(uuid.uuid4())
                        paths.extend(self.copy_in(db,row,owner,workspace,identifier,origin,
                                                  attachments or reference_count(db,owner,workspace)<5))
                if row['id'] in authorize_ids:
                    if reference_count(db, owner, workspace) < 5:
                        if FilesRepository.set_chat_reference(db, owner, identifier, True) and self.files.attachments.refresh_file:
                            self.files.attachments.refresh_file(db, owner, 'chat', [identifier])
                self.workspace_access.link_file(db, task['user_id'], task_id, owner, identifier, user['id'], row['id'])
        except BaseException:
            for path in paths:
                path.unlink(missing_ok=True)
            raise
        return paths

    def selected(self,db,task_id,user_id):
        """发送附件用于本次请求。普通消息仍可继承配对会话的持续引用。"""
        task = self.workspace_access.task_scope(db, task_id)
        if task is None or not self.workspace_access.visible_member(db, 'task', task_id, user_id):
            return []
        scope = 'session' if task['delivery_mode'] == 'message' else 'task'
        scope_id = task['session_id'] if scope == 'session' else task_id
        shared = self.workspace_access.shared(db, scope, scope_id)
        links = self.workspace_access.links_for_workspace(db, scope, scope_id)
        linked = self._linked_rows(db, links)
        if shared:
            owner = self.workspace_access.owner(db, shared)
            allowed = sorted({row['id'] for row in linked if row['user_id'] == owner
                              and row['conversation_id'] == shared
                              and (row['task_id'] == task_id or row['origin'] != 'attachment')})
            return FilesRepository.selected_workspace_files(db, owner, shared, allowed)
        else:
            rows = {row['id']: row for row in linked if row['user_id'] == user_id and row['referenced']
                    and self._unexpired(row) and (row['task_id'] == task_id or row['origin'] != 'attachment')}
            rows = sorted(rows.values(), key=lambda row: (row['created_at'], row['id']))
        rows.sort(key=lambda row: row['origin'] != 'attachment')
        return rows[:5]

    def shared_for_task(self,db,task_id):
        row = self.workspace_access.task_scope(db, task_id)
        return self.shared_id(db,row['session_id'],None if row['delivery_mode']=='message' else task_id) if row else None

    def retry_file_ids(self, db, task_id, source_user_id, workspace):
        owner = self.workspace_access.owner(db, workspace)
        ids = self.workspace_access.linked_source_files(db, task_id, source_user_id)
        return FilesRepository.retry_file_ids(db, owner, workspace, ids) if owner and ids else []

    @staticmethod
    def saved_generated_files(db, owner, workspace, ids=None):
        return FilesRepository.saved_generated_files(db, owner, workspace, ids)

    def model_files(self,db,task_id,owner):
        return [item for item in self.selected(db,task_id,owner) if item.get('sha256')
                and self.files.directory.available_in(item['user_id'],item['conversation_id'],item['id'],item['size'])]

    def session_file_grants(self,db,task,owner,workspace):
        """Only this speaker's shared copies and this turn's saved outputs can be read."""
        current=self.dialogues.session_store.owned(db,{'id':owner},task['id'])
        speaker=current['target_user_id'] if current['next_speaker'] else current['user_id']
        if current['status']!='running' or current['revision']!=task['revision'] or speaker!=owner:
            return {}
        storage_owner=self.files.session(db,owner,workspace)['user_id']
        selected=self.model_files(db,task['id'],owner)
        if self.shared_for_task(db,task['id'])==workspace:
            available = [row for row in FilesRepository.entire_workspace(db, storage_owner, workspace)
                         if row['sha256'] and self._unexpired(row)]
            needs_link = [row['id'] for row in available if row['origin'] in ('attachment', 'generated')]
            linked = self.workspace_access.shared_origin_file_ids(db, storage_owner, needs_link, task['id']) if needs_link else set()
            grants = {row['id']: row['sha256'] for row in available
                      if row['id'] in linked or row['origin'] not in ('attachment', 'generated')}
        else:
            grants={item['id']:item['sha256'] for item in selected if item['conversation_id']==workspace}
        held=json.loads(current['agent_checkpoint'] or '{}')
        ids=held.get('file_ids',()) if held.get('speaker_id')==owner else ()
        if ids and held.get('source_revision')==self.dialogues.executor.output_revision(db,current,owner,selected,style=held.get('peer_style')):
            rows = FilesRepository.saved_generated_files(db, storage_owner, workspace, list(ids))
            grants.update((row['id'],row['sha256']) for row in rows if row['sha256'] and
                          self.files.directory.available_in(storage_owner,workspace,row['id'],row['size']))
        return grants

    def validate_file_receipts(self,db,task,owner,workspace,proofs,*,lock=True):
        reader=SessionFiles(self.files,owner,workspace,proofs,
                            grants=lambda conn:self.session_file_grants(conn,task,owner,workspace))
        reader.validate_in(db,lock=lock)

    def sending_file_markers(self, db, task_id, sender, files):
        if not files or task_id not in self.workspace_access.file_workspaces(db,[task_id],sender):
            return []
        by_key = {(row['user_id'],row['id']): row for row in files}
        outgoing = []
        for link in self.workspace_access.links(db,[task_id]):
            if link['source_user_id'] != sender or link['message_id'] is not None:
                continue
            if row := by_key.get((link['file_owner_id'],link['file_id'])):
                marker = link['source_file_id'] or row['id']
                outgoing.append((row['created_at'],row['id'],row['filename'],marker))
        outgoing.sort()
        return [{'filename':filename,'marker':'[[attachment:'+marker+']]'} for _,_,filename,marker in outgoing[:5]]

    def metadata_many(self, db, tasks, user_id, *, workspace=None):
        cards = {task['id']: [] for task in tasks}
        if not cards:
            return cards
        expired = {task['id'] for task in tasks if workspace_expired(task)}
        # A currently authorized workspace is shared across the visible messages of one pane.
        windows = self.workspace_access.file_workspaces(db,list(cards),user_id)
        if expired:
            for row in self.workspace_access.expired_file_cards(db,list(expired),user_id):
                cards[row['task_id']] = json.loads(row['expired_files'])
        archived = {task_id for task_id in expired if cards[task_id]}
        rows = self._peer_file_rows(db,user_id,[task_id for task_id in windows if task_id not in archived])
        generated = self._generated_sources(rows)
        current = datetime.now(timezone.utc)
        for row in rows:
            task_id = row['task_id']
            window = windows.get(task_id, {})
            origin = _file_origin(row,generated)
            if task_id in expired:
                workspace_id = window.get('shared_workspace') or window.get('viewer_workspace')
                if (workspace_id and row['conversation_id']==workspace_id and row['message_id'] is not None
                        and origin=='generated'):
                    cards[task_id].append(_expired_card(row))
                continue
            workspace_id = workspace or window.get('shared_workspace')
            visible = row['conversation_id']==workspace_id if workspace_id else row['user_id']==user_id
            if not visible or row['expires_at'] and row['expires_at']<=current:
                continue
            if not self.files.directory.available_in(row['user_id'],row['conversation_id'],row['id'],row['size']):
                continue
            promoted = row['promoted_id']
            if promoted and not self.files.attachments.directory.available(user_id,promoted):
                promoted = None
            dates = wire_row({'expires_at':row['expires_at']})
            cards[task_id].append({
                **{key:row[key] for key in ('id','message_id','filename','content_type','size')}, **dates,
                'promoted_id':promoted, 'sender_user_id':row['source_user_id'], 'origin':origin,
                **json.loads(row['animation_metadata']),
                'download_url':'/api/conversations/'+row['conversation_id']+'/files/'+row['id'],
            })
        return cards

    def cleanup(self):
        """每分钟回收过期原件、预览、解析及授权行，转存的资料副本独立保留。"""
        while True:
            # 分批提交，避免长期停机后的过期原件一起进入事务恢复缓冲。
            with ExitStack() as stack:
                with self.database.write(ServiceScope('Remove expired chat workspaces and file contents')) as db:
                    shared = self.workspace_access.expired_shared_workspaces(db)
                    for scope in shared:
                        for owner in self.workspace_access.task_members_for_archive(db, scope['task_id']):
                            cards = self.expired_cards(db, scope['task_id'], owner)
                            self.workspace_access.archive_file_cards(db, scope['task_id'], owner, json.dumps(cards, ensure_ascii=False))
                    self.release_workspaces(db, stack, [(row['user_id'], row['id']) for row in shared])
                    expired = self.workspace_access.expired_member_workspaces(db)
                    for scope in expired:
                        cards = self.expired_cards(db, scope['task_id'], scope['user_id'])
                        self.workspace_access.archive_file_cards(
                            db, scope['task_id'], scope['user_id'], json.dumps(cards, ensure_ascii=False),
                        )
                    self.release_workspaces(db, stack, [(row['user_id'], row['resource_conversation_id']) for row in expired])
                    rows = FilesRepository.expired_chat_files(db)
                    stack.enter_context(self.files.deleting(db, rows))
                    diagrams = FilesRepository.delete_expired_diagrams(db)
            if len(rows) < 10 and len(expired) < 10 and len(shared) < 10 and diagrams < 100:
                break
        # 异常断电可能留下孤儿。每次推进同一扫描游标，限制单轮磁盘和数据库开销。
        self.cleanup_orphans()

    def cleanup_orphans(self):
        from itertools import chain, islice
        from avatar.core.user_storage import UserBlobs

        if self.orphan_scan is None:
            def scan(table, paths):
                return ((table, path) for path in paths)
            self.orphan_scan = chain(
                scan('chat_files', self.files.directory.glob()),
                scan('attachments', self.files.attachments.directory.glob('*')),
                scan('knowledge_assets', UserBlobs(self.database.data_dir, 'knowledge').glob('*')),
            )
        paths = list(islice(self.orphan_scan, 128))
        if len(paths) < 128:
            self.orphan_scan = None
        candidates = {}
        cutoff = time.time() - 7*86400
        for table, path in paths:
            partial = path.name.startswith('.word-pdf-')
            identifier = path.name[10:46] if partial else path.name.partition('.')[0]
            suffixes = ('.blob', '.jpg', *WORD_PDF_SUFFIXES) if table=='chat_files' else ('.blob', *WORD_PDF_SUFFIXES)
            try:
                if str(uuid.UUID(identifier)) != identifier:
                    continue
                if partial:
                    if path.name[46:47] != '-' or len(path.name) <= 47:
                        continue
                elif path.name[len(identifier):] not in suffixes:
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                    continue
                if not partial and path.name.endswith(WORD_PDF_SUFFIXES):
                    # A newly linked PDF retains the old source mtime until its new row commits.
                    original = path.with_name(identifier + '.blob')
                    if original.exists() and original.lstat().st_mtime > cutoff:
                        continue
                candidates.setdefault(table, []).append((identifier, path, partial, info))
            except (FileNotFoundError,ValueError):
                continue
        if not candidates:
            return
        with self.database.write(ServiceScope('Confirm orphaned material before deleting local files')) as db:
            empty = set()
            for table, items in candidates.items():
                ids = sorted({item[0] for item in items})
                if table == 'knowledge_assets':
                    locator = self.files.attachments.knowledge_original_locations
                    if locator is None:
                        continue
                    known = locator(db, ids)
                else:
                    known = FilesRepository.known_original_locations(db, table, ids)
                for identifier,path,partial,info in items:
                    workspace = table=='chat_files' and path.parent.name != 'chat_attachments'
                    scope = ((path.parents[2].name, path.parent.name) if workspace else (path.parent.parent.name,))
                    if identifier in known and (not partial or known[identifier]!=scope):
                        continue
                    try:
                        current = path.lstat()
                        if current.st_mtime > cutoff or not os.path.samestat(info, current):
                            continue
                        path.unlink()
                    except FileNotFoundError:
                        continue
                    if workspace:
                        empty.add(scope)
            if empty:
                existing = self.workspace_access.live_workspace_pairs(db, empty)
                for owner,workspace in empty - existing:
                    self.files.directory.remove_workspace(owner,workspace)

    def localize(self,db,text,task_id,user_id,message_id,*,expired=False,workspace=None):
        """按本条发言的授权将附件标记、历史下载链接映射到查看者的独立副本。"""
        if '[[attachment:' not in text and '/api/conversations/' not in text:
            return text
        windows = self.workspace_access.file_workspaces(db,[task_id],user_id)
        shared = workspace or windows.get(task_id, {}).get('shared_workspace')
        linked = self._peer_file_rows(db,user_id,list(windows),message_id=message_id)
        current = datetime.now(timezone.utc)
        rows = [r for r in linked if (r['conversation_id']==shared if shared else r['user_id']==user_id)
                and (r['expires_at'] is None or r['expires_at']>current)
                and self.files.directory.available_in(r['user_id'],r['conversation_id'],r['id'],r['size'])]
        markers = {r['source_file_id']:r['id'] for r in rows if r['source_file_id']}
        if expired:
            markers = {file['id']:file['id'] for file in self.expired_cards(db,task_id,user_id)
                       if file['message_id']==message_id}
            text=re.sub(r'!?(?:\[([^\]\n]*)\])\(\s*<?/api/conversations/[\w-]{1,80}/files/[\w-]{1,80}>?\s*\)',
                        lambda match:(match[1]+' · ' if match[1] else '')+'文件已过期',text)
        if '/api/conversations/' in text or any(not row['source_file_id'] for row in rows):
            matches = {}
            by_checksum = {}
            for row in rows:
                sender = row['source_user_id']
                if row['source_file_id'] is not None:
                    matches[(sender,row['source_file_id'])] = row
                by_checksum[(sender,row['sha256'],row['filename'])] = row
            urls = {}
            for source in linked:
                sender = source['source_user_id']
                source_id = source['source_file_id']
                if source_id is not None:
                    row = matches.get((sender,source_id))
                elif source['sha256']:
                    row = by_checksum.get((sender,source['sha256'],source['filename']))
                else:
                    row = None
                if row is None:
                    continue
                if source['user_id']==sender:
                    markers.setdefault(source['id'],row['id'])
                urls[(source['conversation_id'],source['id'])] = '/api/conversations/'+row['conversation_id']+'/files/'+row['id']
            text=re.sub(r'/api/conversations/([\w-]{1,80})/files/([\w-]{1,80})(?![\w-])',
                        lambda match:urls.get(match.groups(),'（附件已过期）' if expired else '（附件不可用）'),text)
        if '[[attachment:' in text:
            lines=text.splitlines(keepends=True)
            fence=''
            for index,line in enumerate(lines):
                edge=re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$',line.rstrip('\r\n'))
                if edge:
                    if not fence:fence=edge[1]
                    elif edge[1].startswith(fence) and not edge[2].strip():fence=''
                elif not fence:
                    lines[index]=re.sub(r'^( {0,3})\[\[attachment:([\w-]{1,80})\]\](?=[ \t]*\r?$)',lambda m:
                        m[1]+('[[attachment:'+markers[m[2]]+']]' if m[2] in markers
                              else '（附件已过期）' if expired else '（附件不可用）'),line)
            text=''.join(lines)
        return text
