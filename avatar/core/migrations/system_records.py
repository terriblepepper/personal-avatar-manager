"""Consolidate platform configuration and service ledgers without changing their SQL interfaces."""

from hashlib import sha256

from psycopg import sql

from avatar.core.migrations.business_record_types import RELATION_DDL
from avatar.core.migrations.business_records import _describe, _expression
from avatar.core.migrations.system_layout import extend_system_layout
from avatar.core.postgres_helpers import install_model_sources
from avatar.core.schema.performance import first_migration


PUBLIC = {
    'settings': 'config', 'platform_model_defaults': 'default_model',
    'soul_question_categories': 'question_category', 'soul_questions': 'question',
}
LEDGER = {
    'avatar_dispatch_events': 'dispatch', 'ops_metric_minutes': 'ops',
    'protocol_message_versions': 'protocol_version',
    'system_management_tasks': 'system_task', 'system_management_receipts': 'system_receipt',
    'system_management_continuations': 'system_continue',
}
WRITE_PREFIX = 'avatar_system_write_'


def system_relation_ddl(statement, tables):
    match = RELATION_DDL.match(statement)
    return bool(match and any(name in tables for name in match.groups() if name))


def _references(connection, tables):
    rows = connection.execute("""
        SELECT s.relname,t.relname,c.confdeltype,c.confupdtype,c.condeferrable,c.convalidated,
               array(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,n)
                     JOIN pg_attribute a ON (a.attrelid,a.attnum)=(s.oid,k.num) ORDER BY k.n),
               array(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY AS k(num,n)
                     JOIN pg_attribute a ON (a.attrelid,a.attnum)=(t.oid,k.num) ORDER BY k.n)
        FROM pg_constraint c JOIN pg_class s ON s.oid=c.conrelid JOIN pg_class t ON t.oid=c.confrelid
        WHERE c.contype='f' AND c.conparentid=0
          AND s.relnamespace=current_schema()::regnamespace
          AND (s.relname=ANY(%s) OR t.relname=ANY(%s))
    """, (tables,tables)).fetchall()
    for source,target,on_delete,on_update,deferred,validated,left,right in rows:
        if source not in tables or target not in tables or deferred or not validated or on_delete not in ('a','c') or on_update!='a':
            raise RuntimeError(f'Unsupported system relation reference {source} to {target}')
        yield source,target,left,right,('CASCADE' if on_delete=='c' else 'NO ACTION')


def _views(connection, relation, fields):
    table = relation.name
    view = WRITE_PREFIX + table
    projection = ','.join(f'{field} AS "{name}"' for name,field in fields.items())
    output = ','.join(f'"{name}"' for name in fields)
    options = 'security_barrier=true' if table in PUBLIC else 'security_invoker=true'
    row_version = ',xmin' if table == 'platform_model_defaults' else ''
    connection.execute(f"""
        CREATE VIEW {view} WITH ({options}) AS
            SELECT {projection},id AS storage_id,record_kind,user_id{row_version}
            FROM avatar_system_records WHERE user_id='' AND record_kind='{table}' WITH LOCAL CHECK OPTION;
        ALTER VIEW {view} ALTER COLUMN storage_id SET DEFAULT nextval('avatar_user_record_id_seq');
        ALTER VIEW {view} ALTER COLUMN record_kind SET DEFAULT '{table}';
        ALTER VIEW {view} ALTER COLUMN user_id SET DEFAULT '';
        CREATE VIEW {table} WITH ({options}) AS SELECT {output} FROM {view}
    """)
    for name, _, _, default, _ in relation.fields:
        if default is not None:
            connection.execute(sql.SQL('ALTER VIEW {} ALTER COLUMN {} SET DEFAULT {}').format(
                sql.Identifier(view),sql.Identifier(name),sql.SQL(default)))


def _migrate(connection, prefixes, migration, scope):
    if not first_migration(connection, migration):
        return
    names = list(prefixes)
    connection.execute(sql.SQL('LOCK TABLE avatar_user_data,{} IN ACCESS EXCLUSIVE MODE').format(
        sql.SQL(',').join(map(sql.Identifier,names))))
    relations = [_describe(connection, table) for table in names]
    references = list(_references(connection,names))
    layouts, fields, mapped = {}, {}, {}
    for relation in relations:
        table = relation.name
        if relation.triggers or any(identity for *_,identity in relation.fields):
            raise RuntimeError(f'Unreviewed trigger or generated identifier on {table}')
        mapping = {name: f'system_{prefixes[table]}__{name}' for name, *_ in relation.fields}
        mapped[table] = mapping
        fields.update({mapping[name]:kind for name, kind, *_ in relation.fields})
        layouts[table] = (set(mapping.values()), {mapping[name] for name,_,required,*_ in relation.fields if required},
                          tuple('(' + _expression(check,mapping) + ')' for check in relation.checks))
    extend_system_layout(connection,layouts,fields,scope)
    for relation in relations:
        table = relation.name
        mapping = mapped[table]
        cols, fields = ','.join(f'"{name}"' for name in mapping), ','.join(mapping.values())
        previous = f'SELECT {cols} FROM {table}'
        copied = f"SELECT {fields} FROM avatar_system_records WHERE user_id='' AND record_kind='{table}'"
        connection.execute(f"""INSERT INTO avatar_system_records(id,user_id,record_kind,{fields})
            SELECT nextval('avatar_user_record_id_seq'),'','{table}',{cols} FROM {table}""")
        if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
            raise RuntimeError(f'System record copy did not match {table}')
        for name, _, _, default, _ in relation.fields:
            if (default or '').startswith('nextval('):
                schema, sequence = connection.execute("""
                    SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE c.oid=pg_get_serial_sequence(%s,%s)::regclass
                """, (table,name)).fetchone()
                connection.execute(sql.SQL('ALTER SEQUENCE {} OWNED BY NONE').format(sql.Identifier(schema,sequence)))
        for index_name, unique, method, expressions, predicate in relation.indexes:
            kind = 'UNIQUE ' if unique else ''
            index = 'avatar_sys_' + sha256(index_name.encode()).hexdigest()[:16]
            keys = ','.join(_expression(expression,mapping) for expression in expressions)
            where = f" WHERE record_kind='{table}'" if not unique or predicate else ''
            if predicate:
                where += ' AND (' + _expression(predicate,mapping) + ')'
            connection.execute(f'CREATE {kind}INDEX {index} ON avatar_system_records USING {method} ({keys}){where}')
    for source,target,left,right,on_delete in references:
        from_columns = ','.join(mapped[source][field] for field in left)
        to_columns = ','.join(mapped[target][field] for field in right)
        connection.execute(f"""ALTER TABLE avatar_system_records ADD FOREIGN KEY ({from_columns})
            REFERENCES avatar_system_records({to_columns}) ON DELETE {on_delete}""")
    if 'platform_model_defaults' in prefixes:
        connection.execute('DROP VIEW avatar_model_sources')
    connection.execute(sql.SQL('DROP TABLE {}').format(sql.SQL(',').join(map(sql.Identifier,names))))
    for relation in relations:
        _views(connection, relation, mapped[relation.name])
    if 'platform_model_defaults' in prefixes:
        install_model_sources(connection, system_records=True)


def migrate_system_configuration(connection):
    _migrate(connection, PUBLIC, 'system-configuration-records-v1','avatar_system_config')


def migrate_system_ledger(connection):
    _migrate(connection, LEDGER, 'system-ledger-records-v1','avatar_system_ledger')
