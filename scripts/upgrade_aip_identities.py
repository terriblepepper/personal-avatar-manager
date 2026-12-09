"""Reissue one personal identity at a time after stopping all application writers."""
import argparse
import asyncio
import fcntl
import json
import os
import socket
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import psycopg
from psycopg import sql
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wit import WitAgent
from wit.acps.atr import TRUSTED_REGISTRATION, RegistryClient
from wit.acps.identity.acs import validate_registration_candidate_acs

from avatar.core.config import Settings
from avatar.core.execution import blocking_context
from avatar.core.schema_registry import SCHEMA_VERSION
from avatar.protocols.identity.acs import endpoint_alt_names
from avatar.protocols.identity.atr_config import read_atr_config
from avatar.protocols.identity.document import (
    LocalEntityDirectory, identity_json, registration_candidate, sync_component_acs,
    wit_candidate_config,
)
from avatar.protocols.identity.system import create_identity_json, private_directory
from avatar.protocols.registration.entity import certificate_projection, entity_identity_paths
from avatar.protocols.registration.maintenance import maintain_registered
from avatar.protocols.transport.certificates import registration_component
from avatar.protocols.transport.endpoints import entity_ingress_config, personal_endpoint
from avatar.protocols.transport.ready import RegistryReadyTransport


class UpgradeError(ValueError):
    pass


# AIC aliases and audit records document past admissions. Updating them would erase provenance.
REFERENCE_EXTRAS = {('avatar_aip_tasks', 'direct_peer'), ('chat_conversations', 'caller_id')}
JSON_REFERENCES = {
    'agent_intents': ('document',),
    'chat_generation_jobs': ('payload', 'authorization', 'snapshot'),
    'agent_dialogues': ('agent_checkpoint', 'pending_file_delivery'),
    'avatar_aip_tasks': ('document',),
    'avatar_direct_receipts': ('document',),
    'agent_wire_results': ('document',),
    'agent_wire_receipts': ('document',),
    'agent_wire_delegated_results': ('document',),
    'system_management_tasks': ('document',),
    'system_management_receipts': ('response',),
}
AIC_KEYS = {
    'aic', 'senderId', 'receiverId', 'mentions', 'local_aic', 'peer_aic', 'target_aic',
    'selected_aic', 'responder_aic', 'speaker_aic', 'own_aic', 'caller_aic', 'writer_aic',
    'expected_aic', 'remote_aic',
}
SIGNED_KEYS = {'signature', 'signatureValue', 'jws'}


def rewrite_references(value, old, new, kind=None):
    if isinstance(value, dict):
        if SIGNED_KEYS.intersection(value):
            return value
        return {key: rewrite_references(item, old, new, key) for key, item in value.items()}
    if isinstance(value, list):
        return [rewrite_references(item, old, new, kind) for item in value]
    return new if kind in AIC_KEYS and value == old else value


def select_identity(connection, user_id=None):
    return connection.execute(
        """SELECT a.user_id, a.aic, a.acs_document, p.port
           FROM avatars a LEFT JOIN avatar_entity_ports p ON p.user_id=a.user_id
           WHERE a.account_status='active' AND a.identity_status='active' AND a.aic NOT LIKE 'DEMO-%%'
             AND (%s::text IS NULL OR a.user_id=%s)
           ORDER BY a.user_id""",
        (user_id, user_id),
    ).fetchall()


def make_candidate(settings, row, config):
    original = registration_candidate(config)
    document = json.loads(row['acs_document'])
    user_id, port = row['user_id'], row['port']
    if config.mode != 'integrated' or document.get('entityUserId') != user_id:
        raise UpgradeError('Only standalone personal identities may be migrated')
    expected = [personal_endpoint(settings, document.get('webAppUrl'), port)]
    certificate = dict(original['certificate'], altNames=endpoint_alt_names(ep['url'] for ep in expected))
    replacement = {**original, 'endPoints': expected, 'certificate': certificate}
    validate_registration_candidate_acs(replacement)
    return replacement


def plan_ports(settings, connection, rows):
    if settings.aip_port_reuse_enabled or all(row['port'] is not None for row in rows):
        return rows
    start, end, _ = entity_ingress_config(settings)
    reserved = {row['port'] for row in connection.execute('SELECT port FROM avatar_entity_ports')}
    free = (port for port in range(start, end + 1) if port not in reserved)
    result = []
    for row in rows:
        port = row['port'] if row['port'] is not None else next(free, None)
        if port is None:
            raise UpgradeError('The fixed port pool has no remaining ports')
        result.append({**row, 'port': port})
    return result


def reference_columns(connection):
    return [(row['relname'], row['attname']) for row in connection.execute(
        """SELECT r.relname, a.attname
           FROM pg_class r JOIN pg_namespace n ON n.oid=r.relnamespace
           JOIN pg_attribute a ON r.oid=a.attrelid
           WHERE n.nspname=current_schema() AND r.relkind IN ('r','p') AND NOT r.relispartition
             AND r.relname NOT IN ('avatars','avatar_identity_changes')
             AND a.attnum>0 AND NOT a.attisdropped AND a.atttypid='text'::regtype
           ORDER BY r.relname, a.attnum"""
    ) if row['attname'] == 'aic' or row['attname'].endswith('_aic')
            or (row['relname'], row['attname']) in REFERENCE_EXTRAS]


def dependent_foreign_keys(connection):
    return connection.execute(
        """SELECT c.relname,cst.conname,cst.condeferrable,cst.condeferred
           FROM pg_constraint cst JOIN pg_class c ON c.oid=cst.conrelid
           JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE cst.contype='f' AND cst.conparentid=0 AND n.nspname=current_schema()
             AND EXISTS (SELECT 1 FROM pg_attribute a
                 WHERE a.attrelid=c.oid AND a.attnum=ANY(cst.conkey) AND right(a.attname,4)='_aic')
           ORDER BY c.relname,cst.conname"""
    ).fetchall()


def update_json(connection, table, column, old, new):
    relation, field = sql.Identifier(table), sql.Identifier(column)
    rows = connection.execute(sql.SQL(
        'SELECT tableoid, ctid, {} AS document FROM {} WHERE strpos({},%s)>0'
    ).format(field, relation, field), (old,)).fetchall()
    changed = 0
    for row in rows:
        original = json.loads(row['document'])
        converted = rewrite_references(original, old, new)
        if original != converted:
            result = connection.execute(sql.SQL(
                'UPDATE {} SET {}=%s WHERE tableoid=%s::oid AND ctid=%s::tid'
            ).format(relation, field), (
                json.dumps(converted, ensure_ascii=False, separators=(',', ':')),
                row['tableoid'], row['ctid'],
            ))
            if result.rowcount != 1:
                raise UpgradeError('A business document changed during identity migration')
            changed += 1
    return changed


def migrate_references(connection, uid, old, entity, expected):
    new = entity.aic
    document = entity.material.acs
    metadata = certificate_projection(entity.material, entity.generation, '')
    metadata.update(mode='acps-direct')
    metadata.pop('ontology_aic', None)
    if (old == new or document['entityUserId'] != uid
            or document['endPoints'] != expected['endPoints']):
        raise UpgradeError('The signed replacement does not match the reserved identity')
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    with connection.transaction():
        connection.execute("SET LOCAL row_security=off")
        row = connection.execute(
            "SELECT aic FROM avatars WHERE user_id=%s AND identity_status='active' FOR UPDATE", (uid,),
        ).fetchone()
        if row is None or row['aic'] != old:
            raise UpgradeError('The production identity changed before migration')
        constraints = dependent_foreign_keys(connection)
        for key in constraints:
            alter = sql.SQL('ALTER TABLE {} ALTER CONSTRAINT {} ').format(
                sql.Identifier(key['relname']), sql.Identifier(key['conname']))
            if not key['condeferrable']:
                connection.execute(alter + sql.SQL('DEFERRABLE INITIALLY IMMEDIATE'))
        connection.execute('SET CONSTRAINTS ALL DEFERRED')
        references = {}
        for table, field in reference_columns(connection):
            relation, column = sql.Identifier(table), sql.Identifier(field)
            query = sql.SQL('UPDATE {} SET {}=%s WHERE {}=%s').format(relation, column, column)
            count = connection.execute(query, (new, old)).rowcount
            if count:
                references[f'{table}.{field}'] = count
        for table, columns in JSON_REFERENCES.items():
            for field in columns:
                count = update_json(connection, table, field, old, new)
                if count:
                    references[f'{table}.{field}'] = count
        connection.execute(
            """UPDATE avatars SET aic=%s, certificate=%s, acs_document=%s, cert_id=%s,
                      cert_expires_at=%s, cert_mode=%s, acs_version=%s, environment=%s,
                      updated_at=now(), version=version+1
               WHERE user_id=%s AND aic=%s""",
            (new, encode(metadata), encode(document), metadata['id'], metadata['expires_at'],
             metadata['mode'], document['version'], document['entityMeta']['environment'], uid, old),
        )
        connection.execute(
            """UPDATE profiles SET acs_document=%s, updated_at=now()
               WHERE user_id=%s AND (status='active' OR acs_document::jsonb->>'aic'=%s)""",
            (encode(document), uid, old),
        )
        connection.execute(
            """INSERT INTO avatar_identity_changes (old_aic,new_aic,user_id,created_at)
               VALUES (%s,%s,%s,now())""",
            (old, new, uid),
        )
        connection.execute('SET CONSTRAINTS ALL IMMEDIATE')
        for key in constraints:
            if not key['condeferrable']:
                connection.execute(sql.SQL('ALTER TABLE {} ALTER CONSTRAINT {} NOT DEFERRABLE').format(
                    sql.Identifier(key['relname']), sql.Identifier(key['conname'])))
        return references


def configuration(settings, directory):
    return read_atr_config(directory / 'registration.json', settings.registry_username, settings.registry_password)


async def login_registry(client, config):
    credentials = config.registry_credentials
    reply = await client.post('/api/v1/auth/login', data={
        'username': credentials.username, 'password': credentials.password,
    })
    reply.raise_for_status()
    client.headers['Authorization'] = 'Bearer ' + reply.json()['access_token']
    account = await client.get('/api/v1/account/me')
    account.raise_for_status()
    if not {'ADMIN', 'STAFF'}.intersection(account.json().get('roles', ())):
        raise UpgradeError('Registry reviewer privilege is required before any revocation')


def registry_session(config):
    return httpx.AsyncClient(base_url=config.endpoints.registry_url, transport=RegistryReadyTransport(config),
                             trust_env=False, follow_redirects=False, timeout=30)


def verify_review_target(record, identifier, candidate):
    doc = record.get('acs') or {}
    if (str(record.get('id')) != str(identifier) or record.get('is_ontology') is not False
            or record.get('is_deleted') is not False
            or any(doc.get(key) != candidate[key] for key in ('entityUserId', 'endPoints', 'webAppUrl'))
            or (doc.get('certificate') or {}).get('altNames') != candidate['certificate']['altNames']):
        raise UpgradeError('Registry review target does not match the prepared ACS')
    return record.get('approval_status')


async def approve_candidate(config, identifier, candidate):
    async with registry_session(config) as client:
        await login_registry(client, config)
        path = '/api/v1/agent/staff/' + quote(str(identifier), safe='')
        reply = await client.get(path)
        reply.raise_for_status()
        status = verify_review_target(reply.json(), identifier, candidate)
        if status == 'APPROVED':
            return
        if status != 'PENDING':
            raise UpgradeError('Registry application is not pending review')
        await client.post(path + '/process', json={'approve': True})
        verified = await client.get(path)
        verified.raise_for_status()
        if verify_review_target(verified.json(), identifier, candidate) != 'APPROVED':
            raise UpgradeError('Registry has not confirmed approval of the prepared ACS')


async def advance(config):
    async with blocking_context(wit_candidate_config(config)) as input_config:
        registry = RegistryClient(input_config, transport=RegistryReadyTransport(input_config))
        component = registration_component(input_config, registry=registry)
        agent = WitAgent(metadata={'application': 'personal-avatar-manager', 'entry': 'identity-rollover'})
        agent.install(component, required=True)
        try:
            async with agent:
                return await agent.context.get(TRUSTED_REGISTRATION).up()
        finally:
            sync_component_acs(config, component)


def ensure_stopped():
    port = int(os.getenv('AVATAR_PORT', '18080'))
    with socket.socket() as probe:
        probe.settimeout(2)
        if probe.connect_ex(('127.0.0.1', port)) == 0:
            raise UpgradeError('Stop the application before running this command in apply mode')


def require_backup(backup):
    dump = backup / 'avatar.dump'
    if (backup.is_symlink() or not backup.is_dir() or backup.stat().st_mode & 0o077
            or dump.is_symlink() or not dump.is_file()):
        raise UpgradeError('Apply mode requires a private offline recovery point with avatar.dump')
    with dump.open('rb') as stream:
        if stream.read(5) != b'PGDMP':
            raise UpgradeError('The supplied archive is not a PostgreSQL custom-format dump')


def stable_trust_bundle(config, identity_root):
    path = config.endpoints.ca_cert_path
    if path is None or not path.is_file():
        raise UpgradeError('The operator CA trust bundle is missing')
    absolute = path.resolve()
    if absolute.is_relative_to(identity_root.resolve()):
        raise UpgradeError('Move CA trust outside the identity directory before rollover')
    return absolute


async def roll_over(settings, connection, row, backup):
    uid, old = row['user_id'], row['aic']
    paths = entity_identity_paths(settings.data_dir, uid)
    stage = backup / 'identity-rollover' / uid
    previous, work = stage / 'revoked', stage / 'replacement'
    if paths.root.parent.stat().st_dev != backup.stat().st_dev:
        raise UpgradeError('Identity and recovery directories must be on the same filesystem')
    if paths.acs.exists():
        current = identity_json(paths.acs)
        if current.get('aic') == old:
            current_config = configuration(settings, paths.root)
            expected = make_candidate(settings, row, current_config)
            if (current['endPoints'] == expected['endPoints']
                    and current['certificate']['altNames'] == expected['certificate']['altNames']):
                LocalEntityDirectory.load(current_config, old)
                return 'already matches the registered endpoint priority'
    old_root = previous if previous.exists() else paths.root
    old_config = configuration(settings, old_root)
    if identity_json(old_config.paths.acs_path).get('aic') != old:
        raise UpgradeError('The existing on-disk ACS and database identity do not match')
    expected = make_candidate(settings, row, old_config)
    trust = stable_trust_bundle(old_config, old_root)
    if not stage.exists():
        LocalEntityDirectory.load(old_config, old)
    async with registry_session(old_config) as client:
        await login_registry(client, old_config)
    private_directory(stage)
    if not previous.exists():
        private_directory(work)
        private_directory(work / 'certificates')
        source = identity_json(paths.registration)
        source.update(acs_path='acs.json', state_dir='certificates',
                      ca_cert_path=str(trust))
        create_identity_json(work / 'registration.json', source)
        config = configuration(settings, work)
        create_identity_json(config.paths.acs_path, expected)
        if registration_candidate(config) != expected:
            raise UpgradeError('The staged ACS no longer matches the current signed identity')
        revocation_marker = stage / 'revoked.json'
        if not revocation_marker.exists():
            await maintain_registered(old_config, old, 'unregister')
            create_identity_json(revocation_marker, {'aic': old})
        elif identity_json(revocation_marker).get('aic') != old:
            raise UpgradeError('The revocation marker does not match this account')
        result = await advance(config)
        if str(result.phase) == 'pending_review':
            await approve_candidate(config, result.registration_id, expected)
            result = await advance(config)
        if str(result.phase) != 'active' or not result.aic:
            raise UpgradeError(f'Registration is in {result.phase}; resume with the same recovery point')
        entity = LocalEntityDirectory.load(config, result.aic)
        if (entity.aic == old or entity.material.acs['entityUserId'] != uid
                or entity.material.acs['endPoints'] != expected['endPoints']):
            raise UpgradeError('The signed replacement does not match the prepared identity')
        paths.root.rename(previous)
        work.rename(paths.root)
    else:
        if not paths.root.exists():
            work.rename(paths.root)
        config = configuration(settings, paths.root)
        aic = identity_json(config.paths.acs_path).get('aic')
        if not aic:
            raise UpgradeError('The staged replacement identity is incomplete')
        entity = LocalEntityDirectory.load(config, aic)
    if entity.material.acs['entityUserId'] != uid:
        raise UpgradeError('The replacement identity belongs to another account')
    refs = migrate_references(connection, uid, old, entity, expected)
    return f'migrated {sum(refs.values())} references across {len(refs)} columns'


async def run(args, dsn):
    settings = Settings.from_env()
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as connection:
        connection.execute("SET row_security=off")
        versions = connection.execute('SELECT version FROM avatar_schema_version').fetchall()
        if versions != [{'version': SCHEMA_VERSION}]:
            raise UpgradeError('The configured database is not on the current application schema')
        if args.dry_run:
            with connection.transaction():
                connection.execute('SET TRANSACTION READ ONLY')
                rows = select_identity(connection, args.user_id)
                if not rows:
                    raise UpgradeError('No active personal identity matched')
                visited = set()
                for row in plan_ports(settings, connection, rows):
                    paths = entity_identity_paths(settings.data_dir, row['user_id'])
                    config = configuration(settings, paths.root)
                    LocalEntityDirectory.load(config, row['aic'])
                    stable_trust_bundle(config, paths.root)
                    candidate = make_candidate(settings, row, config)
                    endpoint = candidate['endPoints'][0]['url']
                    if endpoint in visited:
                        raise UpgradeError('Multiple personal identities would publish the same endpoint')
                    visited.add(endpoint)
                    print(f'eligible endpoint {endpoint}')
            return
        ensure_stopped()
        backup = args.backup_dir
        require_backup(backup)
        with (backup / '.identity-rollover.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not connection.execute(
                "SELECT pg_try_advisory_lock(hashtextextended('avatar:dual-identity-rollover',0)) AS locked"
            ).fetchone()['locked']:
                raise UpgradeError('An identity rollover is already running')
            rows = select_identity(connection, args.user_id)
            if len(rows) != 1:
                raise UpgradeError('Apply mode needs one active personal account')
            busy = connection.execute(
                '''
                SELECT EXISTS (
                    SELECT FROM avatar_identity_jobs WHERE user_id=%s AND status IN ('queued','running','waiting')
                    UNION ALL
                    SELECT FROM account_provision_jobs WHERE user_id=%s AND status IN ('queued','running','waiting')
                ) AS busy
                ''',
                (args.user_id, args.user_id),
            ).fetchone()['busy']
            if busy:
                raise UpgradeError('Finish outstanding provisioning or identity maintenance before rollover')
            row, = plan_ports(settings, connection, rows)
            if rows[0]['port'] is None and row['port'] is not None:
                connection.execute('INSERT INTO avatar_entity_ports(user_id,port) VALUES(%s,%s)',
                                   (row['user_id'], row['port']))
            print(await roll_over(settings, connection, row, backup))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--dry-run', action='store_true', help='Validate local materials and proposed ACS without writes')
    action.add_argument('--apply', action='store_true', help='Revoke and replace one identity while the application is stopped')
    parser.add_argument('--user-id')
    parser.add_argument('--backup-dir', type=Path)
    args = parser.parse_args()
    dsn = os.getenv('AVATAR_PG_MIGRATION_URL')
    if not dsn:
        parser.error('AVATAR_PG_MIGRATION_URL must select the migration owner')
    if args.apply and (not args.user_id or not args.backup_dir):
        parser.error('--apply requires --user-id and --backup-dir')
    try:
        asyncio.run(run(args, dsn))
    except UpgradeError as error:
        parser.exit(1, f'Upgrade paused: {error}\n')
    except psycopg.Error as error:
        parser.exit(1, f'Upgrade paused (PostgreSQL {error.sqlstate or "connection"}); use the same recovery point\n')
    except Exception as error:
        parser.exit(1, f'Upgrade paused ({type(error).__name__}); preserve the recovery point and ATR state\n')


if __name__ == '__main__':
    main()
