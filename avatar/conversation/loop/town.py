"""Tool bindings for a temporary ACPs turn using the same agent loop as Web chat."""
from base64 import b64encode
import hashlib
import uuid
from pathlib import Path

from fastapi import HTTPException

from avatar.conversation.loop.entry_tools import bind_entry_tools, EntryToolContext
from avatar.conversation.loop.runtime import restore_files
from avatar.conversation.loop.public_materials import bind_public_material_tools
from avatar.core.execution import run_blocking
from avatar.files.conversation.resources import scan_input, validate_output
from avatar.files.conversation.session_files import DOCUMENT_SUFFIXES, SessionFiles, read_document_page, usable_text
from avatar.files.library.delivery import SavedMaterials
from avatar.files.parsing import PLAIN_TEXT_EXTENSIONS
from avatar.sandbox.tool import AtomicSandbox
from avatar.files.parsing.images import jpeg_bytes


class TemporarySessionFiles(SessionFiles):
    def __init__(self, chat, owner, outputs, path, reads, previous):
        super().__init__(chat.chat_files, owner, None, {}, outputs=outputs, staged_reads=reads)
        self.path = path
        self.previous = previous
        self.digests = {}

    def discover(self, query, offset):
        value = query.casefold()
        documents = [(item['id'],item['filename'],len(item['data']),validate_output(item['filename'], item['data']))
                     for item in reversed(self.outputs)]
        documents.extend((item['id'],item['name'],item['size'],item['mimeType']) for item in self.previous.values()
                         if item['path'].is_file())
        matches = [{'id':identifier,'filename':name,'size':size,'content_type':mime,'origin':'generated','can_read':True}
                   for identifier,name,size,mime in documents if value in (name+' '+identifier).casefold()]
        return {'kind':'directory', 'has_content':False, 'items':matches[offset:offset+10],
                'next_offset':offset+10 if len(matches)>offset+10 else None}

    def has_read_html(self):
        return any(item['mimeType'] == 'text/html' and self.staged_reads.get(identifier) == item['sha256']
                   for identifier, item in self.previous.items())

    def staged_html(self, identifier):
        item = next((item for item in self.outputs if item['id']==identifier), None)
        if item and Path(item['filename']).suffix.lower() in ('.html','.htm'):
            return {'html_mode':'html', **item}
        return None

    def read(self, identifier, offset, page, *, sandbox, explicit=False, limit=None, vision=False):
        item = next((item for item in self.outputs if item['id']==identifier), None)
        path = None
        if item:
            data = item['data']
            name = item['filename']
            size = len(data)
            digest = self.staged_digest(item)
            mime = validate_output(name,data)
        elif (previous := self.previous.get(identifier)) and previous['path'].is_file():
            path = previous['path']
            name, size, digest, mime = (previous[key] for key in ('name','size','sha256','mimeType'))
        else:
            raise ValueError('当前临时工作区没有该文件，请重新查目录')
        extension = Path(name).suffix.lower()
        result = {'kind':'file', 'id':identifier, 'filename':name, 'size':size, 'sha256':digest,
                  'content_type':mime, 'source':'chat', 'origin':'generated', 'has_content':False}
        limit = limit or 8192
        if mime.startswith('text/') or extension in PLAIN_TEXT_EXTENSIONS:
            self._check_text_cursor(offset,page,size)
            if path:
                with path.open('rb') as stream:
                    stream.seek(offset)
                    chunk = stream.read(limit)
            else:
                chunk = data[offset:offset+limit]
            result.update(self._text_page(chunk,offset,size))
            if usable_text(result.get('text')):
                self.staged_reads[identifier] = digest
                result['has_content'] = True
        elif extension in DOCUMENT_SUFFIXES or vision and mime.startswith('image/'):
            if path is None:
                path = self.path / str(uuid.UUID(identifier))
                if not path.exists():
                    path.write_bytes(data)
            if extension in DOCUMENT_SUFFIXES:
                result.update(read_document_page(path, extension, page, offset, max(1,limit//4), explicit=explicit, vision=vision))
                result['has_content'] = bool(result.get('image_input') or any(usable_text(part.get('text')) for part in result.get('pages',())))
            else:
                try:
                    image = b64encode(jpeg_bytes(path)).decode('ascii')
                except HTTPException as error:
                    if error.status_code != 415:
                        raise
                else:
                    result.update(coverage='visual', has_content=True,
                                  image_input={'mime_type':'image/jpeg', 'data':image})
        if not result['has_content']:
            result['coverage'] = 'metadata_only'
            if sandbox:
                result['sandbox'] = '可将文件 ID 交给 run_bash 或 run_python 在独占工作区处理原件。'
        return result

    def html(self, identifier, sha256):
        if previous := self.previous.get(identifier):
            if (self.staged_reads.get(identifier)!=sha256 or previous['sha256']!=sha256
                    or previous['mimeType']!='text/html' or not previous['path'].is_file()):
                raise ValueError('请先用 read_session_file 读取本任务的 HTML 原件和摘要')
            data = previous['path'].read_bytes()
            if hashlib.sha256(data).hexdigest()!=sha256:
                raise ValueError('此前的 HTML 原件已改变')
            return previous['name'],data.decode('utf-8'),'html'
        return super().html(identifier,sha256)

    def sandbox_inputs(self):
        def read(item,maximum,keep):
            with item['path'].open('rb') as stream:
                return scan_input(stream,maximum,keep=keep,expected=item['sha256'],cache=self.digests)
        inputs = {item['id']:{'path':f"inputs/{item['id']}/{item['name']}",'scan':lambda maximum,keep,item=item:read(item,maximum,keep)}
                  for item in self.previous.values() if item['path'].is_file()}
        inputs.update({item['id']:{'path':f"inputs/{item['id']}/{item['filename']}",
                                   'read':lambda item=item:item['data']} for item in self.outputs})
        return inputs


async def bind_town_tools(chat, model, actor, caller, conversation, path, store, progress, previous):
    config, key, system, history = model
    state = await run_blocking(store.load)
    await restore_files(store,state,config)
    outputs = config.setdefault('_generated_files',[])
    owner = actor['id']
    workspace = TemporarySessionFiles(chat,owner,outputs,path,state.get('staged_html_reads'),previous)
    materials = SavedMaterials(chat.service.attachments,owner)

    def public_input(identifier,maximum,keep):
        with materials.database.connect() as db:
            row = db.execute("""SELECT filename,size,sha256 FROM attachments WHERE id=? AND user_id=?
                AND visibility='public' AND saved_at IS NOT NULL FOR SHARE""",(identifier,owner)).fetchone()
            if not row:
                raise HTTPException(409,'沙箱公开原件的授权已变化')
            source = materials.attachments.directory.new(owner,identifier+'.blob')
            with source.open('rb') as stream:
                result = scan_input(stream,maximum,keep=keep,expected=row['sha256'],cache=workspace.digests)
            if result[1]!=row['size']:
                raise HTTPException(409,'沙箱公开原件大小已变化')
            return result

    def sandbox_catalog(identifiers):
        wanted = allowed().intersection(identifiers)
        inputs = workspace.sandbox_inputs()
        if wanted:
            with materials.database.connect() as db:
                for row in db.execute("""SELECT id,filename FROM attachments WHERE id=ANY(?::text[]) AND user_id=?
                    AND visibility='public' AND saved_at IS NOT NULL""",
                    (list(wanted),owner)):
                    fid = row['id']
                    inputs[fid] = {'path':f"inputs/{fid}/{row['filename']}",'scan':lambda maximum,keep,fid=fid:public_input(fid,maximum,keep)}
        return inputs

    def sandbox(_):
        return AtomicSandbox(chat.sandbox, config, owner=owner, conversation=conversation['id'], caller=caller,
                            parent=conversation['id'], inputs_by_id=sandbox_catalog, progress=progress)

    config.update(_html_enabled=True,_sandbox_https_enabled=False)
    allowed = bind_public_material_tools(chat, config, materials, owner, store, state)
    return await bind_entry_tools(chat, model, EntryToolContext(owner, actor['aic'], conversation, []),
                                  progress=progress,sandbox=sandbox,temporary_files=workspace,snapshot=state)
