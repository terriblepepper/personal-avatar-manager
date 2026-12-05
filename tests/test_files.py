"""资料上传、批量操作、访问范围和文件存储。"""
import asyncio
import hashlib
import threading
from tempfile import TemporaryFile

import pytest

from avatar.core.user_storage import UserBlobs, user_root
from avatar.files.library.attachments import MAX_STORED_SIZE
from avatar.files.uploads.buffer import upload_buffer, upload_work
from avatar.knowledge.media import MAX_ASSET
from tests.support import current_user_id, upload, upload_profile


def batch(user, action, ids=(), folders=()):
    return user.post('/api/me/attachments/batch', json={'action': action, 'ids': list(ids), 'folders': list(folders)})

def inventory(user):
    return {r['filename']: r for r in user.get('/api/me/attachments').json()}

def test_folder_permissions_inherit_without_overwriting_manual_files_or_child_folders(context):
    app, user, _ = context
    first = upload(user, 'first.txt', 'parent/first.txt')
    fixed = upload(user, 'fixed.txt', 'parent/fixed.txt')
    child = upload(user, 'child.txt', 'parent/sub/child.txt')
    assert user.patch('/api/me/attachments/' + fixed['id'], json={'visibility': 'private'}).status_code == 200
    assert batch(user, 'public', folders=['parent']).status_code == 200
    rows = inventory(user)
    assert rows['first.txt']['visibility'] == 'public' and (not rows['first.txt']['visibility_override'])
    assert rows['fixed.txt']['visibility'] == 'private' and rows['fixed.txt']['visibility_override']
    assert rows['child.txt']['visibility'] == 'public'
    assert upload(user, 'new.txt', 'parent/sub/new.txt')['visibility'] == 'public'
    assert batch(user, 'private', folders=['parent/sub']).status_code == 200
    assert batch(user, 'private', folders=['parent']).status_code == 200
    assert batch(user, 'public', folders=['parent']).status_code == 200
    assert inventory(user)['child.txt']['visibility'] == 'private'
    assert inventory(user)['new.txt']['visibility'] == 'private'
    assert batch(user, 'public', ids=[child['id']]).status_code == 200
    assert batch(user, 'private', folders=['parent']).status_code == 200
    assert inventory(user)['child.txt']['visibility'] == 'public'
    assert user.patch('/api/me/attachments/' + first['id'], json={'caption': 'note'}).status_code == 200
    assert batch(user, 'public', folders=['parent']).status_code == 200
    assert inventory(user)['first.txt']['visibility'] == 'public'
    tree = user.get('/api/me/material-folders').json()
    assert tree['visibility']['parent'] == 'public' and tree['visibility']['parent/sub'] == 'private'

def test_folder_publish_save_names_and_index_generation(context):
    app, user, _ = context
    inherited = upload(user, 'first.txt', 'root/first.txt')
    assert batch(user, 'public', folders=['root']).json()['changed_count'] == 1
    assert inventory(user)['first.txt']['saved_at']
    assert batch(user, 'public', folders=['root']).json()['changed_count'] == 0
    second = upload(user, 'second.txt', 'root/notes/second.txt')
    assert second['saved_at']
    owner=current_user_id(user)
    with app.state.database.connect(write=True) as db:
        db.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
            VALUES(?,'folder-test','{}','{}','1','1','1')""",(owner,))
        db.execute('UPDATE attachments SET saved_at=NULL WHERE id=?',(inherited['id'],))
        db.execute("DELETE FROM data_migrations WHERE name='inherited-public-material-save-v1'")
    app.state.database.initialize()
    public='/api/avatars/folder-test/attachments/'
    assert user.get(public+inherited['id']).content==b'first.txt'
    assert user.get(public+second['id']).content==b'second.txt'
    assert batch(user,'private',ids=[inherited['id']]).status_code==200
    assert user.get(public+inherited['id']).status_code==404
    assert user.post('/api/me/attachments', content=b'other', headers={
        'X-Attachment-Filename':'first.txt', 'X-Attachment-Relative-Path':'root/first.txt'}).status_code == 409
    assert user.post('/api/me/material-folders',json={'path':'root/first.txt/nested'}).status_code == 409
    assert user.patch('/api/me/material-folders',json={'path':'root/notes','caption':'notes'}).status_code == 200
    def generations():
        with app.state.database.connect() as db:
            return dict(db.execute("SELECT file_id,generation FROM file_rag_documents WHERE source='profile'"))
    before = generations()
    assert user.patch('/api/me/material-folders',json={'path':'root','new_name':'new'}).status_code == 200
    after = generations()
    assert after[inherited['id']] == before[inherited['id']]
    assert after[second['id']] == before[second['id']] + 1
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE attachments SET relative_path='new/notes/first.txt' WHERE id=?",(inherited['id'],))
    assert generations()[inherited['id']] == after[inherited['id']] + 1


def test_library_page_counts_search_and_directory_boundaries(context):
    app, user, admin = context
    cid = user.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    library = f'/api/conversations/{cid}/file-library'
    create=lambda path: upload(user,path.rsplit('/',1)[-1],path)
    target=create('a_%/inner/notes.txt')
    create('a_%other/unrelated.txt')
    create('FinalXY.txt')
    for i in range(8):create('root-'+str(i)+'.txt')
    upload(admin,'foreign.txt')
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE attachments SET animation_metadata=? WHERE id=?",
                   ('{"title":"研究进度 Straße oﬃce οδός ıgloo","tags":["Final_%"]}',target['id']))
        has_icu=db.execute("""SELECT EXISTS(SELECT FROM pg_collation WHERE collnamespace='pg_catalog'::regnamespace
            AND collprovider='i' AND collname IN ('unicode','und-x-icu'))""").fetchone()[0]
    def page(**params):
        response = user.get(library, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    assert admin.get(library).status_code == 404
    root=page()
    assert root['total']==11 and len(root['items'])==10
    assert [r['id'] for r in root['items'][:2]]==['folder:a_%','folder:a_%other']
    assert root['items'][0]['count']==1 and root['items'][0]['size']==len(b'notes.txt')
    assert len(page(offset=10)['items'])==1 and page(offset=11)['items']==[]
    assert page(folder='a_%')['items'][0]['path']=='a_%/inner'
    assert [r['id'] for r in page(folder='a_%',recursive=True)['items']]==[target['id']]
    queries=['研究','final_%','STRASSE','ıgloo']
    if has_icu:queries.extend(['office','οδόσ','ΟΔΌΣ'])
    for query in queries:
        assert [r['id'] for r in page(search=query,folder='a_%other')['items']]==[target['id']],query
    assert page(search='finalxx')['total']==0
    assert page(search='igloo')['total']==0


def test_batch_file_permissions_and_mixed_folder_delete_are_atomic_and_owner_only(context):
    app, user, admin = context
    first = upload(user, 'first.txt', 'dir/first.txt')
    second = upload(user, 'second.txt', 'dir/sub/second.txt')
    third = upload(user, 'third.txt')
    assert batch(user, 'public', ids=[first['id'], third['id']]).status_code == 200
    assert batch(user, 'private', ids=[first['id'], third['id']]).status_code == 200
    assert batch(admin, 'delete', ids=[first['id']]).status_code == 404
    assert batch(user, 'delete', ids=[third['id'], 'missing']).status_code == 404
    assert user.get(third['download_url']).status_code == 200
    done = batch(user, 'delete', ids=[first['id'], third['id']], folders=['dir', 'dir/sub'])
    assert done.status_code == 200 and done.json()['changed_count'] == 3
    assert done.json()['files'] == [] and done.json()['items'] == []
    assert not list(app.state.service.attachments.directory.glob('*.blob'))
    assert batch(user, 'delete').status_code == 422

def test_material_folder_rename_and_review_download_are_scoped(context):
    _, user, admin = context
    folders = '/api/me/material-folders'
    created = user.post(folders, json={'path': 'staging', 'caption': 'Review'})
    assert created.status_code == 201 and created.json()['captions']['staging'] == 'Review'
    original = upload(user, 'draft.txt', 'staging/draft.txt')
    own = original['download_url']
    review = '/api/admin/attachments/' + original['id']
    rename = own + '/name'
    assert admin.get(own).status_code == 404
    assert user.get(review).status_code == 403
    result = admin.get(review)
    assert result.status_code == 200 and result.content == b'draft.txt'
    assert admin.patch(rename, json={'new_name': 'revised.txt'}).status_code == 404
    revised = user.patch(rename, json={'new_name': 'revised.txt'})
    assert revised.status_code == 200, revised.text
    assert revised.json()['files'][0]['relative_path'] == 'staging/revised.txt'
    assert user.get(own).content == b'draft.txt'

    rebuilt = user.post('/api/me/file-index/rebuild', json={})
    assert rebuilt.status_code == 200, rebuilt.text
    assert any(row['file_id'] == original['id'] and row['status'] == 'queued' for row in rebuilt.json()['items'])
    removal = {'path': 'staging', 'recursive': True}
    assert admin.request('DELETE', folders, json=removal).status_code == 404
    deleted = user.request('DELETE', folders, json=removal)
    assert deleted.status_code == 200, deleted.text
    assert 'staging' not in deleted.json()['items'] and user.get(own).status_code == 404


def test_chat_file_http_lifecycle_is_scoped(context):
    _, user, admin = context
    cid = user.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    other = admin.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    session = f'/api/conversations/{cid}'
    files = session + '/files'
    assert admin.get(files).status_code == 404
    uploaded = user.post(files, files={'file': ('work.txt', b'chat original', 'text/plain')})
    assert uploaded.status_code == 201, uploaded.text
    file_id = uploaded.json()['file_id']
    original = files + '/' + file_id
    listing = user.get(files)
    assert listing.status_code == 200
    assert [row['id'] for row in listing.json()] == [file_id]
    assert admin.get(original).status_code == 404
    assert admin.get(f'/api/conversations/{other}/files/{file_id}').status_code == 404

    details = {'description': 'Context supplied by the owner'}
    assert admin.patch(original, json=details).status_code == 404
    result = user.patch(original, json=details)
    assert result.status_code == 200, result.text
    assert result.json()['items'][0]['description'] == details['description']
    reference = original + '/reference'
    assert admin.patch(reference, json={'enabled': False}).status_code == 404
    result = user.patch(reference, json={'enabled': False})
    assert result.status_code == 200 and result.json()['items'][0]['referenced'] is False
    own = upload(user, 'notes.txt')
    foreign = upload(admin, 'private.txt')
    copy_url = files + '/reference'
    assert user.post(copy_url, json={'source': 'profile', 'id': foreign['id']}).status_code == 404
    copied = user.post(copy_url, json={'source': 'profile', 'id': own['id']})
    assert copied.status_code == 201, copied.text
    assert user.get(files + '/' + copied.json()['file_id']).content == b'notes.txt'

    promoted = user.post(original + '/promote', json={'caption': 'Retain the original'})
    assert promoted.status_code == 200, promoted.text
    saved = '/api/me/attachments/' + promoted.json()['attachment_id']
    download = user.get(original)
    assert download.status_code == 200 and download.content == b'chat original'
    assert admin.delete(original).status_code == 404
    removed = user.delete(original)
    assert removed.status_code == 200, removed.text
    assert [row['id'] for row in removed.json()['items']] == [copied.json()['file_id']]
    assert user.get(original).status_code == 404
    assert user.get(saved).content == b'chat original'

    effort = session + '/reasoning-effort'
    assert admin.patch(effort, json={'reasoning_effort': None}).status_code == 404
    updated = user.patch(effort, json={'reasoning_effort': None})
    assert updated.status_code == 200 and updated.json() == user.get(effort).json()
    diagram = session + '/diagrams/promote'
    mermaid = {'source': 'graph TD; A-->B;', 'new_name': 'flow.mmd'}
    assert admin.post(diagram, json=mermaid).status_code == 404
    result = user.post(diagram, json=mermaid)
    assert result.status_code == 200, result.text
    assert user.get('/api/me/attachments/' + result.json()['attachment_id']).content == mermaid['source'].encode()


def test_diagram_resource_http_requires_login_and_returns_checked_resources(context, monkeypatch):
    from base64 import b64decode
    from io import BytesIO

    import httpx
    from fastapi.testclient import TestClient
    from PIL import Image

    from avatar.api import diagram_routes

    app, user, _ = context
    image_path = '/api/diagrams/image'
    icons_path = '/api/diagrams/icons'
    image_body = {'url': 'https://diagram.example/picture.jpg'}
    icons_body = {'prefix': 'lucide', 'names': ['activity']}
    jpeg = BytesIO()
    Image.new('RGB', (2, 1), 'red').save(jpeg, format='JPEG')
    icons = {'prefix': 'lucide', 'icons': {'activity': {'body': '<path d="M1 1L2 2"/>'}}}
    requests = []

    async def resolve(host, port):
        assert port == 443
        return '8.8.8.8'

    def fetch(request):
        assert request.url.scheme == 'https' and request.url.host == '8.8.8.8'
        requests.append(request.url.path)
        if request.url.path == '/picture.jpg':
            assert request.headers['Host'] == 'diagram.example'
            return httpx.Response(200, content=jpeg.getvalue())
        assert request.url.path == '/lucide.json' and request.url.params['icons'] == 'activity'
        return httpx.Response(200, json=icons)

    upstream = httpx.AsyncClient

    def intercepted_client(**options):
        options['transport'] = httpx.MockTransport(fetch)
        return upstream(**options)

    monkeypatch.setattr(diagram_routes, 'resolve_public', resolve)
    monkeypatch.setattr(diagram_routes.httpx, 'AsyncClient', intercepted_client)
    anonymous = TestClient(app)
    try:
        assert anonymous.post(image_path, json=image_body).status_code == 401
        assert anonymous.post(icons_path, json=icons_body).status_code == 401
    finally:
        anonymous.close()
    assert requests == []

    result = user.post(image_path, json=image_body)
    assert result.status_code == 200, result.text
    prefix, data = result.json()['data_url'].split(',', 1)
    assert prefix == 'data:image/png;base64'
    with Image.open(BytesIO(b64decode(data, validate=True))) as image:
        assert image.format == 'PNG' and image.size == (2, 1)
    response = user.post(icons_path, json=icons_body)
    assert response.status_code == 200 and response.json() == icons
    assert requests == ['/picture.jpg', '/lucide.json']


def test_soul_batch_delete_rejects_in_use_material_without_partial_changes(context):
    app, user, admin = context
    first = user.post('/api/me/knowledge/assets', files={'file': ('one.txt', b'one')}).json()
    second = user.post('/api/me/knowledge/assets', files={'file': ('two.txt', b'two')}).json()
    url = '/api/me/knowledge/assets/batch'
    assert user.post(url, json={'action': 'public', 'ids': [first['id']]}).status_code == 422
    assert admin.post(url, json={'action': 'delete', 'ids': [first['id']]}).status_code == 404
    assert user.post(url, json={'action': 'delete', 'ids': [first['id'], 'missing']}).status_code == 404
    owner = current_user_id(user)
    with app.state.database.connect(write=True) as db:
        db.execute("INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,created_at,updated_at) VALUES('batch-build',?,'',?,'{}','','running','','now','now')", (owner, '["' + second['id'] + '"]'))
    response = user.post(url, json={'action': 'delete', 'ids': [first['id'], second['id']]})
    assert response.status_code == 409
    assert user.get('/api/me/knowledge/assets/' + first['id']).status_code == 200
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE soul_builds SET status='failed' WHERE id='batch-build'")
    assert user.post(url, json={'action': 'delete', 'ids': [first['id'], second['id']]}).status_code == 200
    assert not user.get('/api/me/knowledge').json()['assets']

def test_cancelled_upload_keeps_mapping_alive_until_worker_exits():
    entered = threading.Event()
    release = threading.Event()
    seen = []

    def read(data):
        entered.set()
        release.wait(2)
        seen.append(data[:])

    async def run(data):
        task = asyncio.create_task(upload_work(read, data))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    with TemporaryFile() as file:
        file.write(b'original')
        with upload_buffer(file) as data:
            asyncio.run(run(data))
    assert seen == [b'original']

def test_interrupted_delete_recovers_committed_and_uncommitted_originals(context):
    from avatar.files.library.attachments import AttachmentService
    app, user, _ = context
    item = upload(user, 'recover.txt')
    directory = app.state.service.attachments.directory
    original = directory / (item['id'] + '.blob')
    original.replace(directory / ('.removed-' + item['id'] + '-interrupted'))
    orphan = original.parent / '.removed-00000000-0000-0000-0000-000000000000-interrupted'
    orphan.write_bytes(b'deleted')
    AttachmentService(app.state.database)
    assert user.get(item['download_url']).content == b'recover.txt'
    assert not orphan.exists() and (not list(directory.glob('.removed-*')))

def test_profile_quota_counts_staged_and_saved_files_and_releases_on_delete(context):
    app, user, _ = context
    first = upload_profile(user, 'first.txt', b'a').json()
    uid = current_user_id(user)
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE attachments SET size=? WHERE id=?', (MAX_STORED_SIZE - 1, first['id']))
    second = upload_profile(user, 'second.txt', b'b')
    assert second.status_code == 201, second.text
    before = set(app.state.service.attachments.directory.glob('*.blob'))
    assert upload_profile(user, 'overflow.txt', b'c').status_code == 413
    assert set(app.state.service.attachments.directory.glob('*.blob')) == before
    assert user.patch('/api/me/attachments/' + second.json()['id'], json={'caption': ''}).status_code == 200
    assert user.delete('/api/me/attachments/' + first['id']).status_code == 200
    assert upload_profile(user, 'after-delete.txt', b'd').status_code == 201

def test_soul_quota_exempts_live_imports_and_charges_retained_copies(context):
    app, user, admin = context
    assets = '/api/me/knowledge/assets'
    first = user.post(assets, files={'file': ('first.txt', b'first')}).json()
    direct_source = upload_profile(user, 'first.txt', b'first', caption='').json()
    conflict = user.post(assets + '/import', json={'attachment_id': direct_source['id']})
    assert conflict.status_code == 409 and 'first.txt' in conflict.json()['detail']
    assert user.get('/api/me/knowledge').json()['quota']['used_bytes'] == len(b'first')
    with app.state.database.connect(write=True) as db:
        db.execute('UPDATE knowledge_assets SET size=? WHERE id=?', (MAX_ASSET, first['id']))
    source = upload_profile(user, 'source.txt', b'private source').json()
    request = {'attachment_id': source['id'], 'folder': 'archive'}
    imported = user.post(assets + '/import', json=request).json()
    assert imported['source_attachment_id'] == source['id']
    assert user.post(assets + '/import', json=request).json()['id'] == imported['id']
    assert admin.post(assets + '/import', json=request).status_code == 404
    assert user.get('/api/me/knowledge').json()['quota']['used_bytes'] == MAX_ASSET
    assert user.delete('/api/me/attachments/' + source['id']).status_code == 200
    view = user.get('/api/me/knowledge').json()
    assert view['quota']['used_bytes'] == MAX_ASSET + len(b'private source')
    assert next(row for row in view['assets'] if row['id'] == imported['id'])['source_attachment_id'] == ''
    assert user.get(assets + '/' + imported['id']).content == b'private source'
    assert user.post(assets, files={'file': ('overflow.txt', b'overflow')}).status_code == 413
    assert user.post(assets, files={'file': ('first.txt', b'first')}).json()['id'] == first['id']
    assert admin.get(assets + '/' + imported['id']).status_code == 404
    other = upload_profile(user, 'other.txt', b'other').json()
    assert user.post(assets + '/import', json={'attachment_id': other['id']}).status_code == 201
    assert user.delete(assets + '/' + first['id']).status_code == 200
    assert user.post(assets, files={'file': ('after.txt', b'after')}).status_code == 201


def test_soul_path_conflicts_and_duplicate_intent(context):
    from concurrent.futures import ThreadPoolExecutor
    app, user, _ = context
    assets = '/api/me/knowledge/assets'
    folders = '/api/me/knowledge/folders'

    def send(data, path='work/note.txt', caption='note'):
        return user.post(assets, files={'file': (path.rsplit('/', 1)[-1], data)},
                         data={'relative_path': path, 'caption': caption})

    first = send(b'A').json()
    assert send(b'A').json()['id'] == first['id']
    for path, caption in [('else/note.txt', 'note'), ('work/note.txt', 'revised')]:
        duplicate = send(b'A', path, caption)
        assert duplicate.status_code == 409 and 'work/note.txt' in duplicate.json()['detail']
    assert send(b'B').status_code == 409
    assert user.post(folders, json={'path': 'work/note.txt/child'}).status_code == 409
    assert send(b'child', 'work/note.txt/child.txt').status_code == 409
    assert user.post(folders, json={'path': 'work/box.txt'}).status_code == 201
    assert send(b'box', 'work/box.txt').status_code == 409
    legacy = send(b'legacy', 'legacy.txt').json()
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE knowledge_assets SET relative_path='' WHERE id=?", (legacy['id'],))
    assert user.patch(folders, json={'path': 'work', 'new_name': 'legacy.txt'}).status_code == 409
    root = send(b'root', 'root.txt').json()
    assert user.patch(assets + '/' + root['id'] + '/name', json={'new_name': 'legacy.txt'}).status_code == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda content: send(content, 'work/race.txt').status_code, (b'x', b'y')))
    assert sorted(statuses) == [201, 409]

def test_uploads_over_old_single_file_limit_use_disk_backed_buffers(context):
    app, user, _ = context
    data = b'a' * (10 * 1024 * 1024 + 1)
    profile = upload_profile(user, 'large.txt', data)
    assert profile.status_code == 201, profile.text
    soul = user.post('/api/me/knowledge/assets', files={'file': ('large.txt', data)})
    assert soul.status_code == 201, soul.text
    cid = user.post('/api/conversations', json={'channel':'assistant'}).json()['id']
    chat = user.post('/api/conversations/' + cid + '/files', files={'file':('large.txt', data)})
    assert chat.status_code == 201, chat.text
    result = chat.json()
    item = next(row for row in result['items'] if row['id'] == result['file_id'])
    assert item['size'] == len(data)
    assert user.get(profile.json()['download_url']).content == data
    assert user.get('/api/me/knowledge/assets/' + soul.json()['id']).content == data

def test_soul_legacy_source_links_require_provenance_and_current_owner(context):
    app, user, admin = context
    source = upload_profile(user, 'source.txt', b'same content').json()
    material = user.post('/api/me/knowledge/assets', files={'file': ('copy.txt', b'same content')}).json()
    owner = current_user_id(user)
    assert app.state.knowledge.asset(owner, material['id'])['source_attachment_id'] == ''
    assets = '/api/me/knowledge/assets'
    mismatch = user.post(assets, files={'file': ('other.txt', b'other')}).json()
    foreign = upload_profile(admin, 'private.txt', b'foreign bytes').json()
    wrong_owner = user.post(assets, files={'file': ('private.txt', b'foreign bytes')}).json()
    valid = upload_profile(user, 'live.txt', b'live').json()
    kept = user.post(assets + '/import', json={'attachment_id': valid['id']}).json()
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE knowledge_assets SET source_attachment_id='missing' WHERE id=?", (material['id'],))
        db.execute('UPDATE knowledge_assets SET source_attachment_id=? WHERE id=?', (source['id'], mismatch['id']))
        db.execute('UPDATE knowledge_assets SET source_attachment_id=? WHERE id=?', (foreign['id'], wrong_owner['id']))
        db.execute("DELETE FROM data_migrations WHERE name='soul-live-asset-sources-v1'")
    app.state.database.initialize()
    assert app.state.knowledge.asset(owner, material['id'])['source_attachment_id'] == ''
    assert app.state.knowledge.asset(owner, mismatch['id'])['source_attachment_id'] == ''
    assert app.state.knowledge.asset(owner, wrong_owner['id'])['source_attachment_id'] == ''
    assert app.state.knowledge.asset(owner, kept['id'])['source_attachment_id'] == valid['id']


def test_streamed_upload_batch_completion_and_download(context):
    import uuid
    import httpx

    app, user, _ = context
    batch = uuid.uuid4().hex
    assert upload_profile(user, 'old.txt', b'older audit row without batch').status_code == 201
    chunks = (b'first chunk\n', b'second chunk\n')

    async def body():
        for chunk in chunks:
            yield chunk

    async def upload():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url=str(user.base_url),
                                     cookies=dict(user.cookies.items()),headers={'X-CSRF-Token':user.headers['X-CSRF-Token']}) as client:
            return await client.post('/api/me/attachments', content=body(), headers={
                'Content-Type':'application/octet-stream','X-Attachment-Filename':'streamed.txt','X-Upload-Batch':batch,
            })

    saved = asyncio.run(upload())
    assert saved.status_code == 201, saved.text
    endpoint = f'/api/me/upload-batches/{batch}/complete'
    expected = {'completed':1,'skipped':1,'failed':0}
    for _ in range(2):
        result = user.post(endpoint, json={'kind':'profile','selected':2,'skipped':1})
        assert result.status_code == 200, result.text
        assert result.json() == expected
    download = user.get('/api/me/attachments/' + saved.json()['id'])
    assert download.status_code == 200 and download.content == b''.join(chunks)
    with app.state.database.connect() as db:
        assert db.execute('SELECT count(*) FROM agent_notifications WHERE dedupe_key=?',
                          ('upload:profile:' + batch,)).fetchone()[0] == 1


@pytest.mark.parametrize('cancel_early', [False, True])
def test_rag_stream_preserves_events_and_closes_the_model(cancel_early):
    from contextlib import aclosing
    from types import SimpleNamespace
    from avatar.rag.service import MaterialRag

    async def exercise():
        closed = asyncio.Event()
        messages = [{'type':'status','stage':'generating'}, {'type':'delta','text':'first'},
                    {'type':'delta','text':'second'}, {'type':'usage','usage':{'input_tokens':7}}]

        async def model_stream(*args):
            try:
                yield messages[0]
                if cancel_early:
                    await asyncio.Event().wait()
                for event in messages[1:]:
                    yield event
            finally:
                closed.set()

        rag = object.__new__(MaterialRag)
        rag.chat = SimpleNamespace(model_client=SimpleNamespace(stream=model_stream))
        config = {'_material_sources':[{'filename':'report.txt', 'type':'RAG'}]}
        async with aclosing(rag.stream((config, '', '', []), 'question')) as stream:
            assert await anext(stream) == messages[0]
            if not cancel_early:
                assert [item async for item in stream] == [
                    *messages[1:], {'type':'delta','text':'\n\n> 引用来源：\n> report.txt · RAG  \n'}]
        assert closed.is_set(), 'closing the stream must finish cleanup of the model iterator'

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


@pytest.mark.parametrize('cancel_early', [False, True])
def test_agent_rag_stream_reconciles_preview_and_joins_generation(cancel_early):
    from contextlib import aclosing
    from avatar.models.client import ModelResult
    from avatar.rag.service import MaterialRag

    async def exercise():
        released = asyncio.Event()
        closed = asyncio.Event()

        async def run(rag, context, message, *, progress, on_delta):
            try:
                on_delta('draft')
                await released.wait()
                progress({'type':'status', 'stage':'thinking', 'reset_reply':True})
                on_delta('final')
                return ModelResult('final text', {'input_tokens':7})
            finally:
                closed.set()

        rag = object.__new__(MaterialRag)
        rag.agent_answer = run
        async with aclosing(rag.stream(({'_avatar_agent':True}, '', '', []), 'question')) as stream:
            assert await anext(stream) == {'type':'delta', 'text':'draft'}
            if not cancel_early:
                released.set()
                assert [event async for event in stream] == [
                    {'type':'status', 'stage':'thinking', 'reset_reply':True},
                    {'type':'delta', 'text':'final'},
                    {'type':'delta', 'text':' text'},
                    {'type':'usage', 'usage':{'input_tokens':7}},
                ]
        assert closed.is_set()

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


# Owner layout and containment smoke checks

def test_new_originals_and_uploads_use_owner(context):
    app,client,admin=context
    database=app.state.database
    uid=current_user_id(client)
    blobs=UserBlobs(database,'attachments','attachments')
    path=blobs.new(uid,'example.blob');path.write_bytes(b'original')
    assert path.parent==database.data_dir/'users'/uid/'attachments'
    response=client.post('/api/me/attachments',content=b'kept original',headers={'X-Attachment-Filename':'kept.txt'})
    assert response.status_code==201,response.text
    item=response.json();original=blobs/(item['id']+'.blob')
    assert original.parent == path.parent and client.get(item['download_url']).content == b'kept original'
    assert path.read_bytes() == b'original'

    with pytest.raises(ValueError):user_root(database.data_dir,'../other')
    with pytest.raises(ValueError):blobs/'../private'


def test_symlink_owner_is_rejected(context):
    app,client,_=context
    base=app.state.database.data_dir
    (base/'users').mkdir(exist_ok=True)
    (base/'users'/'linked').symlink_to(base,target_is_directory=True)
    with pytest.raises(ValueError):user_root(base,'linked')


def test_snapshot_attachments_batch_respects_owner_and_preserves_reference_order(context):
    import json
    from avatar.core.db import dump, now
    app, user, admin = context
    uid = current_user_id(user)
    rows = [upload(user, name) for name in ('a.txt','b.txt','c.txt')]
    foreign = upload(admin, 'private.txt')
    refs = [{'id':row['id'],'caption':str(index)} for index,row in enumerate([*rows,foreign])]
    snapshot = {'name':'旧资料','attachments':refs}
    untouched = '{"name": "保留原格式"}'
    with app.state.database.connect(write=True) as db:
        db.executemany("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
            VALUES(?,?,?,?,'approved',?)""", [(sid,uid,now(),body,now()) for sid,body in
            [('referenced',dump(snapshot)),('untouched',untouched)]])
    history = user.get('/api/records/history').json()['items']
    previous = next(item for item in history if item['id'] == 'referenced')
    assert [(f['id'],f['caption']) for f in previous['attachments']] == [(r['id'],str(i)) for i,r in enumerate(rows)]
    assert user.delete('/api/me/attachments/'+rows[1]['id']).status_code == 200
    with app.state.database.connect() as db:
        stored = {r['id']:r['snapshot'] for r in db.execute('SELECT id,snapshot FROM profile_submissions WHERE user_id=?',(uid,))}
    assert stored['untouched'] == untouched
    assert json.loads(stored['referenced']) == {**snapshot,'attachments':[refs[0],refs[2],refs[3]]}


def test_chat_multipart_limits_each_file_before_spooling(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import httpx
    from fastapi import FastAPI
    from starlette import formparsers
    from avatar.api import chat_file_routes
    from avatar.files.uploads import validation

    assert validation.MAX_CHAT_UPLOAD == 100 * 1024**2
    monkeypatch.setattr(validation, 'MAX_SOURCE_BYTES', 32)
    monkeypatch.setattr(validation, 'MAX_CHAT_UPLOAD', 32)
    opened, stored, written = [], [], []
    original_spool = formparsers.SpooledTemporaryFile
    def spool(*args, **kwargs):
        file = original_spool(*args, **kwargs)
        opened.append(file)
        written.append(0)
        write = file.write
        def measure(chunk):
            written[-1] += len(chunk)
            return write(chunk)
        file.write = measure
        return file
    monkeypatch.setattr(formparsers, 'SpooledTemporaryFile', spool)

    async def store(user, conversation, filename, data, **kwargs):
        stored.append((filename, len(data)))
        return {'size': len(data)}
    app = FastAPI()
    app.include_router(chat_file_routes.router)
    app.dependency_overrides[chat_file_routes.current_user] = lambda: {'id':'user'}
    app.state.chat = SimpleNamespace(chat_files=SimpleNamespace(upload=store,
        session=lambda *args, **kwargs: None, database=SimpleNamespace(connect=nullcontext)))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://unit.invalid') as client:
            for name, size, status in [('exact.HTML',32,201), ('large.hTm',33,413), ('ordinary.txt',32,201), ('large.txt',33,413)]:
                payload = b'x' * size
                multipart = httpx.Request('POST','http://unit.invalid',files={'file':(name,payload)})
                raw = multipart.read()
                start = raw.index(payload)
                tail_read = False
                async def chunks():
                    nonlocal tail_read
                    yield raw[:start + 32]
                    yield raw[start + 32:start + size]
                    tail_read = True
                    yield raw[start + size:]
                response = await client.post('/api/conversations/chat/files',content=chunks(),
                    headers={'content-type':multipart.headers['content-type']})
                assert response.status_code == status, response.text
                assert tail_read == (status == 201)
                assert opened[-1].closed
                assert written[-1] == (size if status == 201 else 32)
            async def interrupted():
                yield raw[:start + 32]
                raise asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError):
                await client.post('/api/conversations/chat/files', content=interrupted(),
                    headers={'content-type':multipart.headers['content-type']})
            assert opened[-1].closed
        assert stored == [('exact.HTML',32), ('ordinary.txt',32)]
    asyncio.run(check())


def test_internal_chat_upload_checks_limit_before_storage(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from fastapi import HTTPException
    from avatar.files.conversation.attachments import ChatFiles
    from avatar.files.uploads import validation
    monkeypatch.setattr(validation, 'MAX_CHAT_UPLOAD', 32)
    files = ChatFiles.__new__(ChatFiles)
    files.attachments = SimpleNamespace(parsing=asyncio.Semaphore(1))
    files._store = Mock(return_value='stored')
    async def check():
        for name in ('sample.html', 'sample.txt'):
            with pytest.raises(HTTPException) as error:
                await files.upload({'id':'user'}, 'chat', name, b'x' * 33)
            assert error.value.status_code == 413
        files._store.assert_not_called()
        assert await files.upload({'id':'user'}, 'chat', 'sample.txt', b'x'*32) == 'stored'
        assert await files.upload({'id':'user'}, 'chat', 'saved.txt', b'x'*33, origin='reference') == 'stored'
    asyncio.run(check())
