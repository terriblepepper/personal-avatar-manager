"""Install grants and row policies from the schema's access declarations."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json

from psycopg import sql

from avatar.core.schema_acl import verify_relation_grants, verify_routine_grants


_CURRENT_ACCOUNT = sql.SQL("NULLIF(current_setting('avatar.user_id', true), '')")
_SERVICE_POLICY = 'avatar_service'
_READ_POLICY = 'avatar_runtime_read'
_WRITE_POLICY = 'avatar_runtime_write'
_METADATA_TABLE = 'avatar_rls_configuration'


@dataclass(frozen=True, slots=True)
class RelationAccess:
    name: str
    owner_column: str | None = None
    runtime_write: bool = False
    service_access: bool = True
    extra_read: str | None = None
    write_using: str | None = None
    select_columns: tuple[str, ...] = ()
    update_columns: tuple[str, ...] = ()
    insert_check: str | None = None
    update_using: str | None = None
    delete_using: str | None = None

    def read_condition(self):
        clauses = []
        if self.owner_column:
            clauses.append(sql.SQL('{}={}').format(sql.Identifier(self.owner_column), _CURRENT_ACCOUNT))
        if self.extra_read:
            clauses.append(sql.SQL('({})').format(sql.SQL(self.extra_read)))
        return sql.SQL(' OR ').join(clauses) if clauses else None

    def write_condition(self):
        if not self.runtime_write:
            return None
        if self.write_using:
            return sql.SQL(self.write_using)
        if self.owner_column:
            return sql.SQL('{}={}').format(sql.Identifier(self.owner_column), _CURRENT_ACCOUNT)
        raise ValueError(f'Runtime writes need an explicit account or condition on {self.name}')


@dataclass(frozen=True, slots=True)
class RoutineAccess:
    signature: str
    runtime: bool = False
    service: bool = True


def validate_roles(connection, runtime, service):
    owner, schema = connection.execute('SELECT current_user::text,current_schema()').fetchone()
    _validate_role_boundary(connection, owner, runtime, service)
    return owner, schema


def _validate_role_boundary(connection, owner, runtime, service):
    if len({owner, runtime, service}) != 3:
        raise ValueError('Migration, runtime and service roles must be distinct')
    roles = connection.execute("""
        SELECT rolcanlogin, rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication
        FROM pg_roles WHERE rolname::text = ANY(%s)
    """, ([runtime, service],)).fetchall()
    if len(roles) != 2 or any(not can_login or privileged for can_login, privileged in roles):
        raise ValueError('RLS requires two unprivileged login roles')
    for login, prohibited in ((runtime, [owner, service]), (service, [owner, runtime])):
        if connection.execute("""
            SELECT EXISTS(SELECT FROM unnest(%s::name[]) AS role
                WHERE pg_has_role(%s::name,role,'MEMBER'))
        """, (prohibited, login)).fetchone()[0]:
            raise ValueError('RLS roles must not inherit one another or the schema owner')


def _relation_catalog(connection):
    return connection.execute("""
        SELECT c.relname,pg_get_userbyid(c.relowner),c.relrowsecurity,c.relispartition
        FROM pg_class c WHERE c.relnamespace=current_schema()::regnamespace AND c.relkind IN ('r','p')
    """).fetchall()


def _check_inventory(catalog, access, metadata):
    by_name = {item.name: item for item in access}
    actual = {name for name, _, _, partition in catalog if not partition}
    expected = by_name.keys() | set(metadata)
    if len(by_name) != len(access) or actual != expected:
        raise ValueError(f'Unexpected relations for RLS: {sorted(actual - expected)}; missing: {sorted(expected - actual)}')
    return by_name


def _revoke_relation(connection, relation, roles):
    connection.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC,{}').format(relation, roles))
    # A prior column-level grant survives a table-wide REVOKE.
    columns = connection.execute("""
        SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass
            AND attnum>0 AND NOT attisdropped AND attacl IS NOT NULL
    """, (relation.as_string(connection),)).fetchall()
    if columns:
        identifiers = sql.SQL(',').join(sql.Identifier(name) for (name,) in columns)
        connection.execute(sql.SQL('REVOKE ALL ({}) ON {} FROM PUBLIC,{}').format(identifiers, relation, roles))


_COMMAND_POLICIES = {name: f'avatar_runtime_{name.lower()}' for name in ('INSERT','UPDATE','DELETE')}


def _commands(item):
    return (('INSERT', item.insert_check), ('UPDATE', item.update_using), ('DELETE', item.delete_using))


def _policies(item):
    if item.service_access:
        yield _SERVICE_POLICY, 'ALL', 'service', sql.SQL('true'), sql.SQL('true')
    if (read := item.read_condition()) is not None:
        yield _READ_POLICY, 'SELECT', 'runtime', read, None
    if (write := item.write_condition()) is not None:
        yield _WRITE_POLICY, 'ALL', 'runtime', write, write
    for command, condition in _commands(item):
        if condition:
            predicate = sql.SQL(condition)
            yield (_COMMAND_POLICIES[command], command, 'runtime',
                   predicate if command != 'INSERT' else None,
                   predicate if command != 'DELETE' else None)


_SERVICE_GRANTS = dict.fromkeys(('SELECT', 'INSERT', 'UPDATE', 'DELETE'), ())


def _grants(item, partition):
    if partition:
        return {}, {}
    if item is None:
        return {'SELECT': ()}, {'SELECT': ()}
    runtime = {'SELECT': item.select_columns} if item.read_condition() is not None else {}
    if item.runtime_write:
        runtime.update(dict.fromkeys(('INSERT', 'UPDATE', 'DELETE'), ()))
    for command, condition in _commands(item):
        if condition:
            runtime.setdefault(command, item.update_columns if command == 'UPDATE' else ())
    return runtime, _SERVICE_GRANTS if item.service_access else {}


def _install_policy(connection, relation, item, runtime, service):
    connection.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(relation))
    for policy in (_SERVICE_POLICY, _READ_POLICY, _WRITE_POLICY, *_COMMAND_POLICIES.values()):
        connection.execute(sql.SQL('DROP POLICY IF EXISTS {} ON {}').format(sql.Identifier(policy), relation))
    for name, command, kind, using, check in _policies(item):
        statement = sql.SQL('CREATE POLICY {} ON {} FOR {} TO {}').format(
            sql.Identifier(name), relation, sql.SQL(command), service if kind == 'service' else runtime)
        if using is not None:
            statement += sql.SQL(' USING ({})').format(using)
        if check is not None:
            statement += sql.SQL(' WITH CHECK ({})').format(check)
        connection.execute(statement)


def _fingerprint(document):
    return sha256(json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _declaration_fingerprint(access, routines, metadata, projections):
    policies = [(item.name, name, verb, kind, using.as_string() if using is not None else None,
                 check.as_string() if check is not None else None)
                for item in access for name, verb, kind, using, check in _policies(item)]
    return _fingerprint({
        'relations': sorted((asdict(item) for item in access), key=lambda item:item['name']),
        'routines': sorted((asdict(item) for item in routines), key=lambda item:item['signature']),
        'policies': sorted(policies), 'metadata': sorted(metadata), 'projection_ddl': projections,
    })


def install_schema_access(connection, runtime, service, *, access, routines=(), metadata=(), projections=()):
    owner, schema = validate_roles(connection, runtime, service)
    runtime_role, service_role = map(sql.Identifier, (runtime, service))
    roles = sql.SQL(',').join((runtime_role, service_role))
    namespace = sql.Identifier(schema)
    connection.execute(sql.SQL('REVOKE CREATE ON SCHEMA {} FROM PUBLIC,{}').format(namespace, roles))
    connection.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(namespace, roles))
    connection.execute("""
        CREATE TABLE IF NOT EXISTS avatar_rls_configuration (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            revision integer NOT NULL CHECK (revision > 0),
            runtime_role name NOT NULL,
            service_role name NOT NULL
        )
    """)
    connection.execute("""
        ALTER TABLE avatar_rls_configuration
            ADD COLUMN IF NOT EXISTS declaration_fingerprint text,
            ADD COLUMN IF NOT EXISTS catalog_fingerprint text
    """)
    # Keep the legacy revision column readable by the previous release during rollback.
    connection.execute("""
        INSERT INTO avatar_rls_configuration (revision,runtime_role,service_role)
        VALUES (2,%s,%s) ON CONFLICT (singleton) DO NOTHING
    """, (runtime, service))
    installed = connection.execute(
        'SELECT runtime_role::text,service_role::text FROM avatar_rls_configuration'
    ).fetchone()
    if installed != (runtime, service):
        raise ValueError('RLS role changes require an explicit migration')
    catalog = _relation_catalog(connection)
    declarations = _check_inventory(catalog, access, (*metadata, _METADATA_TABLE))
    for name, relation_owner, _, partition in catalog:
        if relation_owner != owner:
            raise ValueError(f'Migration role does not own {name}')
        relation = sql.Identifier(schema, name)
        _revoke_relation(connection, relation, roles)
        if partition:
            connection.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(relation))
        elif name in declarations:
            _install_policy(connection, relation, declarations[name], runtime_role, service_role)
        for role, grants in zip((runtime_role, service_role), _grants(declarations.get(name), partition), strict=True):
            for verb, fields in grants.items():
                privilege = sql.SQL(verb)
                if fields:
                    privilege += sql.SQL(' ({})').format(sql.SQL(',').join(map(sql.Identifier, fields)))
                connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(privilege, relation, role))
    connection.execute(sql.SQL('REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM PUBLIC,{}').format(namespace, roles))
    connection.execute(sql.SQL('GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}').format(namespace, service_role))
    for (sequence,) in connection.execute("""
        SELECT s.relname FROM pg_class s JOIN pg_depend d ON d.objid=s.oid
        JOIN pg_class t ON t.oid=d.refobjid
        WHERE s.relnamespace=current_schema()::regnamespace AND s.relkind='S'
            AND d.deptype IN ('a','i') AND t.relname=ANY(%s)
    """, ([item.name for item in access if item.runtime_write or item.insert_check],)).fetchall():
        connection.execute(sql.SQL('GRANT USAGE ON SEQUENCE {} TO {}').format(
            sql.Identifier(schema, sequence), runtime_role))
    connection.execute(sql.SQL('REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA {} FROM PUBLIC,{}').format(namespace, roles))
    for routine in routines:
        selected = [role for role, allowed in ((runtime_role, routine.runtime), (service_role, routine.service)) if allowed]
        function = connection.execute('SELECT (%s::regprocedure)::text', (routine.signature,)).fetchone()[0]
        if selected:
            connection.execute(sql.SQL('GRANT EXECUTE ON FUNCTION {} TO {}').format(
                sql.SQL(function), sql.SQL(',').join(selected)))

    snapshot = _catalog_fingerprint(connection, runtime, service, access, routines, metadata)
    connection.execute("""
        UPDATE avatar_rls_configuration SET declaration_fingerprint=%s,catalog_fingerprint=%s
    """, (_declaration_fingerprint(access, routines, metadata, projections), snapshot))


def _catalog_fingerprint(connection, runtime, service, access, routines, metadata):
    catalog = _relation_catalog(connection)
    declarations = _check_inventory(catalog, access, (*metadata, _METADATA_TABLE))
    owners = {owner for _, owner, _, _ in catalog}
    if len(owners) != 1:
        raise ValueError('RLS relations must share the migration owner')
    _validate_role_boundary(connection, owners.pop(), runtime, service)
    policy_rows = connection.execute("""
        SELECT tablename,policyname,cmd,roles,permissive,qual,with_check
        FROM pg_policies WHERE schemaname=current_schema() ORDER BY tablename,policyname
    """).fetchall()
    expected_policies = set()
    expected_grants = {}
    for name, _, rls, partition in catalog:
        item = declarations.get(name)
        if (partition or item is not None) and not rls:
            raise ValueError(f'Row security is not enabled on {name}')
        for role, grants in zip((runtime, service), _grants(item, partition), strict=True):
            expected_grants[name, role] = grants
        if item is not None:
            for policy, command, kind, _, _ in _policies(item):
                expected_policies.add((name, policy, command, (runtime if kind == 'runtime' else service,), 'PERMISSIVE'))
    if {(name, policy, command, tuple(roles), mode) for name, policy, command, roles, mode, _, _ in policy_rows} != expected_policies:
        raise ValueError('Unexpected installed row policies')
    verify_relation_grants(connection, [runtime, service], expected_grants)
    functions = verify_routine_grants(connection, [runtime, service], routines)
    return _fingerprint((policy_rows, functions))


def verify_schema_access(connection, runtime, service, *, access, routines=(), metadata=(), projections=()):
    row = connection.execute("""
        SELECT to_jsonb(c)->>'declaration_fingerprint',to_jsonb(c)->>'catalog_fingerprint'
        FROM avatar_rls_configuration c
    """).fetchone()
    if not row or row[0] != _declaration_fingerprint(access, routines, metadata, projections):
        raise ValueError('Unexpected RLS declaration fingerprint. Run python -m avatar.runtime.schema as the migration owner.')
    if row[1] != _catalog_fingerprint(connection, runtime, service, access, routines, metadata):
        raise ValueError('Unexpected RLS catalog fingerprint. Run python -m avatar.runtime.schema as the migration owner.')
