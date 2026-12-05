"""Copy and validate the remaining business relations in the account partitions."""

from dataclasses import dataclass
import re

from psycopg import sql

from avatar.core.migrations import business_record_types as business
from avatar.core.migrations.auth_record_types import IDENTITY_INDEX
from avatar.core.migrations.user_data import KEY_TABLE, PARENT, _shape_constraint
from avatar.core.schema.performance import first_migration


@dataclass(frozen=True)
class Relation:
    name: str
    fields: tuple
    checks: tuple
    indexes: tuple
    triggers: tuple

    @property
    def names(self):
        return {name: business.column(self.name, name) for name, *_ in self.fields}


def business_records_migrated(connection):
    return (connection.execute("SELECT to_regclass('data_migrations')").fetchone()[0] is not None
            and connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (business.MIGRATION,)).fetchone()
            is not None)


def _describe(connection, table):
    fields = connection.execute("""
        SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
               pg_get_expr(d.adbin,d.adrelid),a.attidentity
        FROM pg_attribute a LEFT JOIN pg_attrdef d ON (d.adrelid,d.adnum)=(a.attrelid,a.attnum)
        WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum
    """, (table,)).fetchall()
    checks = connection.execute("""SELECT pg_get_expr(conbin,conrelid) FROM pg_constraint
        WHERE conrelid=%s::regclass AND contype='c' ORDER BY conname""", (table,)).fetchall()
    indexes = connection.execute("""SELECT c.relname,i.indisunique,am.amname,
           ARRAY(SELECT pg_get_indexdef(i.indexrelid,n,true)
                 FROM generate_series(1,i.indnkeyatts) n),pg_get_expr(i.indpred,i.indrelid)
        FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
        WHERE i.indrelid=%s::regclass AND i.indisvalid ORDER BY c.relname""", (table,)).fetchall()
    triggers = connection.execute("""SELECT t.tgname,pg_get_triggerdef(t.oid),p.prosrc,p.prosecdef
        FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE t.tgrelid=%s::regclass AND NOT t.tgisinternal AND t.tgname NOT LIKE 'avatar_dispatch_%%'
        ORDER BY t.tgname""", (table,)).fetchall()
    if not fields:
        raise ValueError(f'Legacy relation {table} is missing')
    return Relation(table, tuple(fields), tuple(check for check, in checks), tuple(indexes), tuple(triggers))


# Rewrite trusted catalog expressions, leaving literals and type names alone.
SQL_TOKEN = re.compile(r"""'(?:''|[^'])*'|"(?:""|[^"])*"|[a-zA-Z_][a-zA-Z_0-9]*""")
ROW_FIELD = re.compile(r'\b(NEW|OLD)\.(\w+)', re.I)


def _expression(expression, names):
    return SQL_TOKEN.sub(lambda m: names.get(m[0].strip('"'), m[0]), expression)


def _row_fields(expression, names):
    return ROW_FIELD.sub(lambda m: f'{m[1]}.{names.get(m[2],m[2])}', expression)


def _sequence_defaults(connection, relations):
    defaults = {}
    for relation in relations:
        for name, _, _, default, identity in relation.fields:
            if not identity and not (default or '').startswith("nextval("):
                continue
            seq = connection.execute('SELECT pg_get_serial_sequence(%s,%s)',(relation.name,name)).fetchone()[0]
            if seq is None:
                raise ValueError(f'Missing business sequence for {relation.name}.{name}')
            position = sql.Identifier(*connection.execute("""SELECT n.nspname,c.relname FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid=%s::regclass""",(seq,)).fetchone())
            last, called = connection.execute(sql.SQL('SELECT last_value,is_called FROM {}').format(position)).fetchone()
            new = 'avatar_' + relation.names[name] + '_seq'
            start, increment, minimum, maximum, cache, cycle = connection.execute('''
                SELECT seqstart,seqincrement,seqmin,seqmax,seqcache,seqcycle FROM pg_sequence
                WHERE seqrelid=%s::regclass
            ''',(seq,)).fetchone()
            connection.execute(sql.SQL('''CREATE SEQUENCE {} AS bigint START WITH {} INCREMENT BY {}
                MINVALUE {} MAXVALUE {} CACHE {} {}''').format(sql.Identifier(new),sql.Literal(start),
                sql.Literal(increment),sql.Literal(minimum),sql.Literal(maximum),sql.Literal(cache),
                sql.SQL('CYCLE' if cycle else 'NO CYCLE')))
            connection.execute('SELECT setval(%s::regclass,%s,%s)',(new,last,called))
            defaults[relation.name,name] = f"nextval('{new}'::regclass)"
    return defaults


def _layout(relations):
    fields, records, optional = {}, {}, set()
    for relation in relations:
        names = relation.names
        output = []
        for name, kind, required, *_ in relation.fields:
            field = names[name]
            if field == 'user_id':
                continue
            fields[field] = kind
            output.append(field)
            if not required:
                optional.add(field)
        rule = ' AND '.join(f'({_expression(check,names)})' for check in relation.checks)
        records[relation.name] = None, ' '.join(output), {}, rule
    return fields, records, optional


def _references(connection):
    return connection.execute("""
        SELECT src.relname,c.conname,dst.relname,c.confdeltype,c.confupdtype,
           ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY f(num,ord)
                 JOIN pg_attribute a ON (a.attrelid,a.attnum)=(c.conrelid,f.num) ORDER BY f.ord),
           ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY f(num,ord)
                 JOIN pg_attribute a ON (a.attrelid,a.attnum)=(c.confrelid,f.num) ORDER BY f.ord)
        FROM pg_constraint c JOIN pg_class src ON src.oid=c.conrelid JOIN pg_class dst ON dst.oid=c.confrelid
        WHERE c.contype='f' AND c.conparentid=0 AND src.relnamespace=current_schema()::regnamespace
          AND (src.relname=ANY(%s) OR dst.relname=ANY(%s))
        ORDER BY src.relname,c.conname
    """, (list(business.TABLES),list(business.TABLES))).fetchall()


def _plan_references(references):
    encoded, keys, changes = {}, {}, []
    for source, name, target, on_delete, on_update, left, right in references:
        if (source not in business.TABLES and source != PARENT) or on_update != 'a':
            raise ValueError(f'Unsupported business reference {source}.{name}')
        derived = business.DERIVED_OWNERS.get(source)
        owner_scoped = (right[0]=='user_id' or target=='file_rag_documents'
                        or (derived is not None and derived==(target,left[-1])))
        terms = [business.column(source,k) if source in business.TABLES else k for k in left]
        key = terms[-1]
        if target == IDENTITY_INDEX:
            if terms == ['user_id']:
                continue
            fk = f'FOREIGN KEY({key}) REFERENCES {IDENTITY_INDEX}(id)'
        else:
            if len(terms)==2 and terms[0]!='user_id':
                key = key + '_ref'
                encoded[key] = f"{terms[0]}||':'||{terms[1]}"
            prefix = business.TABLES[target][0]
            locator = 'business_key_' + prefix
            kind = 'bigint' if target=='agent_dialogue_messages' else 'text'
            keys[locator] = target,kind,owner_scoped or keys.get(locator,('',kind,False))[2]
            scope = ',user_id' if owner_scoped else ''
            fk = f'FOREIGN KEY({key}{scope}) REFERENCES {KEY_TABLE}({locator}{scope})'
        if on_delete=='c':
            fk += ' ON DELETE CASCADE'
        elif on_delete=='n':
            fk += f' ON DELETE SET NULL ({key})'
        elif on_delete!='a':
            raise ValueError(f'Unsupported delete action on {source}.{name}')
        changes.append((source,name,fk,key,on_delete))
    return encoded, keys, changes


def _install_reference_keys(connection, keys):
    # Separate nullable locators keep a deletion from scanning references to unrelated record kinds.
    columns = []
    for name,(table,kind,owner_scoped) in keys.items():
        columns.append(f"ADD COLUMN {name} {kind} GENERATED ALWAYS AS "
                       f"(CASE WHEN record_kind='{table}' THEN business_key::{kind} END) STORED")
        columns.append(f'ADD UNIQUE({name})')
        if owner_scoped:
            columns.append(f'ADD UNIQUE({name},user_id)')
    connection.execute(f"ALTER TABLE {KEY_TABLE} {','.join(columns)}")


# All keys referenced by an external relation use their old business identifier.
def _key_values():
    keys = {
        table: [(table, f'{{row}}.{business.column(table,name)}::text')]
        for table,name in (
            ('chat_conversations','id'),('chat_files','id'),('chat_generation_jobs','task_id'),
            ('agent_peer_sessions','id'),('agent_dialogues','id'),('agent_dialogue_messages','id'),
            ('attachments','id'),('rag_publications','id'))
    }
    keys['file_rag_documents'] = [('file_rag_documents',"{row}.rdoc_source||':'||{row}.rdoc_file_id")]
    keys['chat_generation_jobs'] += [
        ('chat-generation-number','{row}.cjob_queue_number::text'),
        ('chat-generation-active', "CASE WHEN {row}.cjob_state IN ('queued','running') THEN {row}.cjob_conversation_id END"),
    ]
    keys['agent_peer_sessions'].append(('peer-session-pair','jsonb_build_array({row}.psess_left_user_id,{row}.psess_right_user_id)::text'))
    keys['agent_shared_workspaces'] = [
        ('shared-workspace-scope',"{row}.pwork_scope||':'||{row}.pwork_scope_id"),
        ('shared-workspace-conversation','{row}.pwork_conversation_id'),
    ]
    return keys


def _install_keys(connection, schema):
    cases = []
    for kind, keys in _key_values().items():
        cases.append(f"WHEN '{kind}' THEN")
        for name, expr in keys:
            new, old = (expr.format(row=row) for row in ('NEW','OLD'))
            cases.append(f"""
                value := {new};
                previous := NULL;
                IF TG_OP='UPDATE' THEN previous := {old}; END IF;
                IF previous IS DISTINCT FROM value THEN
                    IF previous IS NULL THEN
                        INSERT INTO {KEY_TABLE}(record_kind,business_key,user_id,storage_id)
                            VALUES('{name}',value,NEW.user_id,NEW.id);
                    ELSIF value IS NULL THEN
                        DELETE FROM {KEY_TABLE} WHERE record_kind='{name}' AND business_key=previous AND user_id=OLD.user_id;
                    ELSE
                        UPDATE {KEY_TABLE} SET business_key=value
                        WHERE record_kind='{name}' AND business_key=previous AND user_id=OLD.user_id;
                    END IF;
                END IF;""")
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_register_business_keys() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO {{}},pg_temp AS $body$
        DECLARE value text; previous text;
        BEGIN
            CASE NEW.record_kind {''.join(cases)} ELSE NULL; END CASE;
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute('REVOKE EXECUTE ON FUNCTION avatar_register_business_keys() FROM PUBLIC')
    keys = _key_values()
    kinds = ','.join(map(repr,keys))
    updated = sorted({name for group in keys.values() for _,expr in group
                      for name in re.findall(r'\{row\}\.(\w+)',expr)})
    connection.execute(f"""CREATE TRIGGER avatar_register_business_keys AFTER INSERT OR UPDATE OF {",".join(updated)} ON {PARENT}
        FOR EACH ROW WHEN (NEW.record_kind IN ({kinds})) EXECUTE FUNCTION avatar_register_business_keys()""")


def _copy(connection, relation):
    table, names = relation.name, relation.names
    _, owner = business.TABLES[table]
    join = ''
    if owner is None:
        related, field = business.DERIVED_OWNERS[table]
        join = f' LEFT JOIN {related} parent ON parent.id=old.{field}'
        owner_sql = 'parent.user_id'
    else:
        owner_sql = 'old.' + owner
    fields = {name:field for name,field in names.items() if field!='user_id'}
    old = ','.join('old.' + sql.Identifier(name).as_string(connection) for name in fields)
    target = ','.join(('user_id', *fields.values()))
    source = f'SELECT {owner_sql},{old} FROM {table} old{join}'
    copied = f"SELECT {target} FROM {PARENT} WHERE record_kind='{table}'"
    connection.execute(f"""INSERT INTO {PARENT}(id,record_kind,{target})
        SELECT nextval('avatar_user_record_id_seq'),'{table}',old.* FROM ({source}) old""")
    if connection.execute(f'SELECT EXISTS(({source} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {source}))').fetchone()[0]:
        raise ValueError(f'Partition copy differs for {table}')


def _install_views(connection, schema, relation, defaults):
    table, names = relation.name, relation.names
    writer = business.WRITE_PREFIX + table
    projection = ','.join(f'{field} AS {sql.Identifier(name).as_string(connection)}' for name,field in names.items())
    owner = ',user_id' if 'user_id' not in names.values() else ''
    version = ',xmin' if table in business.VERSIONED else ''
    columns = sql.SQL(',').join(map(sql.Identifier,names)).as_string(connection)
    connection.execute(f"""CREATE VIEW {writer} WITH (security_invoker=true) AS
        SELECT {projection}{owner},id AS storage_id,record_kind{version} FROM {PARENT}
        WHERE record_kind='{table}' AND id<=-1000 WITH LOCAL CHECK OPTION""")
    view_defaults = {'storage_id':"nextval('avatar_user_record_id_seq')",'record_kind':repr(table)}
    for name, _, _, default, _ in relation.fields:
        value = defaults.get((table,name),default)
        if value:
            view_defaults[name] = value
    for name,value in view_defaults.items():
        connection.execute(sql.SQL('ALTER VIEW {} ALTER COLUMN {} SET DEFAULT {}')
                           .format(sql.Identifier(writer),sql.Identifier(name),sql.SQL(value)))
    connection.execute(f'CREATE VIEW {table} WITH (security_invoker=true) AS SELECT {columns} FROM {writer}')
    if table not in business.DERIVED_OWNERS:
        return
    for name,value in view_defaults.items():
        if name in names:
            connection.execute(sql.SQL('ALTER VIEW {} ALTER COLUMN {} SET DEFAULT {}')
                               .format(sql.Identifier(table),sql.Identifier(name),sql.SQL(value)))
    parent, reference = business.DERIVED_OWNERS[table]
    values = ','.join('NEW.'+sql.Identifier(name).as_string(connection) for name in names)
    # The legacy task-file callers use ON CONFLICT DO NOTHING when linking the same file again.
    conflict = 'ON CONFLICT DO NOTHING' if table=='agent_task_files' else ''
    connection.execute(sql.SQL(f"""
        CREATE FUNCTION avatar_write_{table}() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO {{}},pg_temp AS $body$
        DECLARE scope_owner text;
        BEGIN
            SELECT user_id INTO scope_owner FROM {parent} WHERE id=NEW.{reference};
            IF scope_owner IS NULL THEN
                RAISE EXCEPTION USING ERRCODE='23503',MESSAGE='Related business record is unavailable';
            END IF;
            INSERT INTO {writer}(user_id,{columns}) VALUES(scope_owner,{values})
                {conflict} RETURNING {columns} INTO NEW;
            IF FOUND THEN RETURN NEW; END IF;
            RETURN NULL;
        END $body$
    """).format(schema))
    connection.execute(f'REVOKE EXECUTE ON FUNCTION avatar_write_{table}() FROM PUBLIC')
    connection.execute(f"""CREATE TRIGGER avatar_write_{table} INSTEAD OF INSERT ON {table}
        FOR EACH ROW EXECUTE FUNCTION avatar_write_{table}()""")


def _install_indexes(connection, relation, ref_fields):
    names = relation.names
    installed = set()
    for name,unique,method,terms,predicate in relation.indexes:
        expressions = [_expression(term,names) for term in terms]
        if unique:
            # Every leaf has one owner. Keep the business key first for callers that look up global IDs.
            expressions = [field for field in expressions if field!='user_id'] + ['user_id']
        if not unique and not predicate and expressions[0] in ref_fields:
            filter_sql = f'{expressions[0]} IS NOT NULL'
            ref_fields.discard(expressions[0])
        else:
            filter_sql = f"record_kind='{relation.name}'" + (f' AND ({_expression(predicate,names)})' if predicate else '')
        signature = unique,method,tuple(expressions),filter_sql
        if signature in installed:
            continue
        installed.add(signature)
        connection.execute(sql.SQL(f"CREATE {'UNIQUE ' if unique else ''}INDEX {{}} ON {PARENT} USING {method}"
                                   f"({','.join(expressions)}) WHERE {filter_sql}").format(sql.Identifier(name)))


def _install_triggers(connection, schema, relation):
    for name, definition, source, definer in relation.triggers:
        trigger = re.fullmatch(r'CREATE TRIGGER \w+ (.+?) ON \S+ FOR EACH ROW EXECUTE FUNCTION \S+\(\)',definition)
        if not trigger:
            raise ValueError(f'Unexpected trigger shape for {relation.name}.{name}')
        operation = _expression(trigger[1],relation.names)
        body = _row_fields(source,relation.names).strip().rstrip(';')
        qualified = sql.Identifier('avatar_business_' + name)
        connection.execute(sql.SQL(f"""
            CREATE FUNCTION {{}}() RETURNS trigger LANGUAGE plpgsql
            {'SECURITY DEFINER' if definer else ''} SET search_path TO {{}},pg_temp AS $body$
            BEGIN
                IF (CASE WHEN TG_OP='DELETE' THEN OLD.record_kind ELSE NEW.record_kind END) <> '{relation.name}' THEN
                    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
                    RETURN NEW;
                END IF;
                {{}};
            END $body$
        """).format(qualified,schema,sql.SQL(body)))
        connection.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION {}() FROM PUBLIC').format(qualified))
        when = ''
        if not ('INSERT' in operation and 'DELETE' in operation):
            row = 'OLD' if 'DELETE' in operation else 'NEW'
            when = f"WHEN ({row}.record_kind='{relation.name}') "
        connection.execute(sql.SQL(f'CREATE TRIGGER {{}} {operation} ON {PARENT} FOR EACH ROW {when}EXECUTE FUNCTION {{}}()')
                           .format(sql.Identifier(name),qualified))


def migrate_business_records(connection):
    if not first_migration(connection,business.MIGRATION):
        return
    schema = sql.Identifier(connection.execute('SELECT current_schema()').fetchone()[0])
    connection.execute('LOCK TABLE ' + ','.join((PARENT,*business.TABLES)) + ' IN ACCESS EXCLUSIVE MODE')
    relations = [_describe(connection,table) for table in business.TABLES]
    defaults = _sequence_defaults(connection,relations)
    references = _references(connection)
    encoded, keys, migrated_fks = _plan_references(references)
    fields, records, optional = _layout(relations)
    added = [f'ADD COLUMN {name} {kind}' for name,kind in fields.items()]
    added.extend(f'ADD COLUMN {key} text GENERATED ALWAYS AS ({expr}) STORED' for key,expr in encoded.items())
    added.append("ADD COLUMN business_owner text GENERATED ALWAYS AS "
                 f"(CASE WHEN record_kind IN ({','.join(map(repr,business.TABLES))}) THEN user_id END) STORED")
    shape = _shape_constraint(account_records=True,identity_records=True,wire_records=True,auth_records=True,
                              aip_records=True,everos_records=True,rag_records=True,usage_records=True,
                              chat_references=True,session_skills=True,loop_records=True,submission_records=True,
                              soul_build_records=True,diagram_records=True,extra_business=(fields,records,optional))
    connection.execute(f"ALTER TABLE {PARENT} {','.join(added)}, DROP CONSTRAINT avatar_user_record_shape,"
                       f' ADD CONSTRAINT avatar_user_record_shape CHECK ({shape})')
    _install_reference_keys(connection, keys)
    _install_keys(connection,schema)
    for relation in relations:
        _copy(connection,relation)
    for source,name,*_ in references:
        connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}').format(sql.Identifier(source),sql.Identifier(name)))
    connection.execute(f'ALTER TABLE {PARENT} ADD FOREIGN KEY (business_owner) REFERENCES {IDENTITY_INDEX}(id)')
    additions = [sql.SQL('ADD CONSTRAINT {} {}').format(sql.Identifier(name),sql.SQL(fk))
                 for _,name,fk,_,_ in migrated_fks]
    connection.execute(sql.SQL(f'ALTER TABLE {PARENT} {{}}').format(sql.SQL(',').join(additions)))
    # Parent policies must be rebound to the new authorization helpers before dropping their old dependencies.
    for name, in connection.execute(f"SELECT polname FROM pg_policy WHERE polrelid='{PARENT}'::regclass"):
        connection.execute(sql.SQL(f'DROP POLICY {{}} ON {PARENT}').format(sql.Identifier(name)))
    connection.execute('DROP TABLE ' + ','.join(business.TABLES))
    ref_fields = {field for _,_,_,field,action in migrated_fks if action in ('c','n')}
    for relation in relations:
        _install_views(connection,schema,relation,defaults)
        _install_indexes(connection,relation,ref_fields)
        _install_triggers(connection,schema,relation)
    # An old partial index can already serve the reattached foreign key.
    indexed = {field for field, in connection.execute(f"""SELECT a.attname FROM pg_index i
        JOIN pg_attribute a ON (a.attrelid,a.attnum)=(i.indrelid,i.indkey[0])
        WHERE i.indrelid='{PARENT}'::regclass AND i.indisvalid AND
            (i.indpred IS NULL OR pg_get_expr(i.indpred,i.indrelid)='('||a.attname||' IS NOT NULL)')""")}
    for field in sorted(ref_fields - indexed):
        name = sql.Identifier(f'business_fk_{field}')
        col = sql.Identifier(field)
        connection.execute(sql.SQL(f'CREATE INDEX {{}} ON {PARENT}({{}}) WHERE {{}} IS NOT NULL').format(name,col,col))
    connection.execute(f'ANALYZE {PARENT}')
    connection.execute(f'ANALYZE {KEY_TABLE}')
