"""Install grants and row policies from the schema's access declarations."""
from dataclasses import dataclass

from psycopg import sql


_CURRENT_ACCOUNT = sql.SQL("NULLIF(current_setting('avatar.user_id', true), '')")
_SERVICE_POLICY = 'avatar_service'
_READ_POLICY = 'avatar_runtime_read'
_WRITE_POLICY = 'avatar_runtime_write'
# Bump when an installed policy or grant changes.
_POLICY_REVISION = 2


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
    return owner, schema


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


def _install_policy(connection, relation, item, runtime, service):
    connection.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(relation))
    for policy in (_SERVICE_POLICY, _READ_POLICY, _WRITE_POLICY, *_COMMAND_POLICIES.values()):
        connection.execute(sql.SQL('DROP POLICY IF EXISTS {} ON {}').format(sql.Identifier(policy), relation))
    if item.service_access:
        connection.execute(sql.SQL('CREATE POLICY {} ON {} TO {} USING (true) WITH CHECK (true)').format(
            sql.Identifier(_SERVICE_POLICY), relation, service))
        connection.execute(sql.SQL('GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}').format(relation, service))
    if (read := item.read_condition()) is not None:
        columns = (sql.SQL(' ({})').format(sql.SQL(',').join(map(sql.Identifier, item.select_columns)))
                   if item.select_columns else sql.SQL(''))
        connection.execute(sql.SQL('GRANT SELECT{} ON {} TO {}').format(columns, relation, runtime))
        connection.execute(sql.SQL('CREATE POLICY {} ON {} FOR SELECT TO {} USING ({})').format(
            sql.Identifier(_READ_POLICY), relation, runtime, read))
    if (write := item.write_condition()) is not None:
        connection.execute(sql.SQL('GRANT INSERT, UPDATE, DELETE ON {} TO {}').format(relation, runtime))
        connection.execute(sql.SQL('CREATE POLICY {} ON {} TO {} USING ({}) WITH CHECK ({})').format(
            sql.Identifier(_WRITE_POLICY), relation, runtime, write, write))
    for command, condition in _commands(item):
        if not condition:
            continue
        privilege = sql.SQL(command)
        if command == 'UPDATE' and item.update_columns:
            privilege += sql.SQL(' ({})').format(sql.SQL(',').join(map(sql.Identifier, item.update_columns)))
        connection.execute(sql.SQL('GRANT {} ON {} TO {}').format(privilege, relation, runtime))
        predicate = sql.SQL(condition)
        clause = (sql.SQL('WITH CHECK ({})').format(predicate) if command == 'INSERT' else
                  sql.SQL('USING ({}) WITH CHECK ({})').format(predicate, predicate) if command == 'UPDATE' else
                  sql.SQL('USING ({})').format(predicate))
        connection.execute(sql.SQL('CREATE POLICY {} ON {} FOR {} TO {} {}').format(
            sql.Identifier(_COMMAND_POLICIES[command]), relation, sql.SQL(command), runtime, clause))


def install_schema_access(connection, runtime, service, *, access, routines=(), metadata=()):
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
        INSERT INTO avatar_rls_configuration (revision,runtime_role,service_role)
        VALUES (%s,%s,%s) ON CONFLICT (singleton) DO NOTHING
    """, (_POLICY_REVISION, runtime, service))
    revision, installed_runtime, installed_service = connection.execute(
        'SELECT revision,runtime_role::text,service_role::text FROM avatar_rls_configuration'
    ).fetchone()
    if (installed_runtime, installed_service) != (runtime, service):
        raise ValueError('RLS role changes require an explicit migration')
    if revision > _POLICY_REVISION:
        raise ValueError(f'Unsupported RLS policy revision {revision}')
    catalog = _relation_catalog(connection)
    declarations = _check_inventory(catalog, access, (*metadata, 'avatar_rls_configuration'))
    for name, relation_owner, _, partition in catalog:
        if relation_owner != owner:
            raise ValueError(f'Migration role does not own {name}')
        relation = sql.Identifier(schema, name)
        _revoke_relation(connection, relation, roles)
        if partition:
            connection.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(relation))
        elif name in declarations:
            _install_policy(connection, relation, declarations[name], runtime_role, service_role)
        else:
            connection.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(relation, roles))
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

    connection.execute('UPDATE avatar_rls_configuration SET revision=%s WHERE revision<>%s',
                       (_POLICY_REVISION, _POLICY_REVISION))


def _has_data_privileges(connection, role, relation):
    return connection.execute("""
        SELECT has_any_column_privilege(%s::name,%s::text,'SELECT, INSERT, UPDATE, REFERENCES')
            OR has_table_privilege(%s::name,%s::text,'DELETE, TRUNCATE, TRIGGER')
    """, (role, relation, role, relation)).fetchone()[0]


def verify_schema_access(connection, runtime, service, *, access, metadata=()):
    row = connection.execute('SELECT revision FROM avatar_rls_configuration').fetchone()
    revision = row[0] if row else None
    if revision != _POLICY_REVISION:
        raise ValueError(f'Unexpected RLS policy revision {revision}, expected {_POLICY_REVISION}. '
                         'Run python -m avatar.runtime.schema as the migration owner.')
    catalog = _relation_catalog(connection)
    declarations = _check_inventory(catalog, access, (*metadata, 'avatar_rls_configuration'))
    policy_rows = connection.execute("""
        SELECT tablename,policyname,roles FROM pg_policies WHERE schemaname=current_schema()
    """).fetchall()
    policies = {(table, name): roles for table, name, roles in policy_rows}
    for name, _, rls, partition in catalog:
        if not partition and name not in declarations:
            continue
        if not rls:
            raise ValueError(f'Row security is not enabled on {name}')
        if partition:
            if any(_has_data_privileges(connection, role, name) for role in (runtime, service)):
                raise ValueError(f'Partition {name} must only be accessed through its parent')
            continue
        item = declarations[name]
        if not item.service_access and _has_data_privileges(connection, service, name):
            raise ValueError(f'Service role must not have access to {name}')
        expected = {_SERVICE_POLICY: [service]} if item.service_access else {}
        if item.read_condition() is not None:
            expected[_READ_POLICY] = [runtime]
        if item.write_condition() is not None:
            expected[_WRITE_POLICY] = [runtime]
        for command, condition in _commands(item):
            if condition:
                expected[_COMMAND_POLICIES[command]] = [runtime]
        if {policy: roles for (table, policy), roles in policies.items() if table == name} != expected:
            raise ValueError(f'Unexpected row policies on {name}')
