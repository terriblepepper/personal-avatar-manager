"""Extend the shared row checks for typed records stored in the system partition."""

from psycopg import sql


def extend_system_layout(connection, records, new_fields, constraint_prefix):
    existing_fields = {name for name, in connection.execute("""
        SELECT attname FROM pg_attribute WHERE attrelid='avatar_user_data'::regclass
          AND attnum>0 AND NOT attisdropped AND NOT attnotnull AND attgenerated=''
    """)}
    parent_shape, = connection.execute("""
        SELECT pg_get_expr(conbin,conrelid) FROM pg_constraint
        WHERE conrelid='avatar_user_data'::regclass AND conname='avatar_user_record_shape'
    """).fetchone()
    check_name, system_shape = connection.execute("""
        SELECT conname,pg_get_expr(conbin,conrelid) FROM pg_constraint
        WHERE conrelid='avatar_system_records'::regclass AND contype='c' AND coninhcount=0
          AND pg_get_expr(conbin,conrelid) LIKE '%%audit_events%%'
    """).fetchone()
    additions = ','.join(f'ADD COLUMN {name} {kind}' for name, kind in new_fields.items())
    kinds = ','.join(map(repr, records))
    guards = []
    for table, (allowed, required, constraints) in records.items():
        omitted = sorted((existing_fields | new_fields.keys()) - allowed)
        checks = [f'{column} IS NOT NULL' for column in sorted(required)]
        checks += ['num_nonnulls(' + ','.join(omitted[i:i+100]) + ')=0' for i in range(0,len(omitted),100)]
        guards.append(f"(user_id='' AND id<0 AND record_kind='{table}' AND "
                      "profile_modified_at='' AND tool_events='[]' AND used_skills='[]' AND task_event='{}' AND "
                      + ' AND '.join((*checks, *constraints)) + ')')
    connection.execute(f"""
        ALTER TABLE avatar_user_data {additions},
            DROP CONSTRAINT avatar_user_record_shape,
            ADD CONSTRAINT avatar_user_record_shape CHECK (({parent_shape}) OR {' OR '.join(guards)}),
            ADD CONSTRAINT {constraint_prefix}_field_scope CHECK
                (record_kind IN ({kinds}) OR num_nonnulls({','.join(new_fields)})=0)
    """)

    connection.execute(sql.SQL("""
        ALTER TABLE avatar_system_records DROP CONSTRAINT {},
        ADD CONSTRAINT avatar_system_records_kinds CHECK (({}) OR record_kind IN ({}))
    """).format(sql.Identifier(check_name),sql.SQL(system_shape),sql.SQL(kinds)))
