"""Account-scoped Soul bundles. ZIP paths are identifiers, never extraction destinations."""
import hashlib
import json
import os
import re
import stat
import struct
import tempfile
import uuid
from contextlib import suppress
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from avatar.core.config import application_version
from avatar.core.db import dump, event, now
from avatar.files.library.folders import ensure_filename_available, ensure_folders, validate_path
from avatar.files.uploads.buffer import upload_buffer, write_original
from avatar.files.word_pdfs import discard_original
from avatar.knowledge.library import changed
from avatar.knowledge.media import MAX_ASSET, supports_asset, validate
from avatar.knowledge.memory_files import parse_file, project_directory, read_episodes
from avatar.knowledge.soul_document import FIELDS, decode_build
from avatar.knowledge.style_traits import ProfileInit
from avatar.models.embedding import EmbeddingSettings, require_embedding

MIB = 1024**2
MAX_SOUL_PACKAGE = 512 * MIB
MAX_ENTRIES = 500
MAX_INTERVIEW = 200
MAX_OBSERVATIONS = 512
MAX_EXPANDED = 1024 * MIB
JSON_LIMITS = {'manifest.json':MIB,'soul.json':2*MIB,'memory/episodes.json':20*MIB,
               'memory/profile.json':2*MIB,'assets/index.json':2*MIB}
FILE_PATH = re.compile(r'assets/blobs/([a-f0-9]{32})\.bin')
Identifier = Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]
SHA256 = Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')]
Text200 = Annotated[str, Field(max_length=200)]
Text2000 = Annotated[str, Field(max_length=2000)]
Text4000 = Annotated[str, Field(max_length=4000)]
_MEMORY_HEADINGS = re.compile(r'^###\s+(.+?)\s*$', re.MULTILINE)
_MEMORY_SECTIONS = {'Subject','Summary','Content'}
_ENTRY_MARKER = re.compile(r'<!--\s*/?entry:')


class PackageValue(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Note(PackageValue):
    export_id: Identifier | None = None
    filename: Text200 = ''
    caption: Annotated[str, Field(max_length=8000)] = ''
    coverage: Text2000 = ''
    visual: bool | None = None
    parts: int = Field(default=0, ge=0, le=100000)


class Answer(PackageValue):
    kind: Literal['interview','followup','clarification'] = 'interview'
    question: Text2000 = ''
    answer: Text4000


class SourceMeta(PackageValue):
    avatar_name: Text200 = ''


class Soul(PackageValue):
    document: dict[str,Text4000]
    prompt: str = Field(max_length=20000)
    interview_rounds: Literal[0,3,5]
    notes: list[Note] = Field(max_length=MAX_ENTRIES)
    observations: list[Text4000] = Field(max_length=MAX_OBSERVATIONS)
    interview: list[Answer] = Field(max_length=MAX_INTERVIEW)
    source_meta: SourceMeta

    @model_validator(mode='after')
    def check_document(self):
        if set(self.document) != set(FIELDS) or not self.document['voice'].strip() or sum(map(len,self.document.values())) > 12000:
            raise ValueError('Invalid Soul document')
        if sum(len(turn.answer) for turn in self.interview) > 120000:
            raise ValueError('Invalid Soul interview')
        self.document['uncertainties'] = ''
        return self


class Episode(PackageValue):
    group: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    subject: Text200
    summary: Text2000
    content: str = Field(max_length=8000)
    timestamp: str = Field(max_length=64)

    @model_validator(mode='after')
    def check_episode(self):
        date.fromisoformat(self.group)
        datetime.fromisoformat(self.timestamp)
        return self

    @field_validator('subject','summary','content',mode='before')
    @classmethod
    def normalize_markdown(cls, value):
        if not isinstance(value,str):
            return value
        if (_ENTRY_MARKER.search(value) or '\x00' in value
                or any(heading.strip() in _MEMORY_SECTIONS for heading in _MEMORY_HEADINGS.findall(value))):
            raise ValueError('Invalid memory Markdown')
        return _MEMORY_HEADINGS.sub(lambda heading:'#'+heading[0],value)


class Profile(ProfileInit):
    model_config = ConfigDict(extra='forbid', strict=True)
    summary: Text2000
    profile_timestamp_ms: int = Field(ge=0, le=253402300799999)


class FolderCaption(PackageValue):
    path: str = Field(max_length=1024)
    description: Text2000


class Asset(PackageValue):
    export_id: Identifier
    filename: Text200
    relative_path: str = Field(max_length=1024)
    mime: Text200
    size: int = Field(gt=0, le=MAX_ASSET)
    sha256: SHA256
    caption: Text2000
    folder_captions: list[FolderCaption] = Field(max_length=20)


class Entry(PackageValue):
    path: str
    sha256: SHA256
    size: int = Field(ge=0, le=MAX_EXPANDED)


class Manifest(PackageValue):
    schema_version: Literal[1]
    format: Literal['avatar-soul-package']
    exported_at: str = Field(max_length=64)
    app_version: str = Field(max_length=64)
    include_assets: bool
    asset_count: int = Field(ge=0, le=MAX_ENTRIES)
    total_asset_bytes: int = Field(ge=0, le=MAX_EXPANDED)
    memory_episode_count: int = Field(ge=0, le=1000)
    has_profile: bool
    missing_assets: list[Text200] = Field(max_length=MAX_ENTRIES)
    files: list[Entry] = Field(max_length=MAX_ENTRIES - 1)


def _limit(name):
    if name in JSON_LIMITS:
        return JSON_LIMITS[name]
    if FILE_PATH.fullmatch(name):
        return MAX_ASSET
    raise ValueError('Invalid ZIP member name')


def _json(value):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate JSON key')
        return result

    result = json.loads(value, object_pairs_hook=unique)
    pending = [result]
    while pending:
        item = pending.pop()
        if isinstance(item,str):
            if '\x00' in item:
                raise ValueError('NUL in JSON text')
            item.encode('utf-8')
        elif isinstance(item,dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item,list):
            pending.extend(item)
    return result


def _entry(bundle, member, limit, target=None):
    digest = hashlib.sha256()
    result = bytearray() if target is None else None
    size = 0
    with bundle.open(member) as source:
        while block := source.read(MIB):
            size += len(block)
            if size > limit or size > member.file_size:
                raise ValueError('Expanded member exceeds declared size')
            digest.update(block)
            if target is None:
                result.extend(block)
            else:
                target.write(block)
    if size != member.file_size:
        raise ValueError('Invalid expanded size')
    return digest.hexdigest(), result


def _check_directory(upload):
    # zipfile allocates and parses the entire central directory on open.
    end = upload.tell()
    upload.seek(max(0,end-65557))
    tail = upload.read()
    start = tail.rfind(b'PK\x05\x06')
    if start < 0 or len(tail)-start < 22:
        raise ValueError('ZIP directory missing')
    disk, first, local_count, count, size, offset, comment = struct.unpack_from('<4H2IH',tail,start+4)
    if disk or first or count != local_count or len(tail)-start != 22+comment or offset+size != end-len(tail)+start:
        raise ValueError('Invalid ZIP directory')
    if count > MAX_ENTRIES or size > 2*MIB:
        raise HTTPException(413,'Soul 包目录超限')


def read_package(upload, scratch):
    try:
        if upload.read(4) != b'PK\x03\x04':
            raise ValueError('Invalid ZIP signature')
        upload.seek(0, os.SEEK_END)
        if upload.tell() > MAX_SOUL_PACKAGE:
            raise HTTPException(413,'Soul 包不能超过 512 MiB')
        _check_directory(upload)
        with ZipFile(upload) as bundle:
            members = {}
            total = 0
            for member in bundle.infolist():
                name = member.filename
                mode = stat.S_IFMT(member.external_attr >> 16) if member.create_system == 3 else 0
                if (name != member.orig_filename or name in members or mode not in (0,stat.S_IFREG)
                        or member.flag_bits & 1 or member.compress_type not in (ZIP_DEFLATED,ZIP_STORED)):
                    raise ValueError('Invalid ZIP member')
                limit = _limit(name)
                total += member.file_size
                if len(members) >= MAX_ENTRIES or total > MAX_EXPANDED or member.file_size > limit:
                    raise HTTPException(413,'Soul 包解压大小或文件数量超限')
                members[name] = member
            manifest = Manifest.model_validate(_json(_entry(bundle,members['manifest.json'],MIB)[1]))
            datetime.fromisoformat(manifest.exported_at)
            declared = {entry.path:entry for entry in manifest.files}
            if len(declared) != len(manifest.files) or set(declared) != set(members)-{'manifest.json'}:
                raise ValueError('Invalid ZIP manifest')
            values = {}
            for name, entry in declared.items():
                member = members[name]
                if entry.size != member.file_size:
                    raise ValueError('Mismatched member size')
                match = FILE_PATH.fullmatch(name)
                if match:
                    with (scratch / match[1]).open('xb') as output:
                        checksum, _ = _entry(bundle,member,entry.size,output)
                else:
                    checksum, content = _entry(bundle,member,entry.size)
                    values[name] = _json(content)
                if checksum != entry.sha256:
                    raise ValueError('Mismatched member digest')
            soul = Soul.model_validate(values['soul.json'])
            episodes = values['memory/episodes.json']
            profile = Profile.model_validate(values['memory/profile.json']) if 'memory/profile.json' in values else None
            if not isinstance(episodes,list) or len(episodes) != manifest.memory_episode_count or bool(profile) != manifest.has_profile:
                raise ValueError('Invalid memory manifest')
            episodes = [Episode.model_validate(item).model_dump() for item in episodes]
            index = values.get('assets/index.json',[])
            if not isinstance(index,list) or len(index) != manifest.asset_count or (not manifest.include_assets and ('assets/index.json' in values or manifest.missing_assets)):
                raise ValueError('Invalid asset manifest')
            assets = [Asset.model_validate(item) for item in index]
            if len({asset.export_id for asset in assets}) != len(assets) or len({asset.sha256 for asset in assets}) != len(assets):
                raise ValueError('Duplicate asset')
            if {f'assets/blobs/{asset.export_id}.bin' for asset in assets} != {path for path in declared if FILE_PATH.fullmatch(path)}:
                raise ValueError('Missing assets')
            if sum(asset.size for asset in assets) != manifest.total_asset_bytes:
                raise ValueError('Invalid asset total')
            asset_ids = {asset.export_id for asset in assets}
            if any(note.export_id and note.export_id not in asset_ids for note in soul.notes):
                raise ValueError('Unknown asset note')
            validated = []
            for asset in assets:
                entry = declared[f'assets/blobs/{asset.export_id}.bin']
                if (entry.sha256,entry.size) != (asset.sha256,asset.size):
                    raise ValueError('Mismatched asset digest')
                if validate_path(asset.relative_path).rsplit('/',1)[-1] != asset.filename:
                    raise ValueError('Invalid asset path')
                parent = asset.relative_path.rpartition('/')[0]
                paths = [validate_path(folder.path) for folder in asset.folder_captions]
                if len(set(paths)) != len(paths) or any(parent != path and not parent.startswith(path+'/') for path in paths):
                    raise ValueError('Invalid asset folders')
                with (scratch / asset.export_id).open('rb') as original, upload_buffer(original) as data:
                    ext, mime, kind = validate(asset.filename,data)
                if asset.mime != mime:
                    raise ValueError('Mismatched asset type')
                validated.append((asset,ext,mime,kind))
            return soul, {'episodes':episodes,'profile':profile.model_dump() if profile else None}, validated
    except (BadZipFile,ValueError,TypeError,KeyError,RuntimeError,EOFError,NotImplementedError,RecursionError):
        raise HTTPException(422,'Soul 包格式、完整性或内容校验失败') from None


_PRIVATE_TEXT = re.compile(
    r'(?i)\b(?:AVATAR_MEDIA_[\w-]+|(?:github_pat_|ghp_|sk-)[A-Za-z0-9_-]{8,}|'
    r'bearer[ \t]+[A-Za-z0-9._~+/=-]{8,}|'
    r'(?:api[_ -]?key|encrypted_key|access_token|session_id|user_id|owner_id)\s*[:=]\s*[^\s,;]+)'
)


def _redact(text, *identifiers):
    text = str(text or '')
    for identifier in identifiers:
        if len(identifier) >= 8:
            text = text.replace(identifier,'[已脱敏]')
    return _PRIVATE_TEXT.sub('[已脱敏]',text)


def _unique_asset_path(path, taken):
    if not taken(path):
        return path
    parent, separator, filename = path.rpartition('/')
    prefix = parent+separator
    name = Path(filename)
    budget = min(200,1024-len(prefix))
    for index in range(1,MAX_ENTRIES+1):
        tail = f' (导入-{index}){name.suffix}'
        room = budget-len(tail)
        if room < 1:
            break
        candidate = prefix+name.stem[:room]+tail
        if not taken(candidate):
            return candidate
    raise HTTPException(409,f'无法为 Soul 素材分配可用路径：{path}')


def _episode_sections(entry):
    from everos.core.persistence.markdown.entries import parse_structured_entry

    sections = set()

    def heading(match):
        name = match[1].strip()
        if name not in _MEMORY_SECTIONS:
            return '#'+match[0]
        if name in sections:
            raise ValueError('Duplicate memory section')
        sections.add(name)
        return match[0]

    # EverOS already split each H3 in entry.sections. Recover subheadings from the raw body.
    body = _MEMORY_HEADINGS.sub(heading,entry.body)
    return entry.sections if body==entry.body else parse_structured_entry(body).sections


def _export_memory(directory, owner, redact):
    episodes = []
    for path, _, entry in read_episodes(directory,owner):
        group = path.stem.removeprefix('episode-')
        sections = _episode_sections(entry)
        episodes.append(Episode(group=group,subject=redact(sections.get('Subject',''))[:200],
            summary=redact(sections.get('Summary',''))[:2000],content=redact(sections.get('Content',''))[:8000],
            timestamp=str(entry.inline.get('timestamp') or group+'T00:00:00+00:00')).model_dump())
        if len(episodes) > 1000:
            raise HTTPException(413,'记忆条数超过 1000，无法完整导出')
    profile = None
    if (directory/'user.md').is_file():
        front = parse_file(directory/'user.md',owner).frontmatter
        profile = Profile(summary=redact(front.get('summary',''))[:2000],explicit_info=[],
            implicit_traits=[{'traits':item['traits']} for item in front.get('implicit_traits',[])],
            profile_timestamp_ms=front.get('profile_timestamp_ms') or 0).model_dump()
    return episodes,profile


def export_package(knowledge,user,build_id,include_assets):
    uid = user['id']
    with knowledge.database.connect() as db:
        if build_id is None:
            active = db.execute('SELECT build_id FROM active_souls WHERE user_id=?',(uid,)).fetchone()
            build_id = active[0] if active else None
        row = db.execute('SELECT * FROM soul_builds WHERE id=? AND user_id=?',(build_id,uid)).fetchone()
        if not row:
            raise HTTPException(404,'未找到可导出的 Soul')
        if row['status'] != 'approved':
            raise HTTPException(409,'仅审核通过的 Soul 可导出')
        row = decode_build(row)
        originals = {asset['id']:dict(asset) for asset in db.execute(
            'SELECT * FROM knowledge_assets WHERE user_id=? AND id=ANY(?::text[])',(uid,row['asset_ids']))} if include_assets else {}
        captions = dict(db.execute('SELECT path,caption FROM knowledge_folders WHERE user_id=?',(uid,))) if originals else {}
    owner, root = knowledge.memory.scope(uid)
    directory = project_directory(root,owner,knowledge.memory.project(row))
    redact = lambda value: _redact(value,uid,owner,row['id'])
    title = redact(row['profile_snapshot'].get('avatar_name',''))[:200]
    try:
        if row['memory_fingerprint'] and not directory.is_dir():
            raise ValueError('Missing confirmed memory project')
        episodes,profile = _export_memory(directory,owner,redact)
    except (OSError,ValueError,KeyError,TypeError):
        raise HTTPException(409,'已有记忆不符合 Soul 包格式，无法完整导出') from None
    if len(row['notes']) > MAX_ENTRIES or len(row['observations']) > MAX_OBSERVATIONS:
        raise HTTPException(413,'历史说明或风格观察数量超过 Soul 包上限')
    file = tempfile.NamedTemporaryFile(prefix='avatar-soul-',suffix='.zip',delete=False)
    output = Path(file.name)
    file.close()
    try:
        with ZipFile(output,'w',compression=ZIP_DEFLATED,compresslevel=3) as bundle:
            files = []
            assets, missing, mapped = [], [], {}
            exported_paths = set()
            total = 0

            def write_json(name, value):
                raw = dump(value).encode()
                if len(raw) > _limit(name):
                    raise HTTPException(413,'Soul 包条目大小超限')
                bundle.writestr(name,raw)
                files.append({'path':name,'sha256':hashlib.sha256(raw).hexdigest(),'size':len(raw)})

            if include_assets:
                names = {note.get('id'):note.get('filename','') for note in row['notes']}
                for identifier in dict.fromkeys(row['asset_ids']):
                    asset = originals.get(identifier)
                    if not asset or not supports_asset(asset['filename']) or not knowledge.directory.available(uid,identifier,asset['size']):
                        missing.append(redact(asset['filename'] if asset else names.get(identifier) or '已删除素材')[:200])
                        continue
                    if len(assets) >= MAX_ENTRIES-5 or total+asset['size'] > MAX_EXPANDED:
                        raise HTTPException(413,'关联素材过大，可取消包含素材后重试')
                    export_id = uuid.uuid4().hex
                    path = f'assets/blobs/{export_id}.bin'
                    checksum = hashlib.sha256()
                    size = 0
                    try:
                        source = knowledge.directory.new(uid,identifier+'.blob').open('rb')
                    except FileNotFoundError:
                        missing.append(redact(asset['filename'])[:200])
                        continue
                    with source, bundle.open(path,'w') as destination:
                        while block := source.read(MIB):
                            size += len(block)
                            if size > asset['size']:
                                raise HTTPException(409,'素材在导出期间发生变化，请重试')
                            checksum.update(block)
                            destination.write(block)
                    if size != asset['size'] or checksum.hexdigest() != asset['sha256']:
                        raise HTTPException(409,'素材原件校验失败')
                    folders = (asset['relative_path'] or asset['filename']).split('/')[:-1]
                    safe_folders = [redact(folder) for folder in folders]
                    name = Path(asset['filename'])
                    relative_path = _unique_asset_path('/'.join([*safe_folders,redact(name.stem)+name.suffix]),
                                                       exported_paths.__contains__)
                    exported_paths.add(relative_path)
                    filename = relative_path.rsplit('/',1)[-1]
                    folder_captions = [
                        {'path':'/'.join(safe_folders[:i]),'description':redact(captions['/'.join(folders[:i])])[:2000]}
                        for i in range(1,len(folders)+1) if captions.get('/'.join(folders[:i]))]
                    assets.append(Asset(export_id=export_id,filename=filename,relative_path=relative_path,
                        mime=asset['mime'],size=size,sha256=asset['sha256'],caption=redact(asset['caption'])[:2000],folder_captions=folder_captions).model_dump())
                    files.append({'path':path,'sha256':asset['sha256'],'size':size})
                    mapped[identifier] = export_id
                    total += size
                    if bundle.fp.tell() > MAX_SOUL_PACKAGE:
                        raise HTTPException(413,'Soul 包不能超过 512 MiB，可取消包含素材后重试')
                if assets:
                    write_json('assets/index.json',assets)
            notes = [Note(export_id=mapped.get(note.get('id')),filename=redact(note.get('filename'))[:200],
                        caption=redact(note.get('caption'))[:8000],coverage=redact(note.get('coverage'))[:2000],
                        visual=note.get('visual'),parts=note.get('parts') or 0).model_dump(exclude_none=True)
                     for note in row['notes']]
            interview = [Answer(kind=turn['kind'],question=redact(turn.get('question'))[:2000],answer=redact(turn['answer'])[:4000]).model_dump()
                         for turn in row['interview'] if turn.get('answer') is not None]
            soul = Soul(document={key:redact(row['document'].get(key)) for key in FIELDS},prompt=redact(row['prompt']),
                interview_rounds=row['interview_rounds'],notes=notes,interview=interview,
                observations=[redact(item if isinstance(item,str) else dump(item))[:4000] for item in row['observations']],
                source_meta={'avatar_name':title})
            write_json('soul.json',soul.model_dump(exclude_none=True))
            write_json('memory/episodes.json',episodes)
            if profile:
                write_json('memory/profile.json',profile)
            manifest = Manifest(schema_version=1,format='avatar-soul-package',exported_at=now(),
                app_version=application_version(),include_assets=include_assets,asset_count=len(assets),total_asset_bytes=total,
                memory_episode_count=len(episodes),has_profile=bool(profile),missing_assets=missing,files=files)
            manifest_bytes = manifest.model_dump_json().encode()
            if sum(item['size'] for item in files)+len(manifest_bytes) > MAX_EXPANDED:
                raise HTTPException(413,'Soul 包解压大小超限')
            bundle.writestr('manifest.json',manifest_bytes)
        if output.stat().st_size > MAX_SOUL_PACKAGE:
            raise HTTPException(413,'Soul 包不能超过 512 MiB，可取消包含素材后重试')
        with knowledge.database.connect(write=True,account_scope=uid) as db:
            event(db,uid,user['username'],'导出分身 soul',build_id,actor_id=uid)
        name = re.sub(r'[^\w-]+','-',title).strip('-')[:48] or 'avatar'
        return output, f'soul-{name}-{datetime.now(timezone.utc):%Y%m%d}.zip'
    except ValidationError:
        output.unlink(missing_ok=True)
        raise HTTPException(409,'已保存的 Soul 问答或素材数据不符合导出格式') from None
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def import_package(knowledge,user,upload):
    uid = user['id']
    with tempfile.TemporaryDirectory(prefix='avatar-soul-import-') as folder:
        scratch = Path(folder)
        soul,memory,assets = read_package(upload,scratch)
        identifier = str(uuid.uuid4())
        project = knowledge.memory.project({'id':identifier,'origin':'import'})
        has_memory = bool(memory['episodes'] or memory['profile'])
        paths = []
        payload = None
        try:
            with knowledge.database.connect(write=True,account_scope=uid) as db:
                profile = knowledge.admit(db,uid)
                require_embedding(EmbeddingSettings.current(db,uid))
                total = db.execute("SELECT coalesce(sum(size),0) FROM knowledge_assets WHERE user_id=? AND source_attachment_id=''",(uid,)).fetchone()[0]
                mapped = {}
                paths_in_use = set()

                def path_taken(relative_path):
                    if relative_path in paths_in_use:
                        return True
                    try:
                        ensure_filename_available(db,uid,relative_path,table='knowledge_folders')
                    except HTTPException as error:
                        if error.status_code != 409:
                            raise
                        paths_in_use.add(relative_path)
                        return True
                    return False

                reused = 0
                for asset,ext,mime,kind in assets:
                    existing = db.execute('SELECT id FROM knowledge_assets WHERE user_id=? AND sha256=?',(uid,asset.sha256)).fetchone()
                    if existing:
                        if not knowledge.directory.available(uid,existing['id'],asset.size):
                            raise HTTPException(409,'目标账户的同内容素材缺失，请清理后重试')
                        mapped[asset.export_id] = existing['id']
                        reused += 1
                        continue
                    total += asset.size
                    if total > MAX_ASSET:
                        raise HTTPException(413,'Soul 独立素材总大小不能超过 10 GiB')
                    relative_path = _unique_asset_path(asset.relative_path,path_taken)
                    filename = relative_path.rsplit('/',1)[-1]
                    parent = relative_path.rpartition('/')[0]
                    try:
                        ensure_folders(db,uid,parent,table='knowledge_folders')
                    except HTTPException as error:
                        if error.status_code != 409:
                            raise
                        raise HTTPException(409,f'Soul 素材的目标目录与已有文件冲突：{parent}') from None
                    for item in asset.folder_captions:
                        db.execute("UPDATE knowledge_folders SET caption=? WHERE user_id=? AND path=? AND caption=''",
                                   (item.description,uid,item.path))
                    target_id = str(uuid.uuid4())
                    path = knowledge.directory.new(uid,target_id+'.blob')
                    with (scratch / asset.export_id).open('rb') as original, upload_buffer(original) as data:
                        write_original(path,data,extension=ext)
                    paths.append(path)
                    db.execute("""INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,caption,created_at,relative_path,source_attachment_id)
                        VALUES(?,?,?,?,?,?,?,?,?,?,'')""",(target_id,uid,filename,mime,asset.size,asset.sha256,kind,asset.caption,now(),relative_path))
                    mapped[asset.export_id] = target_id
                    paths_in_use.add(relative_path)
                asset_ids = list(mapped.values())
                captions = knowledge.captions(db,uid,asset_ids)
                if paths:
                    changed(db,uid,analyse=False)
                tree = {'project':project}
                if has_memory:
                    owner,root = knowledge.memory.scope(uid)
                    state = root.resolve()/'.avatar-worker'/owner/project
                    if state.resolve() != state:
                        raise HTTPException(409,'记忆目录归属异常')
                    state.mkdir(parents=True,mode=0o700)
                    payload = state/'import.json'
                    with os.fdopen(os.open(payload,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w',encoding='utf-8') as file:
                        encoded = dump(memory)
                        file.write(encoded)
                    tree['import'] = {'pending':True,'digest':hashlib.sha256(encoded.encode()).hexdigest()}
                notes = []
                for note in soul.notes:
                    value = note.model_dump(exclude_none=True)
                    ref = value.pop('export_id',None)
                    if ref:
                        value['id'] = mapped[ref]
                    notes.append(value)
                status = 'queued' if has_memory else 'pending'
                stage = '等待导入记忆并重建索引' if has_memory else '导入完成，等待管理员审核'
                stamp = now()
                db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,asset_captions,profile_snapshot,profile_revision,status,stage,
                    created_at,updated_at,document,notes,observations,interview,interview_rounds,phase,progress,origin,memory_tree)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'draft',?,'import',?)""",
                    (identifier,uid,soul.prompt,dump(asset_ids),dump(captions),profile['profile'],profile['last_modified_at'],
                     status,stage,stamp,stamp,dump(soul.document),dump(notes),dump(soul.observations),
                     dump([item.model_dump() for item in soul.interview]),soul.interview_rounds,0 if has_memory else 100,dump(tree)))
                event(db,uid,user['username'],'导入分身 soul',identifier,actor_id=uid)
                if not has_memory:
                    event(db,uid,'system','soul 构建完成，等待审核',identifier)
        except BaseException:
            if payload:
                payload.unlink(missing_ok=True)
                with suppress(OSError):
                    payload.parent.rmdir()
            for path in paths:
                discard_original(path)
            raise
        return {'id':identifier,'status':status,'imported_assets':len(paths),'reused_assets':reused,'memory_nodes':len(memory['episodes'])}
