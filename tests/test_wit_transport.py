"""Network-level ACPs regression tests using a new, isolated CA in every test."""
import asyncio
import hashlib
import ipaddress
import json
import socket
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from acps_sdk.aic import AIC_PREFIX, calculate_aic_checksum
from acps_sdk.amp.verify import verify_log_integrity
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from wit.acps.aip import AipContext
from wit.acps.aip.direct import DIRECT_LEADER, DirectRemoteError, DirectRequest
from wit.acps.identity import use_local_entity

from avatar.core.config import Settings
from avatar.protocols.identity.ontology import build_avatar_ontology_acs
from avatar.protocols.identity.system import SYSTEM_ENTITY_ID, build_system_acs, system_aip_endpoint, system_identity_paths
from avatar.protocols.registration.entity import build_entity_candidate, entity_identity_paths
from avatar.protocols.transport.tls_listener import load_cert_chain
from avatar.runtime.personal_aip import PersonalAipRuntime
from avatar.runtime.system_aip import SystemAipRuntime


def new_aic(instance):
    prefix = f'{AIC_PREFIX}.1.TEST.TEST.1.{instance}'
    return prefix + '.' + calculate_aic_checksum(prefix)


def issue(name, *, ca=None, usage=None, lifetime=timedelta(days=1), dns=(), ip='127.0.0.1'):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer, issuer_key = (ca[0].subject, ca[1]) if ca else (subject, key)
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + lifetime)
            .add_extension(x509.BasicConstraints(ca=not ca, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, not ca, not ca, None, None), critical=True))
    if ca:
        cert = (cert.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
                .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier('acps://' + name),
                    x509.IPAddress(ipaddress.ip_address(ip)), *(x509.DNSName(host) for host in dns)]), critical=False))
    return cert.sign(issuer_key, hashes.SHA256()), key


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def key_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


class Identity:
    def __init__(self, paths, aic, ca, user_id, *, port=None, domain=None, domain_port=None, host='127.0.0.1', web_app_domain=None):
        self.paths, self.aic, self.ca = paths, aic, ca
        self.domain, self.host = domain, host
        if port is None:
            family = socket.AF_INET6 if ':' in host else socket.AF_INET
            with socket.socket(family) as sock:
                sock.bind((host, 0))
                port = sock.getsockname()[1]
        self.port = port
        authority = f'[{host}]' if ':' in host else host
        self.url = f'https://{authority}:{port}/aip/rpc'
        self.domain_url = f'https://{domain}:{domain_port}/aip/rpc' if domain else None
        if user_id == SYSTEM_ENTITY_ID:
            candidate = build_system_acs('https://127.0.0.1', self.url, self.domain_url) if domain else build_system_acs('https://127.0.0.1', self.url)
        else:
            ontology = dict(build_avatar_ontology_acs('https://example.test'), aic=new_aic(0), active=True)
            candidate = build_entity_candidate(ontology, user_id, {}, system_aip_endpoint(self.url),
                {'keycloakIssuer':'https://issuer.example.test', 'keycloakSubject':user_id})
            if domain:
                candidate['endPoints'].insert(0, system_aip_endpoint(self.domain_url))
                candidate['certificate']['altNames'] = {'dns': [domain], 'ip': [host]}
                candidate['webAppUrl'] = f'https://{web_app_domain or domain}'
                if web_app_domain:
                    candidate['endPoints'] = candidate['endPoints'][:1]
                    candidate['certificate']['altNames']['ip'] = []
        document = dict(candidate, aic=aic, active=True, lastModifiedTime=datetime.now(UTC).isoformat())
        paths.certificates.mkdir(mode=0o700, parents=True)
        (paths.certificates / '.atr.lock').touch(mode=0o600)
        paths.acs.write_text(json.dumps(document))
        paths.registration.write_text(json.dumps({'registry_url':'https://registry.example.test',
            'certificate_authority_url':'https://ca.example.test', 'acs_path':'acs.json', 'state_dir':'certificates'}))
        encoded = json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        self.state = dict(mode='integrated', phase='active', aic=aic, final_acs=document, candidate=candidate,
                          fingerprint=hashlib.sha256(encoded).hexdigest(), identity_generation=0)
        self.rotate()

    def rotate(self, lifetime=timedelta(days=1)):
        records = []
        for kind, usage in [('client', ExtendedKeyUsageOID.CLIENT_AUTH), ('server', ExtendedKeyUsageOID.SERVER_AUTH)]:
            cert, key = issue(self.aic, ca=self.ca, usage=usage, lifetime=lifetime,
                              dns=(self.domain,) if self.domain else (), ip=self.host)
            records.append(dict(usage=kind, status='issued', aic=self.aic, certificate=pem(cert),
                                fingerprint=cert.fingerprint(hashes.SHA256()).hex(), private_key=key_pem(key),
                                trust=pem(self.ca[0])))
        self.state.update(certificates=records, active={r['usage']: r['fingerprint'] for r in records},
                          identity_generation=self.state['identity_generation'] + 1)
        state = self.paths.certificates / 'atr-state.json'
        state.touch(mode=0o600)
        state.write_text(json.dumps(self.state))
        return self.leaf

    @property
    def leaf(self):
        return self.state['certificates'][0]['certificate']


def test_registered_acs_requires_san_for_every_endpoint(tmp_path):
    from avatar.protocols.identity.atr_config import read_atr_config
    from avatar.protocols.identity.document import LocalEntityDirectory
    from wit.acps.identity.certificates import CertificateValidationError

    identity = Identity(system_identity_paths(tmp_path), new_aic(1), issue('Test CA'), SYSTEM_ENTITY_ID)
    domain = 'https://aip.example.test/aip/rpc'
    candidate = build_system_acs('https://platform.example.test', identity.url, domain)
    assert [ep['url'] for ep in candidate['endPoints']] == [identity.url, domain]
    assert candidate['certificate']['altNames'] == {
        'dns': ['aip.example.test', 'platform.example.test'], 'ip': ['127.0.0.1'],
    }
    # Leave the working IP endpoint first to ensure a missing SAN on the second one is caught.
    candidate['endPoints'].reverse()
    state = identity.state
    document = dict(state['final_acs'], endPoints=candidate['endPoints'], certificate=candidate['certificate'])
    fingerprint = hashlib.sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    state.update(candidate=candidate, final_acs=document, fingerprint=fingerprint)
    identity.paths.acs.write_text(json.dumps(document))
    (identity.paths.certificates / 'atr-state.json').write_text(json.dumps(state))
    config = read_atr_config(identity.paths.registration)
    with pytest.raises(CertificateValidationError, match='server_public_endpoint_san_mismatch'):
        LocalEntityDirectory.load(config, identity.aic)


def command(source, target, task, operation, *, question=None):
    doc = dict(type='task-command', id=uuid4().hex, sentAt=datetime.now(UTC).isoformat(), senderRole='leader',
               senderId=source.aic, mentions=[target.aic], command=operation, taskId=task, sessionId='session')
    if question is not None:
        doc['dataItems'] = [{'type':'text','text':question}]
    return doc


async def rpc(source, target, doc, headers=None):
    ctx = ssl.create_default_context(cadata=pem(target.ca[0]))
    if source is not None:
        leaf = source.state['certificates'][0]
        load_cert_chain(ctx, leaf['certificate'], leaf['private_key'])
    request = DirectRequest(target.aic, target.url, 'rpc', {'command':doc})
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(verify=ctx), timeout=5) as client:
        response = await client.post(target.url, json=request.document(), headers=headers)
        response.raise_for_status()
        return response.json()


def records(identity, category, *private_values):
    path = identity.paths.root / 'amp-logs' / identity.aic / (category + '.log')
    lines = path.read_text()
    assert all(value not in lines for value in (*private_values, 'PRIVATE KEY'))
    documents = [json.loads(line) for line in lines.splitlines()]
    assert all(d['schemaVersion'] == '2.3.0' and UUID(d['logId']).version == 7 for d in documents)
    return documents


def inbound_requests(settings, receiver, local_aic):
    files = sorted((settings.data_dir / 'logs').glob('aip-inbound-*.jsonl'))
    result = [json.loads(line) for path in files for line in path.read_text().splitlines()]
    assert result
    assert all(row['receiver'] == receiver and row['local_aic'] == local_aic for row in result)
    return {json.loads(row['request_json'])['params']['command']['taskId']: row for row in result}


def signing_leaves(identity, audit):
    leaves = []
    for record in audit:
        assert set(record['integrity']) >= {'alg', 'x5t#S256', 'sig', 'x5c'}
        result = verify_log_integrity(record, trust_anchor_pems=[pem(identity.ca[0]).encode()],
                                      aic=identity.aic, now=datetime.now(UTC))
        assert result.ok, result.failure
        leaves.append(result.leaf_pem.decode())
    return leaves


@pytest.mark.parametrize('host', ['127.0.0.1', pytest.param(
    '::1', marks=pytest.mark.skipif(not socket.has_ipv6, reason='IPv6 unavailable'))])
def test_system_mtls_audits_rotation_and_shutdown(tmp_path, pg_database, monkeypatch, host):
    ca = issue('Ephemeral test CA')
    system = Identity(system_identity_paths(tmp_path), new_aic(1), ca, SYSTEM_ENTITY_ID, host=host)
    peer = Identity(entity_identity_paths(tmp_path, 'caller'), new_aic(2), ca, 'caller')
    settings = Settings(data_dir=tmp_path, system_aip_enabled=True, system_aip_aic=system.aic,
                        system_aip_bind_address=host, system_aip_port=system.port, system_aip_public_url=system.url)
    runtime = SystemAipRuntime(settings, pg_database)
    question, token = 'private-question-' + uuid4().hex, 'private-bearer-' + uuid4().hex
    started, finish = asyncio.Queue(), asyncio.Event()

    async def answer(*args, **kwargs):
        await started.put(None)
        await finish.wait()
        return {'text':'Test answer'}

    monkeypatch.setattr(runtime.management, 'model', lambda: {'model':'test'})
    monkeypatch.setattr(runtime.management, 'answer', answer)

    async def check():
        original = system.leaf
        await runtime.start()
        try:
            assert runtime.agent is not None, runtime.reason
            async with asyncio.timeout(3):
                while not runtime.status()['amp_heartbeat']['last_ok']:
                    await asyncio.sleep(.02)
            assert records(system, 'heartbeat')[0]['aic'] == system.aic
            from avatar.api.system_routes import system_aip_status
            state = SimpleNamespace(system_aip=runtime, system_registration=SimpleNamespace(
                status=lambda: dict(enabled=True, running=True, phase='ready', updated_at=None)))
            public = system_aip_status(SimpleNamespace(app=SimpleNamespace(state=state)))
            assert public['amp_heartbeat'] == {'enabled': True, 'active': True}
            assert runtime.heartbeat.summary()['system']['last_sent_at']
            unauthenticated = command(peer, system, 'no-client-cert', 'start', question=question)
            with pytest.raises((httpx.ReadError, httpx.RemoteProtocolError, httpx.WriteError)):
                await rpc(None, system, unauthenticated)
            for task in ('finishes', 'stops'):
                doc = command(peer, system, task, 'start', question=question)
                result = await rpc(peer, system, doc, {'Authorization':'Bearer ' + token})
                assert result['result']['status']['state'] == 'accepted', result.get('error')
                await asyncio.wait_for(started.get(), 3)
                if task == 'finishes':
                    second = system.rotate()
                    finish.set()
                    # The listener may still present the prior certificate until its next refresh.
                    async with asyncio.timeout(5):
                        while True:
                            with pg_database.connect() as db:
                                row = db.execute("""SELECT document FROM system_management_tasks
                                    WHERE local_aic=? AND peer_aic=? AND task_id=?""", (system.aic, peer.aic, task)).fetchone()
                            state = json.loads(row['document'])['status']['state']
                            if state == 'awaiting-completion':
                                break
                            assert state in ('accepted', 'working')
                            await asyncio.sleep(0.05)
                    finish.clear()
                    # Startup reloads the endpoint TLS context from the new committed generation.
                    await runtime.stop()
                    await runtime.start()
                    assert runtime.agent is not None
                    denied = command(peer, system, 'denied', 'start', question=question)
                    denied['commandParams'] = {'skillId':'undeclared-fixture-skill'}
                    error = await rpc(peer, system, denied, [
                        ('Authorization', 'Bearer ' + token),
                        ('X-Trace-Tag', 'first'), ('X-Trace-Tag', 'second'),
                    ])
                    assert error['error']['code'] == -32012
                else:
                    third = system.rotate()
        finally:
            await runtime.stop()

        requests = inbound_requests(settings, 'platform', system.aic)
        assert 'no-client-cert' not in requests
        assert question in requests['denied']['request_json']
        request = requests['denied']
        assert request['method'] == 'POST' and request['http_version'] == '1.1'
        assert ['authorization', 'Bearer ' + token] in request['headers']
        assert [value for name, value in request['headers'] if name == 'x-trace-tag'] == ['first', 'second']
        assert request['peer_aic'] == peer.aic
        audits = records(system, 'audit', question, token)
        assert all(r.get('correlationId') != 'no-client-cert' for r in audits)
        leaves = signing_leaves(system, audits)
        phases = {(r['body']['target']['id'], r['body']['phase'], r['body'].get('taskState')): leaf
                  for r, leaf in zip(audits, leaves) if 'phase' in r['body']}
        assert phases['finishes', 'intent', None] == original
        assert phases['finishes', 'outcome', 'awaiting-completion'] == second
        assert phases['denied', 'rejected', 'rejected'] == second
        assert phases['stops', 'intent', None] == second
        assert phases['stops', 'outcome', 'interrupted'] == third
        access = records(system, 'access', question, token)
        assert {r.get('correlationId') for r in access if r['body']['direction'] == 'inbound'} >= {'finishes', 'stops'}
        await runtime.start()
        try:
            with pg_database.connect() as db:
                rows = db.execute("""SELECT task_id,document FROM system_management_tasks
                                    WHERE local_aic=? AND peer_aic=?""", (system.aic, peer.aic)).fetchall()
                assert {r['task_id']:json.loads(r['document'])['status']['state'] for r in rows} == {
                    'finishes':'awaiting-completion', 'stops':'failed'}
                pending = db.execute("""SELECT COUNT(*) FROM system_management_receipts
                    WHERE local_aic=? AND pending_outcome IS NOT NULL""", (system.aic,)).fetchone()[0]
                assert pending == 0
            result = await rpc(peer, system, command(peer, system, 'stops', 'get'))
            assert result['result']['status']['state'] == 'failed'
        finally:
            await runtime.stop()

    asyncio.run(check())


def test_admin_identity_requests_advance_registration_and_renewal(context, monkeypatch):
    from dataclasses import replace

    from avatar.profiles.entity_lifecycle import EntityLifecycleService
    from avatar.conversation.identity_repository import ConversationIdentityRepository
    from avatar.protocols.registration.lifecycle import RegistrationLifecycle
    from avatar.protocols.errors import RegistrationPending
    from avatar.protocols.identity.atr_config import read_atr_config
    from avatar.protocols.identity.document import LocalEntityDirectory
    from avatar.protocols.registration.entity import certificate_projection
    from avatar.runtime.platform_certificate import PlatformCertificate
    from avatar.runtime.system_registration import SystemRegistrationRuntime
    from tests.support import current_user_id

    app, user, admin = context
    uid = current_user_id(user)
    db = app.state.database
    data = app.state.settings.data_dir
    ca = issue('Ephemeral renewal CA')
    system = Identity(system_identity_paths(data), new_aic(1), ca, SYSTEM_ENTITY_ID)
    ca_file = system.paths.root / 'ca.pem'
    ca_file.write_text(pem(ca[0]))
    config = json.loads(system.paths.registration.read_text())
    system.paths.registration.write_text(json.dumps({**config, 'ca_cert_path': ca_file.name}))
    personal = Identity(entity_identity_paths(data, uid), new_aic(2), ca, uid)
    settings = replace(app.state.settings, system_atr_enabled=True, system_aip_public_url=system.url,
                       system_aip_aic=system.aic, registry_username='fixture-registry',
                       registry_password='fixture-registry-password', entity_aip_enabled=True)
    registration = SystemRegistrationRuntime(settings, app.state.system_aip)
    platform = PlatformCertificate(db, settings)
    app.state.system_registration = registration
    app.state.platform_certificate = platform

    with db.connect(write=True, account_scope=uid) as conn:
        conn.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES(?,'DEMO-fixture','{}','{}',now(),now(),now())""", (uid,))

    async def renew(config, aic, action, *, expected_certificate):
        assert config.paths.acs_path == system.paths.acs
        assert (aic, action) == (system.aic, 'renew')
        job = platform.status()['renewal']
        assert job['state'] == 'running' and job['id'] == expected_certificate
        system.rotate(timedelta(days=2))

    registration_calls = []

    async def register(owner, profile):
        assert owner == uid and profile == {}
        registration_calls.append(owner)
        if len(registration_calls) == 1:
            raise RegistrationPending('等待测试 Registry 审核')
        identity = LocalEntityDirectory.load(read_atr_config(personal.paths.registration), personal.aic)
        return {
            'aic': personal.aic,
            'acs_document': json.loads(personal.paths.acs.read_text()),
            'certificate': certificate_projection(identity.material, identity.generation, new_aic(0)),
        }

    monkeypatch.setattr('avatar.runtime.platform_certificate.maintain_registered', renew)
    lifecycle = EntityLifecycleService(db, settings, RegistrationLifecycle(db, settings=settings),
                                       ConversationIdentityRepository(), runner=SimpleNamespace(advance=register))
    app.state.entity_lifecycle = lifecycle

    def job(identifier):
        with db.connect() as conn:
            return conn.execute('SELECT status,attempts FROM avatar_identity_jobs WHERE id=?', (identifier,)).fetchone()

    async def check():
        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url='http://testserver',
                              cookies=dict(user.cookies), headers=user.headers) as member,
            httpx.AsyncClient(transport=transport, base_url='http://testserver',
                              cookies=dict(admin.cookies), headers=admin.headers) as root,
        ):
            refresh = '/api/admin/system/registration/refresh'
            assert (await member.post(refresh)).status_code == 403
            assert registration.task is None
            try:
                assert (await root.post(refresh)).status_code == 202
                assert registration.task is not None
                await asyncio.wait_for(registration.task, 8)
                status = (await root.get('/api/admin/system/registration')).json()
                assert status['phase'] == 'active' and status['aic'] == system.aic, status['code']
                assert status['updated_at'] and not status['running']
            finally:
                await registration.stop()

            certificate_url = '/api/admin/system/certificate'
            old = (await root.get(certificate_url)).json()['certificate']
            renew_url = f"{certificate_url}/{old['id']}/renew"
            assert (await member.post(renew_url)).status_code == 403
            assert (await root.post(f'{certificate_url}/stale/renew')).status_code == 409
            assert platform.status()['renewal'] == {}
            response = await root.post(renew_url)
            assert response.status_code == 202 and response.json() == {'status': 'accepted'}
            assert platform.status()['renewal']['state'] == 'queued'
            await platform.check()
            current = (await root.get(certificate_url)).json()
            assert current['renewal']['state'] == 'done' and current['renewal']['id'] == old['id']
            assert current['certificate']['aic'] == old['aic']
            assert current['certificate']['id'] != old['id']
            assert current['certificate']['generation'] == old['generation'] + 1
            assert current['certificate']['expires_at'] > old['expires_at']
            assert (await root.post(renew_url)).status_code == 409

            identity_url = f'/api/admin/agents/{uid}/identity/register'
            assert (await member.post(identity_url)).status_code == 403
            queued = await root.post(identity_url)
            assert queued.status_code == 202 and queued.json()['status'] == 'queued'
            identifier = queued.json()['id']
            assert (await root.post(identity_url)).json()['id'] == identifier
            job_url = f'/api/admin/agents/identity-jobs/{identifier}/refresh'
            assert (await root.post(job_url)).status_code == 409
            assert await lifecycle.once()
            assert tuple(job(identifier)) == ('waiting', 1)
            assert (await member.post(job_url)).status_code == 403
            refreshed = await root.post(job_url)
            assert refreshed.status_code == 202 and refreshed.json() == {'status': 'queued'}
            assert await lifecycle.once()
            assert tuple(job(identifier)) == ('done', 2)
            assert len(registration_calls) == 2
            with db.connect() as conn:
                row = conn.execute('SELECT aic,certificate FROM avatars WHERE user_id=?', (uid,)).fetchone()
            assert row['aic'] == personal.aic
            assert json.loads(row['certificate'])['id'] == personal.state['active']['client']

    asyncio.run(check())


def add_personal_identity(db, identity, owner, *, reserve=True):
    db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES(?,?,'unused','user',now())", (owner, owner))
    db.execute("""INSERT INTO avatars(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                  VALUES(?,?,'{}','{}',now(),now(),now())""", (owner, identity.aic))
    db.execute("""INSERT INTO account_oidc_identities(issuer,subject,user_id,username)
                  VALUES('https://issuer.example.test',?,?,?)""", (owner, owner, owner))
    if reserve:
        db.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES(?,?)", (owner, identity.port))


def test_domain_runtime_rejects_legacy_personal_identity(tmp_path):
    from avatar.protocols.errors import RegistrationFailure

    identity = Identity(entity_identity_paths(tmp_path, 'owner'), new_aic(9), issue('Fixture CA'), 'owner')
    settings = Settings(data_dir=tmp_path, entity_aip_enabled=True, entity_aip_port=identity.port,
                        entity_aip_port_end=identity.port, aip_port_reuse_enabled=True,
                        aip_endpoint_base_domain='aip.example.test')
    runtime = PersonalAipRuntime.__new__(PersonalAipRuntime)
    runtime.settings = settings
    runtime.endpoint_repository = SimpleNamespace(reserved_identity=lambda *_: (identity.port, True))

    with pytest.raises(RegistrationFailure, match='Web App URL 前缀'):
        runtime._materials({'user_id': 'owner', 'aic': identity.aic})


def test_personal_mtls_access_health_and_identity_reload(tmp_path, pg_database, monkeypatch, caplog):
    ca = issue('Ephemeral test CA')
    identity = Identity(entity_identity_paths(tmp_path, 'owner'), new_aic(3), ca, 'owner')
    settings = Settings(data_dir=tmp_path, entity_aip_enabled=True, entity_aip_port=identity.port,
                        entity_aip_port_end=identity.port, system_aip_bind_address='127.0.0.1',
                        system_aip_public_url='https://127.0.0.1:10000/aip/rpc', public_visitor_enabled=True)
    chat = SimpleNamespace(service=SimpleNamespace(database=pg_database, attachments=SimpleNamespace(directory=tmp_path)))
    from avatar.conversation.loop.transport import TurnExecution
    runtime = PersonalAipRuntime(settings, chat, turn_execution=TurnExecution())
    with pg_database.connect(write=True) as db:
        add_personal_identity(db, identity, 'owner')

    async def answer(*args, commit, **kwargs):
        from avatar.contracts.db import AccountScope
        with pg_database.write(AccountScope('owner')) as db:
            commit(db, 'Synthetic response')

    monkeypatch.setattr(runtime.tasks, 'answer', answer)
    question, token = 'private-question-' + uuid4().hex, uuid4().hex
    visitor = {'x-avatar-access':'public'}
    async def check():
        try:
            await runtime.sync()
            assert 'owner' in runtime.instances, runtime.failures
            async with asyncio.timeout(3):
                while not runtime.status('owner')['heartbeat']['last_ok']:
                    await asyncio.sleep(.02)
            assert records(identity, 'heartbeat')[0]['aic'] == identity.aic
            agent = runtime.instances['owner'][1]
            context = AipContext(identity.aic, identity.aic)
            health = command(identity, identity, 'health-' + uuid4().hex, 'get')
            with use_local_entity(await runtime.directories['owner'].select(identity.aic)):
                with pytest.raises(DirectRemoteError) as error:
                    await agent.context.get(DIRECT_LEADER).get_task(health, context=context, endpoint=identity.url)
            assert error.value.error['code'] == -32001
            path = identity.paths.root / 'amp-logs' / identity.aic / 'audit.log'
            assert not path.exists() or health['taskId'] not in path.read_text()

            from fastapi import FastAPI
            from avatar.accounts.auth import current_user
            from avatar.api.admin_routes import router
            api = FastAPI()
            api.include_router(router, prefix='/api')
            api.state.personal_aip = runtime
            api.dependency_overrides[current_user] = lambda: {'role': 'user'}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url='http://test') as client:
                endpoint = '/api/admin/agents/owner/health'
                assert (await client.post(endpoint)).status_code == 403
                api.dependency_overrides[current_user] = lambda: {'role': 'admin'}
                response = await client.post(endpoint)
                assert response.status_code == 200 and response.json()['ok'] is True

            start = command(identity, identity, 'personal-task', 'start', question=question)
            with use_local_entity(await runtime.directories['owner'].select(identity.aic)):
                result = await agent.context.get(DIRECT_LEADER).start_task(start, context=context, endpoint=identity.url)
            assert result['status']['state'] == 'accepted'
            query = command(identity, identity, 'personal-task', 'get')
            async with asyncio.timeout(5):
                while True:
                    result = await rpc(identity, identity, query, visitor)
                    state = result['result']['status']['state']
                    if state == 'awaiting-completion':
                        break
                    assert state in ('accepted', 'working')
                    await asyncio.sleep(0.05)
            assert result['result']['products'][0]['dataItems'][0]['text'] == 'Synthetic response'
            with pg_database.connect(write=True) as db:
                row = db.execute("""SELECT direct_peer,document FROM avatar_aip_tasks
                    WHERE local_aic=? AND task_id='personal-task'""", (identity.aic,)).fetchone()
                assert row['direct_peer'] == identity.aic
                assert json.loads(row['document'])['status']['state'] == 'awaiting-completion'
                db.execute("UPDATE account_oidc_identities SET username='renamed' WHERE user_id='owner'")
            await runtime.sync()
            assert runtime.instances['owner'][1] is not agent
            assert runtime.instances['owner'][2].serving
            result = await rpc(identity, identity, query, visitor)
            assert result['result']['status']['state'] == 'awaiting-completion'
            stranger = {**visitor, 'x-avatar-visitor-session':token}
            for operation in ('get', 'cancel'):
                denied = await rpc(identity, identity, command(identity, identity, 'personal-task', operation), stranger)
                assert denied['error']['code'] == -32009
            complete = command(identity, identity, 'personal-task', 'complete')
            result = await rpc(identity, identity, complete, visitor)
            assert result['result']['status']['state'] == 'completed'
            assert (await rpc(identity, identity, complete, visitor))['result'] == result['result']
            invalid = command(identity, identity, 'personal-task', 'cancel')
            invalid['commandParams'] = {'keycloakUserId': 'original-user', 'keycloakSubject': 'original-subject'}
            rejected = await rpc(identity, identity, invalid, visitor)
            assert rejected['error']['code'] == -32004
            refusals = [record.getMessage() for record in caplog.records if 'Personal AIP rejected' in record.getMessage()]
            assert any('code=-32004' in line and 'personal-task' in line and 'cancel' in line for line in refusals)
            assert all(question not in line and token not in line for line in refusals)
        finally:
            await runtime.stop()
        requests = inbound_requests(settings, 'avatar', identity.aic)
        assert json.loads(requests['personal-task']['request_json'])['params']['command'] == invalid
        assert ['x-avatar-access', 'public'] in requests['personal-task']['headers']
        assert token not in json.dumps(requests)
        audits = records(identity, 'audit', question, token)
        assert set(signing_leaves(identity, audits)) == {identity.leaf}
        assert [r['body']['phase'] for r in audits if r['body'].get('commandId') == invalid['id']] == ['rejected']
        assert any(r['body'].get('taskState') == 'awaiting-completion' for r in audits)
        access = records(identity, 'access', question, token)
        starts = [r['body'] for r in access if r.get('correlationId') == 'personal-task'
                  and r['body']['request']['method'] == 'start']
        assert sorted((b['direction'], b['outcome']) for b in starts) == [('inbound','success'), ('outbound','success')]
        directions = [r['body']['direction'] for r in access if r.get('correlationId') == health['taskId']]
        assert sorted(directions) == ['inbound', 'outbound']

    asyncio.run(check())


@pytest.mark.parametrize(('reuse', 'system_shared'), ((False, False), (True, True), (True, False)))
def test_single_endpoint_personal_tls_topology(tmp_path, pg_database, monkeypatch, reuse, system_shared):
    from contextlib import ExitStack
    from avatar.protocols.transport.tls_listener import SharedMtlsIngress

    from avatar.protocols.transport.access import LoggedDirectPartnerComponent

    delivered = []
    deliver_asgi = LoggedDirectPartnerComponent.deliver_asgi

    async def observe_delivery(self, scope, *args, entity, **kwargs):
        delivered.append(entity.aic)
        return await deliver_asgi(self, scope, *args, entity=entity, **kwargs)

    monkeypatch.setattr(LoggedDirectPartnerComponent, 'deliver_asgi', observe_delivery)

    with ExitStack() as sockets:
        ports = []
        for _ in range(4):
            reservation = sockets.enter_context(socket.socket())
            reservation.bind(('127.0.0.1', 0))
            ports.append(reservation.getsockname()[1])
        shared, first, second, independent = sorted(ports)
    system_port = shared if system_shared else independent
    ca = issue('AIP domain topology CA')
    system, owner, other = [
        Identity(paths, new_aic(number), ca, user_id, port=port,
                 domain=f'{label}.aip.example.test', domain_port=shared if reuse and label != 'system' else port,
                 web_app_domain=f'{label}.identity.example.test' if label != 'system' else None)
        for paths, number, user_id, port, label in (
            (system_identity_paths(tmp_path), 40, SYSTEM_ENTITY_ID, system_port, 'system'),
            (entity_identity_paths(tmp_path, 'owner'), 41, 'owner', first, 'owner'),
            (entity_identity_paths(tmp_path, 'other'), 42, 'other', second, 'other'),
        )
    ]
    lookup = socket.getaddrinfo
    domains = {identity.domain for identity in (system, owner, other)}

    def local_lookup(host, *args, **kwargs):
        name = host.decode('ascii') if isinstance(host, bytes) else host
        return lookup('127.0.0.1' if name in domains else host, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', local_lookup)
    settings = Settings(data_dir=tmp_path, aip_port_reuse_enabled=reuse, aip_domain_bind_port=shared,
                        aip_endpoint_base_domain='aip.example.test', web_app_base_domain='identity.example.test',
                        aip_domain_public_port=shared, entity_aip_enabled=True,
                        entity_aip_port=first, entity_aip_port_end=second,
                        system_aip_enabled=True, system_aip_aic=system.aic, system_aip_bind_address='127.0.0.1',
                        system_aip_port=system_port, system_aip_public_url=system.url, system_aip_domain_url=system.domain_url)
    chat = SimpleNamespace(service=SimpleNamespace(database=pg_database, attachments=SimpleNamespace(directory=tmp_path)))
    ingress = SharedMtlsIngress(bind_address='127.0.0.1', bind_port=shared) if reuse else None
    personal = PersonalAipRuntime(settings, chat, ingress=ingress)
    platform = SystemAipRuntime(settings, pg_database, ingress=ingress)
    with pg_database.connect(write=True) as db:
        add_personal_identity(db, owner, 'owner', reserve=not reuse)
        add_personal_identity(db, other, 'other', reserve=not reuse)

    async def check():
        if ingress is not None:
            await ingress.start()
        try:
            await platform.start()
            await personal.sync()
            assert set(personal.instances) == {'owner', 'other'}, personal.failure_reasons
            assert set(platform.status()['endpoints']) == ({'domain'} if reuse else {'ip_port'})
            personal_channel = 'shared' if reuse else 'fixed'
            for identity, label in ((owner, 'owner'), (other, 'other')):
                result = await personal.health(label)
                assert result['ok'] and set(result['endpoints']) == {personal_channel}, result
                assert personal.status(label)['endpoint'] == identity.domain_url
            for url in platform.status()['endpoints'].values():
                target = SimpleNamespace(aic=system.aic, ca=ca, url=url)
                result = await rpc(system, target, command(system, system, 'unknown-' + uuid4().hex, 'get'))
                assert result['error']['code'] == -32001, result

            assert delivered == [owner.aic, other.aic, system.aic]

            owner.state['certificates'][1]['status'] = 'revoked'
            (owner.paths.certificates / 'atr-state.json').write_text(json.dumps(owner.state))
            async with asyncio.timeout(5):
                while personal.status('owner')['serving']:
                    await asyncio.sleep(.05)
            assert (await personal.health('other'))['ok']
            assert platform.status()['serving']
        finally:
            await personal.stop()
            await platform.stop()
            if ingress is not None:
                await ingress.stop()

    asyncio.run(check())


def test_revoked_certificate_preserves_peer_audit_and_other_endpoints(tmp_path, pg_database, monkeypatch):
    from avatar.protocols.tasks.dialogues import PeerDialogueTasks
    from avatar.runtime import personal_aip

    ca = issue('Ephemeral topology CA')
    first = Identity(entity_identity_paths(tmp_path, 'first'), new_aic(4), ca, 'first')
    second = Identity(entity_identity_paths(tmp_path, 'second'), new_aic(5), ca, 'second')
    settings = Settings(data_dir=tmp_path, entity_aip_enabled=True, entity_aip_port=min(first.port, second.port),
                        entity_aip_port_end=max(first.port, second.port), system_aip_bind_address='127.0.0.1',
                        system_aip_public_url='https://127.0.0.1:10000/aip/rpc')
    chat = SimpleNamespace(service=SimpleNamespace(database=pg_database, attachments=SimpleNamespace(directory=tmp_path)))
    dialogues = SimpleNamespace(database=pg_database, protocol_task=lambda *_: None)
    peer = PeerDialogueTasks(dialogues, settings)
    runtime = PersonalAipRuntime(settings, chat, peer_dialogues=peer)
    with pg_database.connect(write=True) as db:
        add_personal_identity(db, first, 'first')

    async def check():
        try:
            await runtime.sync()
            assert 'first' in runtime.instances
            with pg_database.connect(write=True) as db:
                db.execute("""INSERT INTO agent_wire_results(command_id,local_aic,peer_aic,session_id,task_id,state,document,user_id)
                              VALUES('cmd',?,?,'session','peer-task','working','{}','first')""", (first.aic, second.aic))
                db.execute("UPDATE avatars SET identity_status='retired' WHERE user_id='first'")
                add_personal_identity(db, second, 'second')
            first.state['certificates'][0]['status'] = 'revoked'
            (first.paths.certificates / 'atr-state.json').write_text(json.dumps(first.state))

            stop = personal_aip.stop_entity_agent
            async def stop_with_cleanup_error(*args):
                await stop(*args)
                raise OSError('temporary test cleanup failure')
            with monkeypatch.context() as patch:
                patch.setattr(personal_aip, 'stop_entity_agent', stop_with_cleanup_error)
                await runtime.sync()
            assert set(runtime.instances) == set(runtime.directories) == {'second'}
            assert not runtime.heartbeat.status('personal', 'first')['active']
            assert runtime.instances['second'][2].serving
            assert [row['outcome'] for row in peer.audits.pending(first.aic, None)] == ['interrupted']

            first.rotate()
            with pg_database.connect(write=True) as db:
                db.execute("UPDATE avatars SET identity_status='active' WHERE user_id='first'")
            async def storage_offline(*args):
                raise OSError('temporary test store failure')
            with monkeypatch.context() as patch:
                patch.setattr(peer.audits, 'flush', storage_offline)
                await runtime.sync()
                assert runtime.instances['first'][2].serving
                assert first.aic in peer.audits.pending_entities()

            await peer.retry_audits(runtime.instances)
            assert not peer.audits.pending_entities()
            audit = records(first, 'audit')
            assert [r['body']['taskState'] for r in audit] == ['interrupted']
            assert signing_leaves(first, audit) == [first.leaf]
        finally:
            await runtime.stop()

    asyncio.run(check())


def test_heartbeat_serving_delivery_recovery_and_rotation(tmp_path):
    from unittest.mock import AsyncMock
    from uuid import UUID
    from acps_sdk.amp.models import HeartbeatLogRecord, LogRecord
    from avatar.protocols.transport.heartbeat import AmpHeartbeatScheduler

    async def check():
        settings = Settings(data_dir=tmp_path, amp_heartbeat_log_max_bytes=1,
                            amp_heartbeat_log_backups=2, amp_kafka_brokers=('local.test:9092',),
                            amp_heartbeat_kafka_brokers=('monitor.test:9092',))
        scheduler = AmpHeartbeatScheduler(settings)
        scheduler.interval = .15
        scheduler.kafka.publish = AsyncMock()
        monitor = scheduler.heartbeat_kafka
        assert monitor.brokers == ('monitor.test:9092',)
        monitor.publish = AsyncMock(side_effect=TimeoutError)
        system = SimpleNamespace(serving=True)
        personal = SimpleNamespace(serving=True)
        await scheduler.register('system', 'system', 'system-aic', tmp_path, system)
        await scheduler.register('personal', 'user', 'user-aic', tmp_path, personal)
        await scheduler.register('personal', 'demo', 'DEMO-ignore', tmp_path, personal)

        async def until(condition):
            async with asyncio.timeout(3):
                while not condition():
                    await asyncio.sleep(.005)

        try:
            await until(lambda: scheduler.status('personal', 'user')['consecutive_failures'] and
                        scheduler.status('system', 'system')['consecutive_failures'])
            assert not scheduler.status('personal', 'demo')['active']
            await scheduler.unregister('system', 'system')
            monitor.publish.side_effect = None
            path = tmp_path / 'amp-logs/user-aic/heartbeat.log'
            await until(lambda: scheduler.summary()['sent_total'] >= 3)
            personal.serving = False
            await until(lambda: scheduler.status('personal', 'user')['skipped_total'] > 0)
            count = monitor.publish.await_count
            assert {p.name for p in path.parent.iterdir()} == {'heartbeat.log', 'heartbeat.log.1', 'heartbeat.log.2.gz'}
            assert path.stat().st_mode & 0o777 == 0o600
            topic, aic, payload = monitor.publish.await_args.args
            assert (topic, aic) == ('amp.heartbeat', 'user-aic')
            assert path.read_bytes() == payload + b'\n'
            record = HeartbeatLogRecord.model_validate_json(payload)
            assert LogRecord.model_validate_json(payload).schema_version == '2.3.0'
            assert UUID(record.log_id).version == 7 and record.integrity is None
            assert record.body.uptime_seconds > json.loads(path.with_suffix('.log.1').read_bytes())['body']['uptimeSeconds']
            await asyncio.sleep(.2)
            assert monitor.publish.await_count == count
            personal.serving = True
            await until(lambda: monitor.publish.await_count > count)
            assert scheduler.status('personal', 'user')['last_ok'] is True
            await scheduler.unregister('personal', 'user')
            assert scheduler.summary()['personal_active_count'] == 0

            protected = tmp_path / 'protected'
            protected.write_bytes(b'private')
            path.unlink()
            path.symlink_to(protected)
            await scheduler.register('personal', 'user', 'user-aic', tmp_path, personal)
            await until(lambda: scheduler.status('personal', 'user')['last_ok'] is False)
            assert protected.read_bytes() == b'private'
            scheduler.kafka.publish.assert_not_awaited()
        finally:
            await scheduler.close()
        assert monitor.closed and scheduler.kafka.closed
        scheduler.start()
        assert scheduler.heartbeat_kafka.brokers == monitor.brokers
        assert not scheduler.heartbeat_kafka.closed
        await scheduler.close()
    asyncio.run(check())


def test_replacing_heartbeat_target_drains_file_writer(tmp_path, monkeypatch):
    from threading import Event
    from unittest.mock import AsyncMock
    from avatar.protocols.transport import heartbeat

    entered, release = Event(), Event()
    writers = []

    def append(target, *_):
        writers.append(target.listener)
        if len(writers) == 1:
            entered.set()
            assert release.wait(5)

    async def check():
        scheduler = heartbeat.AmpHeartbeatScheduler(Settings(data_dir=tmp_path))
        scheduler.kafka.publish = AsyncMock()
        old, new = (SimpleNamespace(serving=True) for _ in range(2))
        args = ('system', 'system', 'system-aic', tmp_path)
        try:
            await scheduler.register(*args, old)
            assert await asyncio.to_thread(entered.wait, 2)
            original = scheduler.targets['system', 'system']
            await scheduler.register(*args, old)
            assert scheduler.targets['system', 'system'] is original
            replacement = asyncio.create_task(scheduler.register(*args, new))
            await asyncio.sleep(0)
            assert not replacement.done()
            release.set()
            await replacement
            async with asyncio.timeout(2):
                while not scheduler.status('system', 'system')['last_ok']:
                    await asyncio.sleep(.01)
            assert len(writers) == 2 and writers[0] is old and writers[1] is new
            scheduler.kafka.publish.assert_awaited_once()
        finally:
            release.set()
            await scheduler.close()

    monkeypatch.setattr(heartbeat, 'append_heartbeat', append)
    asyncio.run(check())
