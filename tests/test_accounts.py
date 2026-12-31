"""账户、审核、通知与分身生命周期。"""
import asyncio
import hashlib
import json
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from avatar.runtime.schema import install_schema
from avatar.accounts.auth import issue_session
from avatar.accounts.management import AccountManagement
from avatar.core.database_access import account_database_access
from avatar.core.db_session import PostgresSession
from avatar.conversation.message_repository import insert_message
from avatar.core.db import now
from avatar.accounts.schemas import Credentials
from avatar.conversation.identity_repository import ConversationIdentityRepository
from avatar.profiles.entity_lifecycle import EntityLifecycleService
from avatar.profiles.repository import ProfileRepository
from avatar.protocols.registration.lifecycle import RegistrationLifecycle
from avatar.protocols.registration.base import RegistrationPending
from avatar.protocols.registration.entity import entity_identity_paths
from avatar.runtime.worker import ProvisionWorker
from scripts.manage_accounts import create_admin
from tests.support import MODEL, PROFILE, approve, current_user_id, login, modified_at, submit


# 账户密码、联系方式、角色与管理权限

def register_auth_user(client, **values):
    return client.post('/api/auth/register', json={'username': 'newstudent', 'password': 'password123', 'student_id': '20269999', 'email': 'new@example.com', **values})


def assert_user_message_partition(db, user_id):
    rows = db.raw.execute("EXPLAIN (FORMAT JSON) SELECT id FROM chat_messages WHERE user_id=%s", (user_id,))
    plan = rows.fetchone()[0][0]['Plan']
    relation = plan['Relation Name']
    assert db.execute("""SELECT 1 FROM pg_inherits
        WHERE inhparent='chat_messages'::regclass AND inhrelid=to_regclass(?)""", (relation,)).fetchone()
    return relation


def test_registration_contacts_normalize_unique_and_optional_phone(context):
    app, user, admin = context
    new = TestClient(app)
    assert register_auth_user(new, email='invalid').status_code == 422
    assert register_auth_user(new, email='   ').status_code == 422
    assert register_auth_user(new, phone='invalid').status_code == 422
    assert register_auth_user(new, email='TESTER@example.com').status_code == 409
    assert register_auth_user(new, phone='+86 138-0000-0001').status_code == 409
    assert register_auth_user(new, email=' NEW@example.com ').status_code == 201
    login(new, 'new@example.com', 'password123')
    me = new.get('/api/auth/me').json()['user']
    assert me['email'] == 'new@example.com' and me['phone'] is None
    with app.state.database.connect() as db:
        assert db.execute(
            "SELECT count(*) FROM pg_inherits WHERE inhparent='chat_messages'::regclass"
        ).fetchone()[0] == 32
        assert not db.execute('SELECT 1 FROM chat_messages WHERE user_id=?', (me['id'],)).fetchone()

@pytest.mark.parametrize('identifier', ['tester', ' TESTER@EXAMPLE.COM ', '13800000001', '+86 138-0000-0001'])
def test_login_aliases_and_shared_throttle(context, identifier):
    app, user, admin = context
    client = TestClient(app)
    login(client, identifier, 'testpassword123')
    assert client.get('/api/auth/me').json()['user']['username'] == 'tester'
    for n in range(10):
        r = client.post('/api/auth/login', json={'username': 'tester' if n % 2 else 'tester@example.com', 'password': 'wrongpass'})
        assert r.status_code == 401
    assert client.post('/api/auth/login', json={'username': '13800000001', 'password': 'testpassword123'}).status_code == 429
    user_id = identity(user)['id']
    with app.state.database.connect() as db:
        assert [row[0] for row in db.execute("""SELECT attempts FROM account_auth_rate_limits
            WHERE user_id=? AND limit_kind='login_limits'""", (user_id,))] == [10]


def test_password_change_checks_current_csrf_invalidates_all_sessions(context):
    app, user, admin = context
    second = TestClient(app)
    login(second, 'tester', 'testpassword123')
    body = {'current_password': 'wrongpass', 'new_password': 'updated-pass-123'}
    assert user.post('/api/auth/change-password', json=body).status_code == 400
    assert second.get('/api/me').status_code == 200
    assert user.post('/api/auth/change-password', json={**body, 'current_password': 'testpassword123', 'new_password': 'testpassword123'}).status_code == 422
    token = user.headers.pop('X-CSRF-Token')
    assert user.post('/api/auth/change-password', json=body).status_code == 403
    user.headers['X-CSRF-Token'] = token
    assert user.post('/api/auth/change-password', json={**body, 'current_password': 'testpassword123'}).status_code == 200
    assert user.get('/api/me').status_code == 401
    assert second.get('/api/me').status_code == 401
    assert user.post('/api/auth/login', json={'username': 'tester', 'password': 'testpassword123'}).status_code == 401
    login(user, 'tester@example.com', 'updated-pass-123')

@pytest.mark.parametrize('oidc_enabled', [False, True])
def test_password_recovery_route_is_removed(context, oidc_enabled):
    from dataclasses import replace

    app, user, _ = context
    settings = app.state.settings
    try:
        app.state.settings = replace(settings, oidc_enabled=oidc_enabled)
        response = TestClient(app).post('/api/auth/recover-password', json={
            'contact': 'tester@example.com', 'new_password': 'unused-pass-123',
        })
    finally:
        app.state.settings = settings
    assert response.status_code in (404, 405)
    assert all(getattr(route, 'path', None) != '/api/auth/recover-password' for route in app.routes)
    assert user.get('/api/me').status_code == 200


def test_controlled_contacts_change_preserves_profile_and_legacy_admin(context):
    app, user, admin = context
    body = {'email': 'changed@example.com', 'phone': '13900000001', 'current_password': 'testpassword123'}
    assert user.put('/api/auth/contacts', json={**body, 'current_password': 'wrongpass'}).status_code == 400
    assert user.put('/api/auth/contacts', json=body).status_code == 200
    assert user.get('/api/me').json()['profile']['draft']['email'] == 'tester@example.com'
    login(TestClient(app), 'changed@example.com', 'testpassword123')
    login(TestClient(app), '13900000001', 'testpassword123')
    password = (app.state.settings.data_dir / 'initial-admin.txt').read_text().split('password: ')[1].strip()
    assert admin.put('/api/auth/contacts', json={**body, 'current_password': password}).status_code == 403
    assert admin.put('/api/auth/contacts', json={'email': 'admin@example.com', 'current_password': password}).status_code == 200
    login(TestClient(app), 'admin@example.com', password)

def test_numeric_username_contact_namespace_conflict(context):
    app, user, admin = context
    new = TestClient(app)
    assert register_auth_user(new, username='13800000001').status_code == 409
    assert register_auth_user(new, username='13900000002').status_code == 201
    assert register_auth_user(new, username='otherstudent', student_id='20260077', email='other77@example.com', phone='13900000002').status_code == 409

def identity(client):
    return client.get('/api/auth/me').json()['user']

def role(client, uid, value):
    return client.put('/api/admin/accounts/' + uid + '/role', json={'role': value})

def register(app, name, teacher=False):
    client = TestClient(app)
    data = {'username': name, 'password': 'testpassword123', 'email': name + '@example.com', 'person_type': 'teacher' if teacher else 'student', 'name': name}
    if not teacher:
        data['student_id'] = 'ROLE-' + name
    assert client.post('/api/auth/register', json=data).status_code == 201
    login(client, name, 'testpassword123')
    return client

def test_root_promotes_and_promoted_admin_delegates(context):
    app, user, root = context
    third = register(app, 'third')
    uid = identity(user)['id']
    tid = identity(third)['id']
    assert identity(root)['is_root'] == 1
    assert role(user, tid, 'admin').status_code == 403
    assert role(root, uid, 'admin').status_code == 200
    assert identity(user)['role'] == 'admin' and (not identity(user)['is_root'])
    assert user.get('/api/admin/overview').status_code == 200
    assert role(user, tid, 'admin').status_code == 200
    assert identity(third)['role'] == 'admin'
    accounts = root.get('/api/admin/accounts').json()['items']
    assert len(accounts) == 3 and sum((u['is_root'] for u in accounts)) == 1
    assert not any(('password' in u or 'model_config' in u for u in accounts))

def test_only_self_demotion_and_root_protection(context):
    app, user, root = context
    third = register(app, 'third')
    uid, rid, tid = (identity(user)['id'], identity(root)['id'], identity(third)['id'])
    assert role(root, uid, 'admin').status_code == 200
    assert role(user, tid, 'admin').status_code == 200
    assert role(root, uid, 'user').status_code == 403
    assert role(user, tid, 'user').status_code == 403
    assert role(user, rid, 'user').status_code == 403
    assert role(root, rid, 'user').status_code == 403
    assert role(user, uid, 'user').status_code == 200
    assert identity(user)['role'] == 'user'
    assert user.get('/api/admin/accounts').status_code == 403
    assert role(user, tid, 'admin').status_code == 403
    assert identity(third)['role'] == 'admin'

def test_demotion_immediate_for_all_sessions_preserves_avatar(context):
    app, user, root = context
    approve(root, submit(user))
    asyncio.run(app.state.worker.once())
    session = user.post('/api/conversations', json={'channel': 'avatar'}).json()
    body = {'channel': 'avatar', 'conversation_id': session['id'], 'request_id': 'before-demotion', 'message': '你好'}
    uid = identity(user)['id']
    with app.state.database.connect(write=True) as db:
        db.execute("DELETE FROM account_model_settings WHERE user_id=? AND kind='embedding'", (uid,))
    assert user.post('/api/chat/generations', json=body).status_code == 202

    async def answer():
        runner = app.state.generations
        jobs = await runner.claim(1)
        assert len(jobs) == 1
        await runner.run_claim(jobs[0])

    asyncio.run(answer())
    assert user.get('/api/chat/generations/before-demotion').json()['state'] == 'succeeded'
    before = user.get('/api/me').json()
    second = TestClient(app)
    login(second, 'tester', 'testpassword123')
    role(root, uid, 'admin')
    stale_actor = identity(second)
    assert role(user, uid, 'user').status_code == 200
    assert second.get('/api/admin/overview').status_code == 403
    assert identity(second)['role'] == 'user' and second.get('/api/me').status_code == 200
    after = user.get('/api/me').json()
    assert before['agent'] == after['agent'] and before['profile'] == after['profile']
    history = user.get('/api/chat', params={'channel':'avatar','conversation_id':session['id']})
    assert history.status_code == 200
    assert len(history.json()) == 2
    with pytest.raises(HTTPException) as exc:
        AccountManagement(app.state.database).set_role(stale_actor, identity(root)['id'], 'admin')
    assert exc.value.status_code == 403
    with app.state.database.connect() as db:
        actions = [r[0] for r in db.execute('SELECT action FROM audit_events WHERE user_id=?', (uid,))]
    assert '授予管理员权限' in actions and '管理员自主降级' in actions

def test_teacher_can_gain_admin_without_review(context):
    app, _, root = context
    teacher = register(app, 'teacher_role', teacher=True)
    uid = identity(teacher)['id']
    assert role(root, uid, 'admin').status_code == 200
    assert identity(teacher)['person_type'] == 'teacher'
    assert any((u['id'] == uid for u in root.get('/api/admin/accounts').json()['items']))

def test_role_changes_csrf_schema_and_account_search(context):
    _, user, root = context
    uid = identity(user)['id']
    csrf = root.headers.pop('X-CSRF-Token')
    assert role(root, uid, 'admin').status_code == 403
    root.headers['X-CSRF-Token'] = csrf
    assert role(root, uid, 'root').status_code == 422
    assert root.put('/api/admin/accounts/' + uid + '/role', json={'role': 'admin', 'is_root': True}).status_code == 422
    assert role(root, 'missing', 'admin').status_code == 404
    result = root.get('/api/admin/accounts', params={'search': 'tester@example.com', 'role': 'user'}).json()
    assert result['total'] == 1 and result['items'][0]['id'] == uid
    assert root.get('/api/admin/accounts', params={'search': '%'}).json()['total'] == 0
    assert root.get('/api/admin/accounts', params={'offset': -1}).status_code == 422

def test_root_and_cli_admin_can_manage_personal_profiles(context):
    app, _, root = context
    assert root.put('/api/me/model-settings', json={'model_config_input': MODEL}).status_code == 200
    body = {'profile': {**PROFILE, 'student_id': 'ROOT-PERSONAL'}, 'last_modified_at': modified_at(root)}
    assert root.put('/api/me/profile', json=body).status_code == 200
    with app.state.database.connect() as db:
        original_root = db.execute('SELECT id FROM users WHERE is_root').fetchone()[0]
        assert_user_message_partition(db, original_root)
    uid = create_admin(app.state.database, Credentials(username='local_admin', password='testpassword123'))
    with app.state.database.connect() as db:
        assert_user_message_partition(db, uid)
    local = TestClient(app)
    login(local, 'local_admin', 'testpassword123')
    body['profile']['student_id'] = 'CLI-PERSONAL'
    body['last_modified_at'] = modified_at(local)
    assert local.put('/api/me/profile', json=body).status_code == 200
    assert not identity(local)['is_root']
    assert role(local, uid, 'user').status_code == 200
    app.state.database.initialize()
    with app.state.database.connect() as db:
        assert db.execute('SELECT id FROM users WHERE is_root').fetchone()[0] == original_root

def test_public_registration_cannot_set_admin_or_root(context):
    app, _, root = context
    client = TestClient(app)
    data = {'username': 'attempt_role', 'password': 'testpassword123', 'email': 'attempt@example.com', 'student_id': 'ROLE-ATTEMPT', 'role': 'admin', 'is_root': True}
    assert client.post('/api/auth/register', json=data).status_code == 201
    login(client, 'attempt_role', 'testpassword123')
    assert identity(client)['role'] == 'user' and (not identity(client)['is_root'])

def test_admin_views_approved_profile_not_new_draft_or_model_credentials(context):
    app, user, root = context
    uid = identity(user)['id']
    path = '/api/admin/accounts/' + uid + '/profile'
    assert user.get(path).status_code == 403
    assert root.get('/api/admin/accounts/missing/profile').status_code == 404
    assert root.get(path).json()['profile'] == {}
    approve(root, submit(user))
    assert asyncio.run(app.state.worker.once())
    saved = user.put('/api/me/profile', json={'last_modified_at': modified_at(user), 'profile': {**PROFILE, 'bio': 'UNREVIEWED_DRAFT_ONLY'}})
    assert saved.status_code == 200, saved.text
    record = root.get(path)
    assert record.status_code == 200
    assert record.json()['profile']['bio'] == PROFILE['bio'] and record.json()['account']['id'] == uid
    assert 'UNREVIEWED_DRAFT_ONLY' not in record.text and MODEL['api_key'] not in record.text
    assert not any((name in record.json() for name in ('password', 'model_config', 'draft')))
    teacher = register(app, 'new_teacher', teacher=True)
    teacher_record = root.get('/api/admin/accounts/' + identity(teacher)['id'] + '/profile')
    assert teacher_record.status_code == 200
    assert teacher_record.json()['account']['person_type'] == 'teacher'
    assert teacher_record.json()['profile'] == {} and teacher_record.json()['approved_at'] is None
    role(root, uid, 'admin')
    stale = identity(user)
    assert role(user, uid, 'user').status_code == 200
    with pytest.raises(HTTPException) as error:
        AccountManagement(app.state.database).profile(stale, uid)
    assert error.value.status_code == 403


@pytest.mark.quick
def test_previously_installed_skills_are_read_only_and_hidden_from_chat(context, previously_installed_skill):
    import json
    from types import SimpleNamespace

    app, user, admin = context
    uid = identity(user)['id']
    skill = previously_installed_skill
    cid = user.post('/api/conversations', json={'channel': 'assistant'}).json()['id']
    with app.state.database.connect(write=True) as db:
        db.execute('INSERT INTO chat_session_skills(user_id,conversation_id,skill_id,authorized) VALUES(?,?,?,TRUE)', (uid, cid, skill))

    assert [row['id'] for row in user.get('/api/me/skills').json()] == [skill]
    import importlib.util
    assert importlib.util.find_spec('avatar.skills.packages') is None
    detail = user.get(f'/api/me/skills/{skill}').json()
    assert 'Old instructions.' in detail['instructions']
    assert b'Old instructions.' in user.get(f'/api/me/skills/{skill}/files/SKILL.md').content
    assert admin.get(f'/api/me/skills/{skill}/files/SKILL.md').status_code == 404
    assert user.delete(f'/api/me/skills/{skill}').status_code == 403
    assert user.post('/api/me/skills/batch', json={'ids': [skill], 'action': 'delete'}).status_code == 403
    assert user.post('/api/me/skills/source', json={'url': 'https://example.org/example'}).status_code == 403

    assert user.post('/api/me/skills', files={'file': ('SKILL.md', b'New skill')}).status_code == 403
    assert user.patch(f'/api/me/skills/{skill}', json={'enabled': False}).status_code == 403
    assert user.get(f'/api/conversations/{cid}/skills').json() == []
    assert user.patch(f'/api/conversations/{cid}/skills/{skill}', json={'enabled': True}).status_code == 403

    background = {'available_skills': [{'id': skill, 'name': 'archived-skill'}],
                  'installed_skills': [{'id': skill, 'instructions': 'Old instructions.'}],
                  '_session_skill_ids': [skill]}

    async def forbidden(*args, **kwargs):
        pytest.fail('Paused skills must not trigger a model request')

    skills = app.state.chat.skills
    result = asyncio.run(skills.load_context(
        uid, ({}, 'key', 'system\n' + json.dumps(background), []),
        '$archived-skill', SimpleNamespace(generate=forbidden), uid,
    ))
    assert result[0]['_used_skills'] == []
    assert not background.keys() & json.loads(result[2].split('\n', 1)[1]).keys()


def test_fixture_password_cache_keeps_real_hash_and_fresh_salts():
    import hashlib
    from avatar.accounts.auth import hash_password
    first,second=hash_password('test-only-password'),hash_password('test-only-password')
    assert first!=second
    salt,digest=first.split('$')
    assert digest==hashlib.pbkdf2_hmac('sha256',b'test-only-password',bytes.fromhex(salt),310000).hex()
    assert hash_password('test-only-password',salt)==first


def test_identity_record_batch_refuses_active_jobs_atomically(context):
    app, user, admin = context
    uid = identity(user)['id']
    with app.state.database.connect(write=True) as db:
        db.executemany(
            "INSERT INTO avatar_identity_jobs(id,user_id,actor,action,expected_aic,status,created_at,updated_at) VALUES(?,?,'admin','renew','aic',?,now(),now())",
            [(status, uid, status) for status in ('failed', 'waiting')],
        )
    endpoint = '/api/admin/records/identity_jobs/delete'
    assert admin.post(endpoint, json={'ids': ['failed', 'waiting']}).status_code == 404
    with app.state.database.connect() as db:
        assert not db.execute("SELECT 1 FROM record_dismissals WHERE collection='identity_jobs'").fetchone()
    assert admin.post(endpoint, json={'ids': ['failed']}).json() == {'deleted': 1}


def test_profile_scope_applies_to_every_overview_response(context):
    from avatar.accounts.auth import current_user
    app, applicant, admin = context
    submit(applicant)
    applicant_id = identity(applicant)['id']
    actor = identity(admin)
    assert any(e['user_id'] == applicant_id for e in admin.get('/api/me').json()['events'])

    async def scoped_profile_session():
        with account_database_access(actor['id']):
            yield {**actor, 'role': 'user', 'access_scope': 'profile'}

    app.dependency_overrides[current_user] = scoped_profile_session
    try:
        initial = admin.get('/api/me')
        saved = admin.put('/api/me/profile', json={
            'profile': {**PROFILE, 'student_id': 'ROOT-PERSONAL'},
            'last_modified_at': initial.json()['profile']['last_modified_at'],
        })
        assert saved.status_code == 200
        submitted = admin.post('/api/me/submit', json={'last_modified_at': saved.json()['profile']['last_modified_at']})
        for response in (initial, saved, submitted):
            assert response.status_code == 200
            assert all(event['user_id'] == actor['id'] for event in response.json()['events'])
    finally:
        del app.dependency_overrides[current_user]


def test_demo_overview_reuses_files_and_reads_without_write_lock(context, monkeypatch):
    from unittest.mock import Mock
    app, user, _ = context
    uid = identity(user)['id']
    service = app.state.service
    inventory = Mock(wraps=service.attachments.inventory)
    read = Mock(wraps=service.database.read)
    write = Mock(wraps=service.database.write)
    monkeypatch.setattr(service.attachments, 'inventory', inventory)
    monkeypatch.setattr(service.database, 'read', read)
    monkeypatch.setattr(service.database, 'write', write)
    response = user.get('/api/me')
    assert response.status_code == 200
    assert response.json()['files'] == response.json()['profile']['files']
    assert inventory.call_count == 1
    write.assert_not_called()
    read.reset_mock()
    with account_database_access(uid):
        service.overview(uid)
    assert read.call_count == 1
    write.assert_not_called()


def test_direct_reads_project_ports_and_only_save_reserves(context, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import Mock
    from avatar.protocols.registration.direct import direct_candidate
    app, user, _ = context
    service = app.state.service
    uid = identity(user)['id']
    profile = user.get('/api/me').json()['profile']
    settings = replace(app.state.settings, entity_aip_enabled=True, web_app_base_domain='avatars.example.test',
                       system_aip_public_url='https://127.0.0.1:10000/aip/rpc')
    monkeypatch.setattr(service, 'provider', SimpleNamespace(mode='acps-direct', runner=SimpleNamespace(settings=settings)))
    with service.database.connect(write=True) as db:
        db.execute('INSERT INTO account_oidc_identities(issuer,subject,username,user_id) VALUES(?,?,?,?)',
                   (settings.oidc_issuer, 'overview-test', 'tester', uid))
    connect = Mock(wraps=service.database.connect)
    monkeypatch.setattr(service.database, 'connect', connect)
    preview = user.post('/api/me/acs/preview', json={k:profile[k] for k in ('acs_input','last_modified_at')})
    assert preview.status_code == 200
    payload = {k: profile[k] for k in ('acs_input', 'last_modified_at')}
    generated = user.post('/api/me/acs/preview', json={**payload, 'profile_name': '刘畅'})
    assert generated.json()['document']['webAppUrl'] == 'lc.avatars.example.test'
    assert [ep['url'] for ep in generated.json()['document']['endPoints']] == [
        f'https://127.0.0.1:{settings.entity_aip_port}/aip/rpc',
    ]
    english = user.post('/api/me/acs/preview', json={**payload, 'profile_name': "Ada Lovelace"})
    assert english.json()['document']['webAppUrl'] == 'ada-lovelace.avatars.example.test'
    invalid = user.post('/api/me/acs/preview', json={**payload, 'acs_input': {
        **payload['acs_input'], 'web_app_url_prefix': 'nested.label',
    }})
    assert invalid.status_code == 200 and not invalid.json()['validation']['valid']
    assert 'webAppUrl' not in invalid.json()['document']
    other = TestClient(app)
    assert register_auth_user(other).status_code == 201
    login(other, 'newstudent', 'password123')
    with service.database.connect(write=True) as db:
        db.execute('UPDATE profiles SET acs_document=? WHERE user_id=?',
                   ('{"webAppUrl":"https://lc.avatars.example.test"}', identity(other)['id']))
    replacement = user.post('/api/me/acs/preview', json={**payload, 'profile_name': '刘畅'})
    assert replacement.json()['document']['webAppUrl'] == 'lc-2.avatars.example.test'
    duplicate_input = {**payload['acs_input'], 'web_app_url_prefix': 'LC'}
    duplicate = user.put('/api/me/profile', json={
        'profile': PROFILE, 'acs_input': duplicate_input, 'last_modified_at': profile['last_modified_at'],
    })
    assert duplicate.status_code == 422 and '已被占用' in duplicate.json()['detail']
    with service.database.connect(write=True) as db:
        db.execute('UPDATE profiles SET acs_document=? WHERE user_id=?',
                   ('{"webAppUrl":"https://lc.old.example.test"}', identity(other)['id']))
    with monkeypatch.context() as changed:
        changed.setattr(service.provider.runner, 'settings',
                        replace(settings, system_aip_public_url='https://rpc.example.test:10000/aip/rpc'))
        preview = user.post('/api/me/acs/preview', json={**payload, 'profile_name': '刘畅'}).json()['document']
        assert preview['webAppUrl'] == 'lc.avatars.example.test'
        assert [ep['url'] for ep in preview['endPoints']] == [f'https://rpc.example.test:{settings.entity_aip_port}/aip/rpc']
    connect.reset_mock()
    preview = user.post('/api/me/acs/preview', json=payload)
    candidate = preview.json()['document']['endPoints']
    with service.database.connect() as db:
        assert not db.execute('SELECT 1 FROM avatar_entity_ports WHERE user_id=?', (uid,)).fetchone()
    assert not any(call.kwargs.get('write') for call in connect.call_args_list)
    first = user.get('/api/me').json()['profile']['acs_document']['endPoints']
    assert len(first) == 1 and first == candidate
    assert first[0]['url'].endswith(f':{settings.entity_aip_port}/aip/rpc')
    assert user.get('/api/me/acs?source=draft').json()['document']['endPoints']==first
    with service.database.connect() as db:
        connect.reset_mock()
        assert service.overview(uid,db=db)['profile']['acs_document']['endPoints']==first
        assert service.saved_acs({'id':uid},'draft',db=db)['document']['endPoints']==first
        assert not connect.called
        assert not db.execute('SELECT 1 FROM avatar_entity_ports WHERE user_id=?',(uid,)).fetchone()
    response=user.put('/api/me/profile',json={'profile':PROFILE,'last_modified_at':profile['last_modified_at']})
    assert response.status_code==200,response.text
    with service.database.connect() as db:
        assert db.execute('SELECT port FROM avatar_entity_ports WHERE user_id=?',(uid,)).fetchone()[0]==settings.entity_aip_port
    draft = response.json()['profile']
    domain = draft['acs_document']['webAppUrl']
    formal = direct_candidate(settings, uid, {**PROFILE, 'organization': 'Example University'},
                              draft['acs_input'], database=service.database, web_app_url=domain)
    assert formal['webAppUrl'] == 'https://' + domain
    assert formal['endPoints'] == draft['acs_document']['endPoints']
    assert [ep['url'] for ep in formal['endPoints']] == [first[0]['url']]
    assert formal['certificate']['altNames'] == {'dns': [], 'ip': ['127.0.0.1']}
    alternate = direct_candidate(
        replace(settings, system_aip_public_url='https://rpc.example.test:10000/aip/rpc'),
        uid, {**PROFILE, 'organization': 'Example University'}, draft['acs_input'],
        database=service.database, web_app_url=domain,
    )
    assert alternate['webAppUrl'] == 'https://' + domain
    assert [ep['url'] for ep in alternate['endPoints']] == [f'https://rpc.example.test:{settings.entity_aip_port}/aip/rpc']
    assert alternate['certificate']['altNames'] == {'dns': ['rpc.example.test'], 'ip': []}
    from avatar.contracts.registration import RegistrationFailure
    for invalid_url in ('', 'https://lc.unrelated.example.test', 'a.b.avatars.example.test'):
        with pytest.raises(RegistrationFailure, match='根域名'):
            direct_candidate(settings, uid, {**PROFILE, 'organization': 'Example University'},
                             draft['acs_input'], database=service.database, web_app_url=invalid_url)
    read = Mock(wraps=service.database.read)
    write = Mock(wraps=service.database.write)
    monkeypatch.setattr(service.database, 'read', read)
    monkeypatch.setattr(service.database, 'write', write)
    with account_database_access(uid):
        assert service.saved_acs({'id':uid},'draft')['document']['endPoints'] == formal['endPoints']
    assert read.call_count == 1
    write.assert_not_called()



def test_onboarding_progress_belongs_to_account_and_only_moves_forward(context):
    app, user, admin = context
    def stage(client):
        return client.get('/api/auth/me').json()['user']['onboarding_stage']
    assert stage(admin) == 'done'
    assert stage(user) == 'welcome'
    second = TestClient(app)
    login(second, 'tester', 'testpassword123')
    assert user.post('/api/me/onboarding/tour').status_code == 200
    assert stage(second) == 'tour'
    assert second.post('/api/me/onboarding/done').status_code == 200
    assert user.post('/api/me/onboarding/tour').status_code == 200
    assert stage(user) == 'done'


def test_oidc_new_account_keeps_its_own_onboarding_progress(context, monkeypatch):
    import base64
    import time
    from contextlib import closing
    from dataclasses import replace
    from urllib.parse import parse_qs, urlsplit

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from avatar.accounts.oidc import OidcService

    app, existing, _ = context
    existing_account = identity(existing)
    assert existing_account['onboarding_stage'] == 'welcome'
    public_url = 'https://app.example.test'
    issuer = 'https://identity.example.test/realms/avatar'
    settings = replace(app.state.settings, oidc_enabled=True, secure_cookie=True,
                       oidc_issuer=issuer, oidc_public_url=public_url,
                       oidc_client_id='avatar-fixture', oidc_client_secret='test-only-client-credential')
    service = OidcService(app.state.database, settings, initialize_profile=ProfileRepository.initial_draft)
    callback_url = public_url + '/api/auth/oidc/callback'
    discovery_url = issuer + '/.well-known/openid-configuration'
    endpoints = {key: issuer + '/' + name for key, name in (
        ('authorization_endpoint', 'authorize'), ('token_endpoint', 'token'),
        ('jwks_uri', 'keys'), ('userinfo_endpoint', 'userinfo'),
    )}
    subject = 'oidc-http-fixture'
    code = 'fixture-code-1'
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    public_key['kid'] = 'oidc-fixture'
    requests = []

    def provider(request):
        url = str(request.url)
        requests.append((request.method, url))
        if url == discovery_url:
            return httpx.Response(200, json={
                'issuer': issuer, 'code_challenge_methods_supported': ['S256'], **endpoints,
            })
        if url == endpoints['token_endpoint']:
            form = parse_qs(request.content.decode())
            assert form['grant_type'] == ['authorization_code']
            assert form['code'] == [code]
            assert form['redirect_uri'] == [callback_url]
            assert form['client_id'] == [settings.oidc_client_id]
            assert form['client_secret'] == [settings.oidc_client_secret]
            verifier = form['code_verifier'][0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
            assert authorization['code_challenge'] == [challenge]
            issued = int(time.time())
            claims = {'iss': issuer, 'aud': settings.oidc_client_id, 'sub': subject,
                      'iat': issued, 'exp': issued + 300, 'nonce': authorization['nonce'][0],
                      'role': 'super_admin'}
            encoded = jwt.encode(claims, signing_key, algorithm='RS256', headers={'kid': public_key['kid']})
            return httpx.Response(200, json={'id_token': encoded, 'access_token': 'fixture-access-token'})
        if url == endpoints['jwks_uri']:
            return httpx.Response(200, json={'keys': [public_key]})
        assert url == endpoints['userinfo_endpoint']
        assert request.headers['Authorization'] == 'Bearer fixture-access-token'
        return httpx.Response(200, json={'sub': subject, 'preferred_username': 'admin',
                                         'name': 'OIDC 用户', 'role': 'super_admin'})

    service.transport = httpx.MockTransport(provider)
    with closing(TestClient(app, base_url=public_url, follow_redirects=False)) as browser, \
         closing(TestClient(app, base_url=public_url, follow_redirects=False)) as other:
        assert browser.get('/api/auth/config').json()['oidc_enabled'] is False
        assert browser.post('/api/auth/oidc/start', json={}).status_code == 409
        monkeypatch.setattr(app.state, 'settings', settings)
        monkeypatch.setattr(app.state, 'oidc', service)

        config = browser.get('/api/auth/config')
        assert config.status_code == 200
        assert config.json() == {'oidc_enabled': True, 'issuer': issuer, 'runtime_mode': settings.provider,
                                 'client_id': settings.oidc_client_id, 'account_url': issuer + '/account',
                                 'callback_url': callback_url, 'version': app.version}
        assert browser.post('/api/auth/oidc/start', json={'return_to': 'https://other.example.test'}).status_code == 422
        assert not requests

        start = browser.post('/api/auth/oidc/start', json={'return_to': '/admin'})
        assert start.status_code == 200
        authorization_url = start.json()['authorization_url']
        assert authorization_url.startswith(endpoints['authorization_endpoint'] + '?')
        authorization = parse_qs(urlsplit(authorization_url).query)
        assert authorization['response_type'] == ['code']
        assert authorization['redirect_uri'] == [callback_url]
        assert authorization['code_challenge_method'] == ['S256']
        binding = start.cookies['avatar_oidc_browser']
        cookie_attributes = set(start.headers['set-cookie'].lower().split('; '))
        assert {'httponly', 'secure', 'samesite=lax', 'path=/api/auth/oidc', 'max-age=300'} <= cookie_attributes

        callback = {'state': authorization['state'][0], 'code': code, 'iss': issuer}
        denied = other.get('/api/auth/oidc/callback', params=callback,
                           headers={'Cookie': 'avatar_oidc_browser=different-browser'})
        assert denied.status_code == 303 and denied.headers['location'].startswith('/?login_error=')
        assert not other.cookies.get('avatar_session')
        assert requests == [('GET', discovery_url)]

        complete = browser.get('/api/auth/oidc/callback', params=callback)
        assert complete.status_code == 303 and complete.headers['location'] == '/admin'
        assert complete.headers['cache-control'] == 'no-store'
        assert complete.headers['referrer-policy'] == 'no-referrer'
        assert browser.cookies.get('avatar_session') and not browser.cookies.get('avatar_oidc_browser')
        assert requests == [('GET', discovery_url), ('GET', discovery_url),
                            ('POST', endpoints['token_endpoint']), ('GET', endpoints['jwks_uri']),
                            ('GET', endpoints['userinfo_endpoint'])]
        me = browser.get('/api/auth/me')
        assert me.status_code == 200
        account = me.json()['user']
        assert account['oidc_subject'] == subject and account['identity_verified']
        assert account['auth_source'] == 'oidc' and account['profile_name'] == 'OIDC 用户'
        assert account['username'] != 'admin' and account['role'] == 'user' and not account['is_root']
        assert browser.get('/api/admin/overview').status_code == 403
        assert account['onboarding_stage'] == 'welcome'
        with app.state.database.connect() as db:
            assert_user_message_partition(db, account['id'])
        assert browser.post('/api/me/onboarding/done').status_code == 403
        assert browser.post('/api/me/onboarding/done', headers={'X-CSRF-Token': me.json()['csrf']}).status_code == 200

        replay = other.get('/api/auth/oidc/callback', params=callback,
                           headers={'Cookie': 'avatar_oidc_browser=' + binding})
        assert replay.status_code == 303 and replay.headers['location'].startswith('/?login_error=')
        assert not other.cookies.get('avatar_session')
        assert len(requests) == 5

        code = 'fixture-code-2'
        restart = browser.post('/api/auth/oidc/start', json={})
        assert restart.status_code == 200
        authorization = parse_qs(urlsplit(restart.json()['authorization_url']).query)
        resumed = browser.get('/api/auth/oidc/callback',
                              params={'state': authorization['state'][0], 'code': code, 'iss': issuer})
        assert resumed.status_code == 303 and resumed.headers['location'] == '/'
        resumed_account = identity(browser)
        assert resumed_account['id'] == account['id'] and resumed_account['onboarding_stage'] == 'done'
        with app.state.database.connect() as db:
            assert db.execute('SELECT onboarding_stage FROM users WHERE id=?',
                              (existing_account['id'],)).fetchone()[0] == 'welcome'


def test_verified_platform_entry_binds_only_its_account_and_logout_revokes_the_entry_session(context):
    from contextlib import closing
    from urllib.parse import parse_qs, urlsplit

    from avatar.accounts.platform_binding import PLATFORM, VerifiedPlatformIdentity

    app, user, root = context
    binding = app.state.runtime.services.binding
    account_id = 'platform-account-fixture'

    def issue_entry(account):
        link = binding.issue_entry_link(VerifiedPlatformIdentity(account), app.state.settings.oidc_public_url)
        return {'token': parse_qs(urlsplit(link).fragment)['token'][0]}

    with closing(TestClient(app)) as entry:
        assert entry.get('/api/platform/binding').status_code == 401
        unbound = issue_entry(account_id)
        preview = entry.post('/api/platform/entry/preview', json=unbound)
        assert preview.status_code == 200 and preview.json()['mode'] == 'register'
        assert preview.json()['account_id'] == account_id
        assert entry.post('/api/platform/entry/session', json=unbound).status_code == 409
        assert not entry.cookies.get('avatar_session')
        assert entry.post('/api/platform/bind', json=unbound).status_code == 401

        bound = root.post('/api/platform/bind', json=unbound)
        assert bound.status_code == 200 and bound.json()['message'] == '已绑定北邮小镇叮当平台账号'
        assert entry.post('/api/platform/entry/preview', json=unbound).status_code == 410
        bindings = root.get('/api/platform/binding')
        assert bindings.status_code == 200
        record, = bindings.json()
        assert (record['platform'], record['account_id']) == (PLATFORM, account_id)
        others = user.get('/api/platform/binding')
        assert others.status_code == 200 and others.json() == []

        linked = issue_entry(account_id)
        preview = entry.post('/api/platform/entry/preview', json=linked)
        assert preview.status_code == 200 and preview.json()['mode'] == 'profile'
        redeemed = entry.post('/api/platform/entry/session', json=linked)
        assert redeemed.status_code == 200
        profile = redeemed.json()
        account = profile['user']
        assert account['id'] == current_user_id(root)
        assert (account['role'], account['is_root'], account['access_scope']) == ('user', 0, 'profile')
        attributes = set(redeemed.headers['set-cookie'].lower().split('; '))
        assert {'httponly', 'samesite=strict', 'max-age=1800'} <= attributes
        assert entry.post('/api/platform/entry/session', json=linked).status_code == 410
        assert entry.get('/api/admin/overview').status_code == 403
        csrf = {'X-CSRF-Token': profile['csrf']}
        assert entry.post('/api/platform/bind', json=issue_entry('another-platform-account'),
                          headers=csrf).status_code == 403

        assert entry.post('/api/auth/logout').status_code == 403
        retired_session = entry.cookies['avatar_session']
        logged_out = entry.post('/api/auth/logout', headers=csrf)
        assert logged_out.status_code == 200 and logged_out.json() == {'message': '已退出'}
        assert not entry.cookies.get('avatar_session')
        assert entry.get('/api/auth/me', headers={'Cookie': 'avatar_session=' + retired_session}).status_code == 401
        assert identity(root)['is_root'] == 1


def test_profile_entry_can_finish_guide_and_open_only_the_user_manual(context):
    from avatar.accounts.auth import issue_session
    app, user, _ = context
    user_id = current_user_id(user)
    with app.state.database.connect(write=True) as db:
        token, csrf, _ = issue_session(PostgresSession(db.raw), user_id, access_scope='profile')
    entry = TestClient(app)
    try:
        entry.cookies.set('avatar_session', token)
        assert entry.get('/api/help/用户操作手册.md').status_code == 200
        assert entry.get('/api/help/知识库与soul.md').status_code == 403
        assert entry.post('/api/me/onboarding/done', headers={'X-CSRF-Token': csrf}).status_code == 200
        assert user.get('/api/auth/me').json()['user']['onboarding_stage'] == 'done'
    finally:
        entry.close()


# 合成账户上的管理员读投影、身份权限、分页和查询上限

def seed_agents(db):
    for i in range(12):
        owner = f'owner-{i:02}'
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,?,'user',now())",
                   (owner, owner, 'unused'))
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES(?,?,'{}',?,now(),now(),now())""",
                   (owner, 'DEMO-'+owner, json.dumps({'avatar_name': owner, 'bio': 'fixture-only-'+'x'*4096})))
    db.executemany("""INSERT INTO avatar_identity_jobs(id,user_id,actor,action,expected_aic,status,created_at,updated_at)
                      VALUES(?,?,'admin',?,?,'done',?,now())""",
                   [('relevant','owner-11','renew','DEMO-owner-11','2026-12-01Z'),
                    ('retired','owner-11','unregister','DEMO-owner-11','2026-12-03Z'),
                    ('replaced','owner-11','register','other-aic','2026-12-04Z'),
                    *[(f'noise-{i}','owner-00','register','','2026-12-02Z') for i in range(210)]])


def test_admin_reads_require_a_full_admin_session(context):
    app, user, admin = context
    paths = ['/api/admin/overview','/api/admin/settings','/api/admin/agents/operations','/api/admin/agents/missing/detail']
    anonymous = TestClient(app)
    for path in paths:
        assert anonymous.get(path).status_code == 401
        assert user.get(path).status_code == 403
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE users SET role='admin' WHERE username='tester'")
    assert [user.get(path).status_code for path in paths] == [200, 200, 200, 404]
    token = hashlib.sha256(admin.cookies['avatar_session'].encode()).hexdigest()
    with app.state.database.connect(write=True) as db:
        db.execute("UPDATE account_sessions SET access_scope='profile' WHERE token=?", (token,))
    assert all(admin.get(path).status_code == 403 for path in paths)


def test_admin_page_budgets_and_detail(context, monkeypatch):
    app, _, admin = context
    database = app.state.database
    with database.connect(write=True) as db:
        seed_agents(db)
        db.execute("INSERT INTO system_settings(key,value) VALUES('unrelated','123') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    sql = []
    connect = database.connect

    @contextmanager
    def trace(*args, **kwargs):
        with connect(*args, **kwargs) as db:
            execute = db.execute
            def counted(query, params=()):
                sql.append(query)
                return execute(query, params)
            db.execute = counted
            yield db

    monkeypatch.setattr(database, 'connect', trace)

    def trace_native(query):
        def counted(session, spec, params=()):
            sql.append(spec.sql)
            return query(session, spec, params)
        return counted

    for method in ('query_one', 'query_all'):
        monkeypatch.setattr(PostgresSession, method, trace_native(getattr(PostgresSession, method)))
    def read(path):
        sql.clear()
        response = admin.get('/api/admin/'+path)
        assert response.status_code == 200, response.text
        return response, [s for s in sql if s.lstrip().upper().startswith(('SELECT','WITH'))]

    assert admin.get('/api/admin/dashboard').status_code == 404
    overview, stats = read('overview')
    assert overview.json()['counts']['agents'] == 12
    settings, config = read('settings')
    assert set(settings.json()) == {
        'settings', 'environment', 'mode', 'web_app_base_domain',
    }
    assert 'unrelated' not in settings.json()['settings']
    assert len(config) <= 4 and all('avatars' not in s for s in config)
    first, queries = read('agents/operations')
    second, _ = read('agents/operations?offset=10')
    page = second.json()
    assert page['total'] == 12 and page['offset'] == 10 and page['limit'] == 10
    assert [item['user_id'] for item in first.json()['items']+page['items']] == [f'owner-{i:02}' for i in range(12)]
    item = page['items'][1]
    assert item['identity_job']['id'] == 'relevant'
    assert page['entity_port_pool'] == first.json()['entity_port_pool']
    assert 'fixture-only-' not in first.text and 'fixture-only-' not in second.text
    assert len(stats) <= 5 and len(queries) <= 9 and len(first.content) < 16000
    detail, _ = read('agents/owner-11/detail')
    assert detail.json()['user_id'] == item['user_id']
    assert {key:detail.json()['protocol'][key] for key in item['protocol']} == item['protocol']
    assert admin.get('/api/admin/agents/missing/detail').status_code == 404
    assert read('agents/operations?search=owner-11')[0].json()['total'] == 1
    print('fixture 12 agents/213 jobs: '
          f'overview {len(stats)} SQL/{len(overview.content)} B, settings {len(config)} SQL/{len(settings.content)} B, '
          f'operations page {len(queries)} SQL/{len(first.content)} B')
    from dataclasses import replace
    enabled = replace(app.state.settings,entity_aip_enabled=True)
    monkeypatch.setattr(app.state, 'settings', enabled)
    monkeypatch.setattr(app.state.personal_aip, 'settings', enabled)
    with connect(write=True) as db:
        db.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES('owner-00',?)", (enabled.entity_aip_port,))
        db.execute("INSERT INTO account_oidc_identities(issuer,subject,user_id,username) VALUES(?, 'bound','owner-01','bound')",
                   (enabled.oidc_issuer,))
    active, enabled_queries = read('agents/operations')
    for row in active.json()['items']:
        assert row['protocol']['endpoint'] == app.state.personal_aip.status(row['user_id'])['endpoint']
    assert len(enabled_queries) <= 10
    print(f'operations with entity AIP enabled: {len(enabled_queries)} SQL selects')

def test_postgres_admin_operations_preserve_pages(tmp_path, postgres_url):
    from types import SimpleNamespace
    from avatar.core.config import Settings
    from avatar.core.db import Database
    from avatar.profiles.admin_reads import operations

    database = Database(tmp_path, postgres_url, schema=install_schema)
    try:
        database.initialize()
        with database.connect(write=True) as db:
            seed_agents(db)
            db.execute("UPDATE avatars SET acs_document=?,acs_version='1.1.0',environment='production' WHERE user_id='owner-11'",
                       ('{"version":"1.1.0","entityMeta":{"environment":"production"}}',))
        settings = Settings(data_dir=tmp_path, entity_aip_enabled=True)
        registration = RegistrationLifecycle(database, settings=settings)
        state = SimpleNamespace(database=database, settings=settings,
                                service=SimpleNamespace(provider=object(), identity_registration=registration),
                                personal_aip=SimpleNamespace(online_count=lambda: 0,
                                    operation_protocol=lambda uid, endpoint: {'endpoint':endpoint}))
        first = operations(state,'',0)
        last = operations(state,'',700)
        assert first['total'] == last['total'] == 12
        assert last['offset'] == 10 and len({r['user_id'] for r in first['items']+last['items']}) == 12
        row = operations(state,'owner-11',0)['items'][0]
        assert row['identity_job']['id'] == 'relevant'
        assert row['acs_document'] == {'version':'1.1.0','entityMeta':{'environment':'production'}}
    finally:
        database.close()


# 管理员角标只查询汇总，写操作和缓存故障不得改变审核结果

def test_review_badge_tracks_transaction_and_session(context):
    app, user, admin = context
    path = '/api/admin/pending-count'
    assert user.get(path).status_code == 403
    assert admin.get(path).json() == {'pending': 0}
    item = submit(user)
    assert admin.get(path).json() == {'pending': 1}
    dismiss = '/api/admin/review-queue/delete'
    selection = {'items': [{'kind': 'profile', 'id': item}]}
    assert user.post(dismiss, json=selection).status_code == 403
    assert admin.post(dismiss, json=selection).status_code == 409
    approve(admin, item)
    assert admin.get(path).json() == {'pending': 0}
    assert user.get('/api/auth/me').json()['user']['profile_name'] == '测试用户'
    fields = user.get('/api/profile-fields')
    assert fields.status_code == 200 and fields.json()

    settings = {'public_url': 'https://avatar.example'}
    fields = {'web_app_url_template', 'web_app_base_domain', 'aip_mode'}
    for field in fields:
        assert admin.put('/api/admin/settings', json={**settings, field: 'example.test'}).status_code == 422
    assert user.put('/api/admin/settings', json=settings).status_code == 403
    assert admin.put('/api/admin/settings', json=settings).status_code == 200
    platform = admin.get('/api/admin/settings').json()
    assert platform['web_app_base_domain'] == app.state.settings.web_app_base_domain
    assert not fields & platform['settings'].keys()
    assert platform['settings']['public_url'] == settings['public_url']

    with app.state.database.connect(write=True) as db:
        job = db.execute("UPDATE account_provision_jobs SET status='failed' WHERE submission_id=? RETURNING id",
                         (item,)).fetchone()[0]
    retry = f'/api/admin/jobs/{job}/retry'
    assert user.post(retry).status_code == 403
    result = admin.post(retry)
    assert result.status_code == 200 and result.json() == {'status': 'queued'}
    assert admin.post(retry).status_code == 409
    assert asyncio.run(app.state.worker.once())

    renew = f'/api/admin/agents/{current_user_id(user)}/renew'
    assert user.post(renew).status_code == 403
    result = admin.post(renew)
    assert result.status_code == 200 and result.json()['generation'] > 1

    removed = admin.post(dismiss, json=selection)
    assert removed.status_code == 200 and removed.json() == {'deleted': 1}
    remaining = admin.get('/api/admin/review-queue?status=approved')
    assert remaining.status_code == 200
    assert item not in {row['id'] for row in remaining.json()['items']}
    dismiss_all = dismiss + '-all'
    assert user.post(dismiss_all).status_code == 403
    result = admin.post(dismiss_all)
    assert result.status_code == 200 and result.json() == {'deleted': 0}
    assert item in {row['id'] for row in user.get('/api/me').json()['history']}


def test_cache_outage_uses_database(context, tmp_path):
    from avatar.runtime.pending_reviews import PendingReviews
    app, user, admin = context
    with app.state.database.connect() as db:
        assert db.execute("""
            SELECT to_regprocedure('avatar_profile_account_state(text)') IS NULL
               AND to_regprocedure('avatar_pending_soul_count()') IS NULL
        """).fetchone()[0]
    cache = PendingReviews(app.state.database, str(tmp_path / "absent.sock"))
    try:
        cache.invalidate()
        assert cache.get() == 0
    finally:
        cache.close()


@pytest.fixture
def redis_socket():
    socket_path = os.getenv('TEST_AVATAR_REDIS_SOCKET')
    if not socket_path:
        pytest.skip('requires a dedicated Redis socket')
    return socket_path



def test_overview_push_uses_committed_owner_scope(pg_database, redis_socket):
    from avatar.core.dispatch import Changes
    from avatar.runtime.ops_repository import take_dispatch_batch

    def save_profile():
        with pg_database.connect(write=True, account_scope='overview-owner') as db:
            db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('overview-owner','overview-owner','hash','user',now())")
            db.execute("INSERT INTO profiles(user_id,draft,status,updated_at) VALUES('overview-owner','{}','draft',now())")
    async def check():
        changes = Changes(pg_database, redis_socket, '', lambda: None, take_batch=take_dispatch_batch)
        worker = asyncio.create_task(changes.run())
        try:
            async with asyncio.timeout(10):
                while not (changes.can_push and changes.health['redis']):
                    await asyncio.sleep(.05)
            with changes.watch(('overview','overview-owner')) as selected, changes.watch(('overview','unrelated')) as other:
                await asyncio.to_thread(save_profile)
                await asyncio.wait_for(selected.wait(), timeout=5)
                assert selected.take() == {'overview'}
                assert not other.is_set()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(check())

def test_redis_hit_and_concurrent_invalidation(context, monkeypatch, redis_socket):
    from avatar.runtime.pending_reviews import PendingReviews
    app, user, admin = context
    cache = PendingReviews(app.state.database, redis_socket)
    monkeypatch.setattr(app.state, 'pending_reviews', cache)
    url = '/api/admin/pending-count'
    try:
        assert cache.client.ping()
        assert admin.get(url).json() == {'pending': 0}
        with monkeypatch.context() as m:
            m.setattr(cache, '_read', lambda: pytest.fail('warm badge queried SQL'))
            assert admin.get(url).json() == {'pending': 0}
        item = submit(user)
        assert admin.get(url).json() == {'pending': 1}
        cache.invalidate()
        def review_during_fill():
            approve(admin, item)
            return 1
        with monkeypatch.context() as m:
            m.setattr(cache, '_read', review_during_fill)
            assert cache.get() == 1
        assert cache.get() == 0
        assert 0 < cache.client.pttl(cache.key) <= 1000 * cache.ttl
    finally:
        cache.client.delete(cache.key)
        cache.close()


def test_same_socket_isolates_different_schemas(context, postgres_schema, redis_socket):
    from contextlib import closing
    from avatar.core.db import Database
    from avatar.runtime.pending_reviews import PendingReviews
    app, user, _ = context
    database = app.state.database
    submit(user)
    with postgres_schema() as other_url, closing(Database(database.data_dir / 'other-schema', other_url, schema=install_schema)) as other_db:
        other_db.initialize()
        with closing(PendingReviews(database, redis_socket)) as first, closing(PendingReviews(other_db, redis_socket)) as second:
            try:
                assert first.get() == 1
                assert second.get() == 0
                second.invalidate()
                assert first.client.get(first.key) == b'1'
            finally:
                first.client.delete(first.key, second.key)


# notifications

def test_unread_count_projects_visible_events_and_follows_read_state(context):
    app, user, admin = context
    path = '/api/notifications/unread-count'

    def check(client):
        result = client.get(path)
        assert result.status_code == 200
        visible = client.get('/api/notifications?status=unread').json()
        assert result.json() == {'unread': visible['total']}
        return visible['items']

    account = current_user_id(user)
    with app.state.database.connect(write=True) as db:
        token, *_ = issue_session(PostgresSession(db.raw), account, access_scope='profile')
    assert user.get(path, headers={'cookie': 'avatar_session=' + token}).status_code == 403

    # Lower sequence IDs can commit after higher IDs in different transactions.
    with app.state.database.connect() as earlier:
        earlier.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES(?,'system','较早事件','',?)",
                        (account, now()))
        with app.state.database.connect() as later:
            later.execute("INSERT INTO audit_events(user_id,actor,action,detail,created_at) VALUES(?,'system','较晚事件','',?)",
                          (account, now()))
        assert '较晚事件' in {row['title'] for row in check(user)}
        assert '较早事件' not in {row['title'] for row in check(user)}
    early = next(row for row in check(user) if row['title']=='较早事件')
    assert user.post(f"/api/notifications/{early['id']}/read").status_code == 200
    with app.state.database.connect(write=True, account_scope=account) as db:
        db.execute('UPDATE agent_activity_cursors SET activity_snapshot=NULL WHERE user_id=?', (account,))
    assert '较早事件' not in {row['title'] for row in check(user)}
    replayed = [row for row in user.get('/api/notifications').json()['items'] if row['title']=='较早事件']
    assert len(replayed)==1 and replayed[0]['id']==early['id'] and replayed[0]['read_at']

    submission = submit(user)
    rows = check(admin)
    request_item = next(item for item in rows if item['category'] == 'request')
    assert all(item['id'] != request_item['id'] for item in check(user))
    batch = '/api/notifications/batch'
    change = {'ids': [early['id'], request_item['id']], 'action': 'unread'}
    assert user.post(batch, json=change).status_code == 404
    assert early['id'] not in {item['id'] for item in check(user)}
    change['ids'].pop()
    response = user.post(batch, json=change)
    assert response.status_code == 200 and response.json() == {'updated': 1}
    assert early['id'] in {item['id'] for item in check(user)}
    removed = user.post('/api/notifications/delete-all')
    assert removed.status_code == 200 and removed.json()['deleted'] >= 2
    assert check(user) == []
    assert request_item['id'] in {item['id'] for item in check(admin)}
    changed = admin.post(f"/api/notifications/{request_item['id']}/read")
    assert changed.status_code == 200
    assert request_item['id'] not in {item['id'] for item in check(admin)}
    assert admin.post(f"/api/notifications/{request_item['id']}/unread").status_code == 200
    approve(admin, submission)
    assert request_item['id'] not in {item['id'] for item in check(admin)}


# 直接实体注销及 ACS 替换在本地清理阶段的恢复契约

@pytest.fixture
def owner(tmp_path, pg_database):
    timestamp = now()
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','unused','user',?)", (timestamp,))
        db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES('owner','old-aic','{}','{}',?,?,?)""", (timestamp, timestamp, timestamp))
    identity = entity_identity_paths(tmp_path, 'owner').root
    identity.parent.mkdir(parents=True)
    settings = SimpleNamespace(provider='acps-direct', data_dir=tmp_path, system_atr_call_timeout=5, entity_aip_enabled=True)
    return pg_database, identity, settings


def test_registration_reads_files_outside_loop_and_releases_candidate_on_cancel(tmp_path, monkeypatch):
    import ssl
    import threading
    from avatar.core.execution import blocking_context
    from avatar.protocols.registration import maintenance, system
    from avatar.protocols.transport.registry import EntityRegistry

    # Stop at the first disk access, before any request can leave this process.
    class FileReached(Exception):
        pass

    def stop_at_file(*args, **kwargs):
        with pytest.raises(RuntimeError, match='no running event loop'):
            asyncio.get_running_loop()
        raise FileReached

    monkeypatch.setattr(ssl, 'create_default_context', stop_at_file)
    monkeypatch.setattr(maintenance, 'read_atr_config', stop_at_file)
    config = SimpleNamespace(endpoints=SimpleNamespace(
        ca_cert_path=tmp_path/'ca.pem', certificate_authority_url='https://ca.example.test'))
    settings = SimpleNamespace(data_dir=tmp_path, registry_username='test', registry_password='test')
    registry = EntityRegistry(config, delegate=object())
    for operation in (lambda: system.validate_ca_directory(config), registry.prepare,
                      lambda: maintenance.maintain_entity(settings, 'owner', 'aic', 'renew')):
        with pytest.raises(FileReached):
            asyncio.run(operation())

    entering, release, disposed = threading.Event(), threading.Event(), threading.Event()
    @contextmanager
    def candidate():
        entering.set()
        assert release.wait(5)
        try:
            yield
        finally:
            disposed.set()

    async def scenario():
        async def open_candidate():
            async with blocking_context(candidate()):
                pytest.fail('cancelled caller resumed inside the context')
        task = asyncio.create_task(open_candidate())
        try:
            assert await asyncio.to_thread(entering.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not disposed.is_set()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert disposed.is_set()
    asyncio.run(scenario())


def test_cancelled_certificate_read_closes_response_and_keeps_request_interval(tmp_path, monkeypatch):
    import time
    from pathlib import Path
    from avatar.protocols.transport.certificates import CertificateTransport

    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    async def check():
        entered = asyncio.Event()
        closed = asyncio.Event()

        class PendingBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                entered.set()
                await asyncio.Event().wait()
                yield b''

            async def aclose(self):
                closed.set()

        calls = []
        def send(request):
            calls.append(time.monotonic())
            return httpx.Response(200, stream=PendingBody()) if len(calls) == 1 else httpx.Response(200, content=b'ok')

        transport = CertificateTransport(None, httpx.MockTransport(send))
        async with httpx.AsyncClient(transport=transport) as client:
            first = asyncio.create_task(client.get('https://ca.example.test/first'))
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert closed.is_set()
            assert (await client.get('https://ca.example.test/next')).content == b'ok'
            assert calls[1] - calls[0] >= 0.49
    asyncio.run(check())


def test_identity_retries_startup_without_replaying_interrupted_renewal(owner, monkeypatch):
    from unittest.mock import Mock
    database, _, settings = owner
    maintainer = AsyncMock()
    service = EntityLifecycleService(
        database, settings, RegistrationLifecycle(database, settings=settings),
        ConversationIdentityRepository(), runner=object(), maintainer=maintainer,
    )
    job = service.enqueue({'id':'owner','username':'owner'}, 'owner', 'renew')
    with database.connect(write=True) as db:
        db.execute("UPDATE avatar_identity_jobs SET status='running' WHERE id=?", (job['id'],))
    recover = service._recover
    attempts = Mock(side_effect=[ConnectionError('database starting'), None])
    def flaky_recovery():
        attempts()
        recover()
    monkeypatch.setattr(service, '_recover', flaky_recovery)

    async def check():
        scanned = asyncio.Event()
        once = service.once
        async def poll():
            assert not await once()
            scanned.set()
            return False
        monkeypatch.setattr(service, 'once', poll)
        worker = asyncio.create_task(service.run())
        ready = asyncio.create_task(scanned.wait())
        try:
            await asyncio.wait((worker, ready), timeout=8, return_when=asyncio.FIRST_COMPLETED)
            assert not worker.done() and ready.done()
        finally:
            worker.cancel()
            ready.cancel()
            await asyncio.gather(worker, ready, return_exceptions=True)
    asyncio.run(check())
    assert attempts.call_count == 2
    with database.connect() as db:
        assert db.execute('SELECT status FROM avatar_identity_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'failed'
    maintainer.assert_not_awaited()


def test_unregister_waits_for_local_cleanup_and_resumes_without_remote_call(owner):
    database, identity, settings = owner
    other = settings.data_dir / 'unrelated'
    other.mkdir()
    (other / 'keep').write_text('original')
    identity.symlink_to(other, target_is_directory=True)
    maintainer = AsyncMock(return_value={})
    service = EntityLifecycleService(
        database, settings, RegistrationLifecycle(database, settings=settings),
        ConversationIdentityRepository(), runner=object(), maintainer=maintainer,
    )
    admin = {'id': 'owner', 'username': 'owner'}
    job = service.enqueue(admin, 'owner', 'unregister')
    assert asyncio.run(service.once())
    with database.connect() as db:
        assert db.execute('SELECT status FROM avatar_identity_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'waiting'
        assert db.execute('SELECT identity_status FROM avatars').fetchone()[0] == 'retired'
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE action='个人身份维护完成'").fetchone()[0] == 0
    assert (other / 'keep').read_text() == 'original'
    identity.unlink()
    resumed = EntityLifecycleService(
        database, settings, RegistrationLifecycle(database, settings=settings),
        ConversationIdentityRepository(), runner=object(), maintainer=maintainer,
    )
    resumed.refresh(admin, job['id'])
    assert asyncio.run(resumed.once())
    assert not asyncio.run(resumed.once())
    with database.connect() as db:
        assert db.execute('SELECT status FROM avatar_identity_jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'done'
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE action='个人身份维护完成'").fetchone()[0] == 1
    maintainer.assert_awaited_once()


def test_restarted_acs_replacement_cleans_only_old_candidate(owner):
    from avatar.conversation.identity_repository import ConversationIdentityRepository
    from avatar.profiles.provision_repository import ProfileProvisionLifecycle
    from avatar.protocols.registration.lifecycle import RegistrationLifecycle

    database, identity, settings = owner
    with database.connect(write=True) as db:
        timestamp = now()
        db.execute("UPDATE avatars SET identity_status='retired'")
        db.execute("""INSERT INTO profile_submissions(id,user_id,last_modified_at,snapshot,status,submitted_at)
                      VALUES('submission','owner',?,'{}','approved',?)""", (timestamp, timestamp))
        db.execute("""INSERT INTO account_provision_jobs(id,user_id,submission_id,status,registration_phase,updated_at)
                      VALUES('replacement','owner','submission','running','identity_cleanup',?)""", (timestamp,))
    identity.mkdir()
    old = identity / 'old'
    old.touch()
    candidate = identity / 'new'
    restored = []

    async def provision(*args, **kwargs):
        restored.append((old.exists(), candidate.exists()))
        identity.mkdir(exist_ok=True)
        candidate.touch()
        raise RegistrationPending('等待审核', phase='registry_review')

    provider = SimpleNamespace(mode='acps-direct', provision=provision)
    registration = RegistrationLifecycle(database, provider, settings)
    profiles = ProfileProvisionLifecycle(database, ConversationIdentityRepository())
    worker = ProvisionWorker(database, registration, profiles)
    worker.recover()
    assert asyncio.run(worker.once())
    with database.connect(write=True) as db:
        db.execute("UPDATE account_provision_jobs SET next_attempt_at=to_timestamp(0) WHERE user_id='owner' AND id='replacement'")
    assert asyncio.run(worker.once())
    assert restored == [(False, False), (False, True)]


def test_local_identity_loader_rejects_inactive_state_without_network(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from avatar.protocols.identity import document as module
    import httpx
    (tmp_path/'.atr.lock').write_bytes(b'')
    config=SimpleNamespace(paths=SimpleNamespace(state_dir=tmp_path,acs_path=tmp_path/'acs.json'))
    monkeypatch.setattr(module,'registration_candidate',lambda config:{})
    monkeypatch.setattr(module,'identity_json',lambda path:{'phase':'retired','aic':'AIC'})
    def forbidden(*args,**kwargs):raise AssertionError('runtime must not contact Registry or CA')
    monkeypatch.setattr(httpx,'AsyncClient',forbidden)
    with pytest.raises(ValueError,match='未激活'):module.LocalEntityDirectory.load(config,'AIC')


def test_failed_endpoint_activation_waits_for_manual_health(provisioned_context,monkeypatch):
    from dataclasses import replace
    app, user, admin = provisioned_context
    uid=current_user_id(user)
    with app.state.database.connect(write=True) as db:db.execute("UPDATE avatars SET aic='TEST-FORMAL',identity_status='active' WHERE user_id=?",(uid,))
    runtime=app.state.personal_aip
    runtime.settings=replace(runtime.settings,entity_aip_enabled=True)
    attempts=[]
    async def unavailable(row):attempts.append(row['user_id']);raise ValueError('CA unavailable')
    monkeypatch.setattr(runtime,'activate',unavailable)
    async def check():
        await runtime.sync();await runtime.sync()
        assert attempts==[uid]
        result=await runtime.health(uid)
        assert not result['ok'] and attempts==[uid,uid]
        await runtime.sync()
        assert attempts==[uid,uid]
    asyncio.run(check())


def test_tls_background_uses_local_snapshot_without_ca_polling(monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime,timezone,timedelta
    from avatar.protocols.transport.directory import CachedEntityDirectory,_tls_background
    calls=[];clock=[100.0];revision=[1]
    entity=SimpleNamespace(aic='AIC')
    class Source:
        async def select(self,aic):calls.append(aic);return entity
    config=SimpleNamespace(certificate_status=SimpleNamespace(max_age=60))
    directory=CachedEntityDirectory({'AIC':config},Source(),clock=lambda:clock[0])
    monkeypatch.setattr(directory,'revision',lambda config:revision[0])
    expires=datetime.now(timezone.utc)+timedelta(days=1)
    monkeypatch.setattr(directory,'expires_at',lambda entity:expires)
    directory.cached['AIC']=(entity,1,0,expires)
    async def check():
        token=_tls_background.set(True)
        try:
            assert await directory.select('AIC') is entity
            assert calls==[]
            revision[0]=2
            with pytest.raises(ValueError):await directory.select('AIC')
            assert calls==[]
        finally:_tls_background.reset(token)
        assert await directory.select('AIC') is entity
        assert calls==['AIC']
    asyncio.run(check())


def test_login_rechecks_password_after_hashing_without_a_transaction(context, monkeypatch):
    from avatar.accounts import auth
    app, user, _ = context
    database = app.state.database
    uid = identity(user)['id']
    active = 0
    connect = database.connect
    verify = auth.verify_password

    @contextmanager
    def tracked(*args, **kwargs):
        nonlocal active
        with connect(*args, **kwargs) as db:
            active += 1
            try:
                yield db
            finally:
                active -= 1

    def change_while_verifying(password, stored):
        assert active == 0
        verified = verify(password, stored)
        with connect(write=True, account_scope=uid) as db:
            db.execute('UPDATE users SET password=? WHERE id=?', ('new-credential', uid))
        return verified

    monkeypatch.setattr(database, 'connect', tracked)
    monkeypatch.setattr(auth, 'verify_password', change_while_verifying)
    with pytest.raises(HTTPException) as failure:
        auth.login(database, Credentials(username='tester', password='testpassword123'), 'test')
    assert failure.value.status_code == 401


def test_existing_conversation_scope_is_read_only(context, monkeypatch):
    from unittest.mock import Mock, call
    from avatar.contracts.db import AccountScope

    app, user, _ = context
    uid = identity(user)['id']
    memory = app.state.chat.memory
    with account_database_access(uid):
        session = memory.scope(uid, 'assistant', 'onboarding')
        read = Mock(wraps=memory.database.read)
        write = Mock(wraps=memory.database.write)
        monkeypatch.setattr(memory.database, 'read', read)
        monkeypatch.setattr(memory.database, 'write', write)
        assert memory.scope(uid, 'assistant', 'onboarding')['id'] == session['id']
        with pytest.raises(HTTPException) as failure:
            memory.scope(uid, 'assistant', 'other', session['id'])
    assert failure.value.status_code == 404
    assert read.call_args_list == [call(AccountScope(uid)), call(AccountScope(uid))]
    write.assert_not_called()


def test_placeholder_migration_rejects_user_owned_cascade_rows(context):
    import time
    from avatar.accounts.identity_migration import IdentityMigrationService
    from avatar.accounts.oidc import OidcService
    app, user, _ = context
    database = app.state.database
    migration = IdentityMigrationService(database, app.state.settings)
    oidc = OidcService(database, app.state.settings, initialize_profile=ProfileRepository.initial_draft)
    _, _, account, _ = oidc.identify({'sub': 'placeholder', 'exp': time.time() + 600}, {})
    owner = account['id']
    reviewed_user = identity(user)['id']
    with database.connect(write=True) as db:
        session = PostgresSession(db.raw)
        summary = migration.summary(session, owner)
        migration.require_empty(session, owner, summary)
        with db.raw.transaction(force_rollback=True):
            db.execute("""INSERT INTO account_reviews(user_id,reviewer,approved,reason,created_at)
                VALUES (?,?,TRUE,'another account decision','2026-12-07T00:00:00+00:00')""",
                (reviewed_user, owner))
            with pytest.raises(HTTPException) as cross_account:
                migration.require_empty(session, owner, summary)
            assert cross_account.value.status_code == 409
        db.execute('INSERT INTO town_access_limits(user_id,total_daily_limit) VALUES(?,?)', (owner, 3))
        with pytest.raises(HTTPException) as failure:
            migration.require_empty(session, owner, summary)
        assert failure.value.status_code == 409


def test_placeholder_migration_keeps_fixed_partitions_and_removes_only_its_records(context):
    import time
    from avatar.accounts.oidc import OidcService
    from avatar.contracts.db import ServiceScope, StatementSpec

    app, user, root = context
    database = app.state.database
    migration = app.state.identity_migration
    oidc = OidcService(database, app.state.settings, initialize_profile=ProfileRepository.initial_draft)
    target_id = identity(user)['id']
    subject = 'empty-message-table-placeholder'
    _, _, account, _ = oidc.identify({'sub': subject, 'exp': time.time() + 600}, {})
    source_id = account['id']
    with account_database_access(source_id):
        conversation = app.state.chat.memory.scope(source_id, 'assistant', 'unused')
    with database.connect() as db:
        source_partition = assert_user_message_partition(db, source_id)
    with database.read(ServiceScope('Inspect identity migration locks'), repeatable_read=True) as db:
        summary = migration.summary(db, source_id)
        assert summary['messages'] == 0
        migration.require_empty(db, source_id, summary)
        assert db.query_one(StatementSpec('test.identity_migration_partition_locks', '''
            SELECT 1 FROM pg_locks l
            JOIN pg_inherits i ON l.relation=i.inhrelid
            WHERE i.inhparent='chat_messages'::regclass AND l.pid=pg_backend_pid()
            AND l.relation<>to_regclass(%s)
        '''), (source_partition,)) is None
    assert user.get('/api/admin/identity-migration').status_code == 403
    inventory = root.get('/api/admin/identity-migration')
    assert inventory.status_code == 200
    accounts = {account['id']: account for account in inventory.json()['items']}
    assert accounts[target_id]['migration_status'] == 'unlinked'
    assert accounts[source_id]['migration_status'] == 'verified'
    assert accounts[source_id]['identity']['subject'] == subject

    preview = {'user_id': target_id, 'subject': subject, 'allow_empty_transfer': True}
    assert user.post('/api/admin/identity-migration/preview', json=preview).status_code == 403
    response = root.post('/api/admin/identity-migration/preview', json=preview)
    assert response.status_code == 200
    plan = response.json()
    assert plan['action'] == 'transfer_empty' and plan['empty_account']['account']['id'] == source_id
    with database.connect() as db:
        assert db.execute('SELECT user_id FROM account_oidc_identities WHERE issuer=? AND subject=?',
                          (migration.issuer, subject)).fetchone()[0] == source_id

    commit = {'preview_token': plan['preview_token'], 'identity_verified': True, 'reason': '回归测试'}
    assert user.post('/api/admin/identity-migration/commit', json=commit).status_code == 403
    result = root.post('/api/admin/identity-migration/commit', json=commit)
    assert result.status_code == 200
    assert (result.json()['action'], result.json()['user_id']) == ('transfer_empty', target_id)
    assert root.post('/api/admin/identity-migration/commit', json=commit).status_code == 410
    with database.connect() as db:
        assert db.execute('SELECT user_id FROM account_oidc_identities WHERE issuer=? AND subject=?',
                          (migration.issuer, subject)).fetchone()[0] == target_id
        assert not db.execute('SELECT 1 FROM users WHERE id=?', (source_id,)).fetchone()
        assert not db.execute('SELECT 1 FROM chat_conversations WHERE id=?', (conversation['id'],)).fetchone()
        assert not db.execute('SELECT 1 FROM chat_messages WHERE user_id=?', (source_id,)).fetchone()
        assert db.execute('SELECT to_regclass(?)', (source_partition,)).fetchone()[0] == source_partition
        assert_user_message_partition(db, target_id)


def test_identity_remap_updates_messages_owned_by_another_account(context):
    app, user, admin = context
    responder = identity(admin)['id']
    conversations = []
    for owner in (identity(user)['id'], responder):
        with account_database_access(owner):
            conversations.append(app.state.chat.memory.scope(owner, 'assistant', 'old-aic'))
    with app.state.database.connect(write=True) as db:
        native = PostgresSession(db.raw)
        messages = [
            (conversation['user_id'], insert_message(native, conversation['user_id'], channel='assistant',
                role='assistant', content='reply', created_at=now(), conversation_id=conversation['id'],
                responder_aic='old-aic'))
            for conversation in conversations
        ]
        ConversationIdentityRepository().remap_participant_aic(native, responder, 'old-aic', 'new-aic')
        for owner, message_id in messages:
            assert db.execute('SELECT responder_aic FROM chat_messages WHERE user_id=? AND id=?',
                              (owner, message_id)).fetchone()[0] == 'new-aic'


def test_chat_uses_one_reclaimable_lock_for_default_and_explicit_session(context):
    from avatar.conversation.schemas import ChatRequest
    app, user, _ = context
    chat = app.state.chat
    actor = identity(user)
    with account_database_access(actor['id']):
        parent = chat.session(actor['id'], 'assistant')
    request = ChatRequest(channel='assistant',message='消息')

    async def check():
        first = chat.stream(actor, request)
        second = chat.stream(actor, request.model_copy(update={'conversation_id':parent['id']}))
        try:
            assert (await anext(first))['stage'] == 'lookup'
            assert (await anext(first))['stage'] == 'intent_analysis'
            assert (await anext(second))['stage'] == 'lookup'
            assert await anext(second) == {'type':'error','code':409,'message':'上一条消息仍在生成，请等待完成后再发送'}
        finally:
            await second.aclose()
            await first.aclose()
        assert not chat.locks

    with account_database_access(actor['id']):
        asyncio.run(check())


def test_account_page_uses_one_snapshot_when_another_connection_registers(context, monkeypatch):
    from uuid import uuid4
    app, _, admin = context
    actor = identity(admin)
    database = app.state.database
    from avatar.contracts.db import ServiceScope, StatementSpec

    read = database.read
    username = 'concurrent-page-user'
    inserted = False

    @contextmanager
    def insert_after_count(*args, **kwargs):
        nonlocal inserted
        with read(*args, **kwargs) as db:
            query = db.query_one

            def observed(spec, params=()):
                nonlocal inserted
                result = query(spec, params)
                if not inserted and spec.name == 'account.admin.count_page':
                    with database.write(ServiceScope('Register concurrent snapshot fixture')) as writer:
                        writer.execute(StatementSpec('test.concurrent_account', """
                            INSERT INTO users(id,username,password,role,created_at) VALUES(%s,%s,%s,%s,%s)
                        """), (str(uuid4()), username, 'unused', 'user', now()))
                    inserted = True
                return result

            db.query_one = observed
            yield db

    monkeypatch.setattr(database, 'read', insert_after_count)
    page = AccountManagement(database).list(actor, search=username)
    assert inserted and page['total'] == 0 and page['items'] == []
    assert AccountManagement(database).list(actor, search=username)['total'] == 1


def test_platform_model_defaults_are_private_and_independent(context, monkeypatch):
    app, user, admin = context
    llm = '/api/admin/model-defaults/llm'
    embedding = '/api/admin/model-defaults/embedding'
    own_llm = '/api/me/model-settings'
    own_embedding = '/api/me/embedding-settings'
    gateway = 'https://gateway.example.test/v1'
    key = 'test-platform-secret'
    platform = {'provider': 'custom', 'base_url': gateway, 'model': 'shared-chat', 'api_key': key}
    payload = {'model_config_input': platform}
    assert user.put(llm, json=payload).status_code == 403
    csrf = admin.headers.pop('X-CSRF-Token')
    assert admin.put(llm, json=payload).status_code == 403
    admin.headers['X-CSRF-Token'] = csrf
    assert user.get(own_llm).json().get('source') == 'unconfigured'
    async def listing(client, config, credential):
        assert not config['model'] and credential == key
        return {'models': [{'id': 'shared-chat', 'category': 'text'}]}
    with monkeypatch.context() as patch:
        patch.setattr('avatar.api.platform_model_routes.discover', listing)
        options = admin.post(llm + '/options', json={**platform, 'model': ''})
        assert options.status_code == 200 and options.json()['models'][0]['id'] == 'shared-chat'
    assert not admin.get(llm).json()['updated_at']
    saved = admin.put(llm, json=payload)
    assert saved.status_code == 200, saved.text
    assert saved.json()['model_config']['base_url'] == gateway
    assert key not in saved.text and 'encrypted_key' not in saved.text
    assert admin.put(llm, json=payload).status_code == 409
    embedding_input = {'provider': 'custom', 'base_url': gateway,
                       'model': 'shared-embedding', 'dimensions': 64, 'use_chat_key': True}
    embedded = admin.put(embedding, json=embedding_input)
    assert embedded.status_code == 200, embedded.text
    new = TestClient(app)
    assert register_auth_user(new).status_code == 201
    login(new, 'newstudent', 'password123')
    for account, path, field, model in ((user, own_llm, 'model_config', 'shared-chat'),
                                       (new, own_embedding, 'config', 'shared-embedding')):
        view = account.get(path)
        assert view.json()['source'] == 'platform_default'
        assert view.json()[field]['model'] == model
        assert gateway not in view.text and key not in view.text and 'encrypted_key' not in view.text
    assert user.get(own_embedding).json()['source'] == 'custom'
    with app.state.database.connect(write=True) as db:
        for name in ('tester', 'newstudent'):
            uid = db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()[0]
            db.execute("INSERT INTO file_rag_documents(source,file_id,user_id,status) VALUES('profile',?,?,'indexed')",
                       (name, uid))
            if name == 'newstudent':
                stamp = now()
                db.execute("""INSERT INTO soul_builds(id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,
                    status,stage,created_at,updated_at) VALUES('approved-default-soul',?,'','[]','{}',?,'approved','',?,?)""",
                           (uid, stamp, stamp, stamp))
                db.execute("INSERT INTO active_souls VALUES(?,'approved-default-soul')", (uid,))
    hot_embedding = admin.put(embedding, json={**embedding_input, 'model': 'new-embedding',
                                              'updated_at': embedded.json()['updated_at']})
    assert hot_embedding.status_code == 200, hot_embedding.text
    with app.state.database.connect() as db:
        statuses = db.execute('SELECT file_id,status FROM file_rag_documents ORDER BY file_id').fetchall()
        assert [tuple(row) for row in statuses] == [('newstudent', 'queued'), ('tester', 'indexed')]
        assert db.execute("SELECT parent_build FROM soul_builds WHERE origin='model_refresh'").fetchone()[0] == 'approved-default-soul'
    own_stamp = user.get(own_embedding).json()['updated_at']
    restored_embedding = user.delete(own_embedding, params={'updated_at': own_stamp})
    assert restored_embedding.status_code == 200 and restored_embedding.json()['config']['model'] == 'new-embedding'
    with app.state.database.connect() as db:
        assert db.execute("SELECT status FROM file_rag_documents WHERE file_id='tester'").fetchone()[0] == 'queued'
    assert user.post('/api/me/model-options', json={**platform, 'api_key': None}).status_code == 422
    assert user.put(own_llm, json={'model_config_input': {**platform, 'api_key': None}}).status_code == 422
    assert new.put(own_embedding, json={'provider': 'custom', 'base_url': gateway,
        'model': 'test-embedding', 'dimensions': 64, 'use_chat_key': True}).status_code == 422
    custom = user.put(own_llm, json={'model_config_input': MODEL}).json()
    assert custom['source'] == 'custom'
    updated = admin.put(llm, json={'model_config_input': {**platform, 'model': 'updated-chat', 'api_key': None},
                                  'updated_at': saved.json()['updated_at']})
    assert updated.status_code == 200, updated.text
    assert user.get(own_llm).json()['model_config']['model'] == MODEL['model']
    assert user.delete(own_llm, params={'updated_at': '2000-01-01T00:00:00.000000+00:00'}).status_code == 409
    restored = user.delete(own_llm, params={'updated_at': custom['updated_at']}).json()
    assert restored['source'] == 'platform_default' and restored['model_config']['model'] == 'updated-chat'
    assert admin.delete(llm, params={'updated_at': updated.json()['updated_at']}).status_code == 200
    assert user.get(own_llm).json()['source'] == 'unconfigured'
    with app.state.database.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM account_model_settings WHERE kind='llm'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM account_model_settings WHERE kind='embedding'").fetchone()[0] == 0


def test_data_dictionaries_and_teacher_team_lifecycle(context, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from avatar.protocols.registration.direct import direct_candidate

    app, user, admin = context
    service = app.state.service
    base = '/api/admin/data-dictionaries'

    # Non-admin denied
    assert user.get(base).status_code == 403
    assert user.post(f'{base}/teacher_team/items', json={'value': '未授权团队'}).status_code == 403
    assert user.patch(f'{base}/teacher_team/items', json={'value': '未授权团队', 'enabled': False}).status_code == 403

    # Unknown dictionary and invalid inputs
    assert admin.post(f'{base}/unknown/items', json={'value': 'x'}).status_code == 404
    for bad in ('', '   ', '包含\n换行', 'x' * 61, '控制\x00字符'):
        assert admin.post(f'{base}/teacher_team/items', json={'value': bad}).status_code == 422

    initial = admin.get(base)
    assert initial.status_code == 200
    assert initial.json()['dictionaries'][0]['key'] == 'teacher_team'
    assert initial.json()['dictionaries'][0]['items'] == []
    assert initial.json()['dictionaries'][0]['max_items'] == 200
    assert initial.json()['dictionaries'][0]['max_length'] == 60

    # Add two teams and reject NFKC/whitespace duplicates
    assert admin.post(f'{base}/teacher_team/items', json={'value': '智能通信与网络团队'}).status_code == 200
    assert admin.post(f'{base}/teacher_team/items', json={'value': '人工智能与视觉团队'}).status_code == 200
    assert admin.post(f'{base}/teacher_team/items', json={'value': '  智能通信 与 网络团队  '}).status_code == 409
    assert admin.post(f'{base}/teacher_team/items', json={'value': 'ＡＩ 团队'}).status_code == 200
    assert admin.post(f'{base}/teacher_team/items', json={'value': 'ai团队'}).status_code == 409

    # /api/profile-fields exposes dynamic enabled options and confirmed defaults
    fields = {item['key']: item for item in user.get('/api/profile-fields').json()}
    assert fields['gender']['visibility'] == 'private'
    assert fields['teacher_team']['type'] == 'select'
    assert fields['teacher_team']['audience'] == 'teacher'
    assert fields['teacher_team']['visibility'] == 'public'
    assert fields['teacher_team']['options'] == ['智能通信与网络团队', '人工智能与视觉团队', 'AI 团队']

    def save(client, overrides):
        me = client.get('/api/me').json()['profile']
        draft = {**PROFILE, **overrides}
        return client.put('/api/me/profile', json={'profile': draft, 'last_modified_at': me['last_modified_at']})

    # Student cannot set teacher_team; invalid gender rejected
    assert save(user, {'person_type': 'student', 'teacher_team': '智能通信与网络团队'}).status_code == 422
    assert save(user, {'person_type': 'teacher', 'gender': '外星人'}).status_code == 422
    assert save(user, {'person_type': 'teacher', 'teacher_team': '不存在团队'}).status_code == 422

    # Teacher saves valid team and gets approved with public teacher_team & private gender
    saved = save(user, {'person_type': 'teacher', 'student_id': '', 'gender': '女', 'teacher_team': '智能通信与网络团队'})
    assert saved.status_code == 200, saved.text
    sub = user.post('/api/me/submit', json={'last_modified_at': saved.json()['profile']['last_modified_at']})
    assert sub.status_code == 200, sub.text
    sub_id = sub.json()['history'][0]['id']

    # Disable team while submission is pending; admin approval still succeeds
    toggled = admin.patch(f'{base}/teacher_team/items', json={'value': '智能通信与网络团队', 'enabled': False})
    assert toggled.status_code == 200
    assert admin.patch(f'{base}/teacher_team/items', json={'value': '不存在团队', 'enabled': False}).status_code == 404
    fields_after = {item['key']: item for item in user.get('/api/profile-fields').json()}
    assert '智能通信与网络团队' not in fields_after['teacher_team']['options']

    approve(admin, sub_id)
    assert asyncio.run(app.state.worker.once())

    uid = current_user_id(user)
    with app.state.database.connect() as db:
        raw_summary = db.execute('SELECT public_summary_json FROM avatars WHERE user_id=?', (uid,)).fetchone()[0]
    summary = raw_summary if isinstance(raw_summary, dict) else json.loads(raw_summary)
    assert summary['teacher_team'] == '智能通信与网络团队'
    assert 'gender' not in summary

    # Teacher keeping historical disabled team can save; switching to another invalid team fails 422
    keep = save(user, {'person_type': 'teacher', 'student_id': '', 'gender': '女', 'teacher_team': '智能通信与网络团队'})
    assert keep.status_code == 200, keep.text
    assert save(user, {'person_type': 'teacher', 'student_id': '', 'teacher_team': '不存在团队'}).status_code == 422

    # Online teacher updating teacher_team in acps-direct mode preserves reuse_signed_acs == 1
    settings = replace(app.state.settings, entity_aip_enabled=True, web_app_base_domain='avatars.example.test',
                       system_aip_public_url='https://127.0.0.1:10000/aip/rpc')
    monkeypatch.setattr(service, 'provider', SimpleNamespace(mode='acps-direct', runner=SimpleNamespace(settings=settings)))
    with app.state.database.connect(write=True) as db:
        db.execute('INSERT INTO account_oidc_identities(issuer,subject,username,user_id) VALUES(?,?,?,?) ON CONFLICT DO NOTHING',
                   (settings.oidc_issuer, 'team-teacher', 'tester', uid))
        db.execute("UPDATE profiles SET status='active', reuse_signed_acs=TRUE WHERE user_id=?", (uid,))
    changed = save(user, {'person_type': 'teacher', 'student_id': '', 'gender': '女', 'teacher_team': '人工智能与视觉团队'})
    assert changed.status_code == 200, changed.text
    assert changed.json()['profile']['reuse_signed_acs'] is True

    # Re-enable restores option in /api/profile-fields
    reenabled = admin.patch(f'{base}/teacher_team/items', json={'value': '智能通信与网络团队', 'enabled': True})
    assert reenabled.status_code == 200
    assert '智能通信与网络团队' in {item['key']: item for item in user.get('/api/profile-fields').json()}['teacher_team']['options']
