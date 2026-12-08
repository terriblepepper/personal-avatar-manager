"""Verify effective relation and routine grants made by the schema installer."""


def verify_relation_grants(connection, roles, expected):
    rows = connection.execute("""
        WITH principals AS (SELECT unnest(%s::name[]) AS role),
        relations AS (
            SELECT oid,relname FROM pg_class
            WHERE relnamespace=current_schema()::regnamespace AND relkind IN ('r','p')
        ), permits AS (
            SELECT r.*,p.role,ARRAY(
                SELECT verb FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) v(verb)
                WHERE has_table_privilege(p.role,r.oid,verb)
            ) AS allowed
            FROM relations r CROSS JOIN principals p
        )
        SELECT relname,role,allowed,ARRAY(
            SELECT ARRAY[verb,a.attname::text]
            FROM pg_attribute a
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) v(verb)
            WHERE a.attrelid=p.oid AND a.attnum>0 AND NOT a.attisdropped
                AND NOT verb=ANY(p.allowed) AND has_column_privilege(p.role,p.oid,a.attnum,verb)
        ), EXISTS (
            SELECT FROM unnest(allowed) v(verb)
            WHERE has_table_privilege(p.role,p.oid,verb || ' WITH GRANT OPTION')
        ) OR EXISTS (
            SELECT FROM pg_attribute a
            CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) v(verb)
            WHERE a.attrelid=p.oid AND a.attnum>0 AND NOT a.attisdropped
                AND has_column_privilege(p.role,p.oid,a.attnum,verb || ' WITH GRANT OPTION')
        )
        FROM permits p
    """, (roles,)).fetchall()
    for relation, role, tables, columns, grantable in rows:
        declared = expected[relation, role]
        if set(tables) != {verb for verb, fields in declared.items() if not fields} or grantable:
            raise ValueError(f'Unexpected table privileges on {relation} for {role}')
        if {tuple(item) for item in columns} != {(verb, field) for verb, fields in declared.items() for field in fields}:
            raise ValueError(f'Unexpected column privileges on {relation} for {role}')

    if connection.execute("""
        SELECT EXISTS(
            SELECT FROM unnest(%s::name[]) p(role)
            WHERE NOT has_schema_privilege(role,current_schema(),'USAGE')
                OR has_schema_privilege(role,current_schema(),'CREATE')
                OR has_schema_privilege(role,current_schema(),'USAGE WITH GRANT OPTION')
        )
    """, (roles,)).fetchone()[0]:
        raise ValueError('Unexpected application schema privileges')


def verify_routine_grants(connection, roles, routines):
    signatures = [routine.signature for routine in routines]
    resolved = connection.execute(
        'SELECT signature,signature::regprocedure::oid FROM unnest(%s::text[]) AS entries(signature)',
        (signatures,),
    ).fetchall()
    by_signature = dict(resolved)
    expected = {by_signature[routine.signature]: (routine.runtime, routine.service) for routine in routines}
    rows = connection.execute("""
        SELECT p.oid,p.oid::regprocedure::text,pg_get_functiondef(p.oid),
            has_function_privilege(%s::name,p.oid,'EXECUTE'),
            has_function_privilege(%s::name,p.oid,'EXECUTE'),
            has_function_privilege(%s::name,p.oid,'EXECUTE WITH GRANT OPTION')
                OR has_function_privilege(%s::name,p.oid,'EXECUTE WITH GRANT OPTION')
        FROM pg_proc p WHERE p.pronamespace=current_schema()::regnamespace AND p.prokind IN ('f','p')
        ORDER BY p.oid::regprocedure::text
    """, (*roles, *roles)).fetchall()
    for oid, name, _, runtime, service, grantable in rows:
        if grantable or (runtime, service) != expected.get(oid, (False, False)):
            raise ValueError(f'Unexpected routine privileges on {name}')
    if not expected.keys() <= {row[0] for row in rows}:
        raise ValueError('Declared routine outside the application schema')
    return [(name, definition) for _, name, definition, *_ in rows]
