"""Network-level ACPs regression tests using a new, isolated CA in every test."""
import asyncio
import hashlib
import ipaddress
import json
import socket
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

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
from wit_acps_task_runtime import TASK_RUNTIME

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


def issue(name, *, ca=None, usage=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer, issuer_key = (ca[0].subject, ca[1]) if ca else (subject, key)
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=not ca, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, not ca, not ca, None, None), critical=True))
    if ca:
        cert = (cert.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
                .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier('acps://' + name),
                    x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False))
    return cert.sign(issuer_key, hashes.SHA256()), key


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def key_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


class Identity:
    def __init__(self, paths, aic, ca, user_id):
        self.paths, self.aic, self.ca = paths, aic, ca
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.url = f'https://127.0.0.1:{self.port}/aip/rpc'
        if user_id == SYSTEM_ENTITY_ID:
            candidate = build_system_acs('https://example.test', self.url)
        else:
            ontology = dict(build_avatar_ontology_acs('https://example.test'), aic=new_aic(0), active=True)
            candidate = build_entity_candidate(ontology, user_id, {}, system_aip_endpoint(self.url),
                {'keycloakIssuer':'https://issuer.example.test', 'keycloakSubject':user_id})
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

    def rotate(self):
        records = []
        for kind, usage in [('client', ExtendedKeyUsageOID.CLIENT_AUTH), ('server', ExtendedKeyUsageOID.SERVER_AUTH)]:
            cert, key = issue(self.aic, ca=self.ca, usage=usage)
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
    return [json.loads(line) for line in lines.splitlines()]


def signing_leaves(identity, audit):
    leaves = []
    for record in audit:
        assert set(record['integrity']) >= {'alg', 'x5t#S256', 'sig', 'x5c'}
        result = verify_log_integrity(record, trust_anchor_pems=[pem(identity.ca[0]).encode()],
                                      aic=identity.aic, now=datetime.now(UTC))
        assert result.ok, result.failure
        leaves.append(result.leaf_pem.decode())
    return leaves


def test_system_mtls_audits_rotation_and_shutdown(tmp_path, monkeypatch):
    ca = issue('Ephemeral test CA')
    system = Identity(system_identity_paths(tmp_path), new_aic(1), ca, SYSTEM_ENTITY_ID)
    peer = Identity(entity_identity_paths(tmp_path, 'caller'), new_aic(2), ca, 'caller')
    settings = Settings(data_dir=tmp_path, system_aip_enabled=True, system_aip_aic=system.aic,
                        system_aip_bind_address='127.0.0.1', system_aip_port=system.port, system_aip_public_url=system.url)
    runtime = SystemAipRuntime(settings, None)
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
                    task_runtime = runtime.agent.context.get(TASK_RUNTIME)
                    await asyncio.wait_for(asyncio.gather(*task_runtime.workers.values()), 3)
                    finish.clear()
                    # Startup reloads the endpoint TLS context from the new committed generation.
                    await runtime.stop()
                    await runtime.start()
                    assert runtime.agent is not None
                    denied = command(peer, system, 'denied', 'start', question=question)
                    denied['commandParams'] = {'skillId':'undeclared-fixture-skill'}
                    error = await rpc(peer, system, denied, {'Authorization':'Bearer ' + token})
                    assert error['error']['code'] == -32012
                else:
                    third = system.rotate()
        finally:
            await runtime.stop()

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
            task_runtime = runtime.agent.context.get(TASK_RUNTIME)
            assert not task_runtime.store.items('audit-failure')
            result = await rpc(peer, system, command(peer, system, 'stops', 'get'))
            assert result['result']['status']['state'] == 'failed'
        finally:
            await runtime.stop()

    asyncio.run(check())

def test_personal_mtls_access_health_and_identity_reload(tmp_path, pg_database, monkeypatch):
    ca = issue('Ephemeral test CA')
    identity = Identity(entity_identity_paths(tmp_path, 'owner'), new_aic(3), ca, 'owner')
    settings = Settings(data_dir=tmp_path, entity_aip_enabled=True, entity_aip_port=identity.port,
                        entity_aip_port_end=identity.port, system_aip_bind_address='127.0.0.1',
                        system_aip_public_url='https://127.0.0.1:10000/aip/rpc', town_public_enabled=True)
    chat = SimpleNamespace(service=SimpleNamespace(database=pg_database, attachments=SimpleNamespace(directory=tmp_path)))
    runtime = PersonalAipRuntime(settings, chat)
    with pg_database.connect(write=True) as db:
        db.execute("INSERT INTO users(id,username,password,role,created_at) VALUES('owner','owner','unused','user','now')")
        db.execute("""INSERT INTO avatar_records(user_id,aic,certificate,profile,last_modified_at,created_at,updated_at)
                      VALUES('owner',?,'{}','{}','now','now','now')""", (identity.aic,))
        db.execute("""INSERT INTO oidc_identities(issuer,subject,user_id,username)
                      VALUES('https://issuer.example.test','owner','owner','owner')""")
        db.execute("INSERT INTO avatar_entity_ports(user_id,port) VALUES('owner',?)", (identity.port,))

    async def answer(*args, commit, **kwargs):
        with pg_database.connect(write=True, account_scope='owner') as db:
            commit(db, 'Synthetic response')

    monkeypatch.setattr(runtime.tasks, 'answer', answer)
    question, token = 'private-question-' + uuid4().hex, uuid4().hex
    visitor = {'x-avatar-access':'public'}
    async def check():
        try:
            await runtime.sync()
            assert 'owner' in runtime.instances, runtime.failures
            agent = runtime.instances['owner'][1]
            context = AipContext(identity.aic, identity.aic)
            health = command(identity, identity, 'health-' + uuid4().hex, 'get')
            with use_local_entity(await runtime.directories['owner'].select(identity.aic)):
                with pytest.raises(DirectRemoteError) as error:
                    await agent.context.get(DIRECT_LEADER).get_task(health, context=context, endpoint=identity.url)
            assert error.value.error['code'] == -32001
            path = identity.paths.root / 'amp-logs' / identity.aic / 'audit.log'
            assert not path.exists() or health['taskId'] not in path.read_text()
            start = command(identity, identity, 'personal-task', 'start', question=question)
            with use_local_entity(await runtime.directories['owner'].select(identity.aic)):
                result = await agent.context.get(DIRECT_LEADER).start_task(start, context=context, endpoint=identity.url)
            assert result['status']['state'] == 'accepted'
            await asyncio.wait_for(asyncio.gather(*agent.context.get(TASK_RUNTIME).workers.values()), 5)
            query = command(identity, identity, 'personal-task', 'get')
            result = await rpc(identity, identity, query, visitor)
            assert result['result']['products'][0]['dataItems'][0]['text'] == 'Synthetic response'
            with pg_database.connect(write=True) as db:
                db.execute("UPDATE oidc_identities SET username='renamed' WHERE user_id='owner'")
            await runtime.sync()
            assert runtime.instances['owner'][1] is not agent
            assert runtime.instances['owner'][2].serving
            result = await rpc(identity, identity, query, visitor)
            assert result['result']['status']['state'] == 'awaiting-completion'
            result = await rpc(identity, identity, query, {**visitor, 'x-avatar-visitor-session':token})
            assert result['error']['code'] == -32009
        finally:
            await runtime.stop()
        audits = records(identity, 'audit', question, token)
        assert set(signing_leaves(identity, audits)) == {identity.leaf}
        assert any(r['body'].get('taskState') == 'awaiting-completion' for r in audits)
        access = records(identity, 'access', question, token)
        starts = [r['body'] for r in access if r.get('correlationId') == 'personal-task'
                  and r['body']['request']['method'] == 'start']
        assert sorted((b['direction'], b['outcome']) for b in starts) == [('inbound','success'), ('outbound','success')]
        directions = [r['body']['direction'] for r in access if r.get('correlationId') == health['taskId']]
        assert sorted(directions) == ['inbound', 'outbound']

    asyncio.run(check())
