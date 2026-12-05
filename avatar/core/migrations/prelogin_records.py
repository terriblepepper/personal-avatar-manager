"""Preserve authentication state in the restricted system partition."""

from avatar.core.migrations.system_layout import extend_system_layout
from avatar.core.schema.performance import first_migration


MIGRATION = 'system-prelogin-records-v1'
LIMIT_FIELDS = (('attempts','attempts','bigint',True), ('reset_at','expires','double precision',True))
RECORDS = {
    'login_limits': ('login', (('key','key','text',True), *LIMIT_FIELDS)),
    'recovery_limits': ('recovery', (('key','key','text',True), *LIMIT_FIELDS)),
    'oidc_login_states': ('oidc', (
        ('state_hash','key','text',True), ('browser_hash','browser_hash','text',True),
        ('verifier','verifier','text',True), ('nonce','nonce','text',True),
        ('person_type','person_type','text',True), ('return_to','return_to','text',True),
        ('platform_token','platform_token','text',False), ('expires','expires','double precision',True),
    )),
}


def migrate_prelogin_records(connection):
    if not first_migration(connection, MIGRATION):
        return
    connection.execute('LOCK TABLE avatar_user_data,login_limits,recovery_limits,oidc_login_states IN ACCESS EXCLUSIVE MODE')
    new_fields = {f'system_{prefix}_{field}': kind for prefix, definition in RECORDS.values()
                  for _, field, kind, _ in definition}
    fields = {
        table: ({f'system_{prefix}_{field}' for _, field, _, _ in definition},
                {f'system_{prefix}_{field}' for _, field, _, required in definition if required}, ())
        for table, (prefix, definition) in RECORDS.items()
    }
    extend_system_layout(connection, fields, new_fields, 'avatar_prelogin')
    for table, (prefix, definition) in RECORDS.items():
        columns = ','.join(name for name, *_ in definition)
        fields = ','.join(f'system_{prefix}_{field}' for _, field, *_ in definition)
        previous = f'SELECT {columns} FROM {table}'
        copied = f"SELECT {fields} FROM avatar_system_records WHERE user_id='' AND record_kind='{table}'"
        connection.execute(f"""
            INSERT INTO avatar_system_records(id,user_id,record_kind,{fields})
            SELECT nextval('avatar_user_record_id_seq'),'','{table}',{columns} FROM {table}
        """)
        if connection.execute(f"SELECT EXISTS(({previous} EXCEPT ALL {copied}) UNION ALL ({copied} EXCEPT ALL {previous}))").fetchone()[0]:
            raise RuntimeError(f'Authentication state copy did not match {table}')
        projection = ','.join(f'system_{prefix}_{field} AS {name}' for name, field, *_ in definition)
        connection.execute(f"""
            CREATE UNIQUE INDEX avatar_system_{prefix}_key ON avatar_system_records(system_{prefix}_key);
            CREATE INDEX avatar_system_{prefix}_expires ON avatar_system_records(system_{prefix}_expires)
                WHERE record_kind='{table}';
            DROP TABLE {table};
            CREATE VIEW avatar_system_write_{table} WITH (security_invoker=true) AS
                SELECT {projection},id AS storage_id,record_kind,user_id
                FROM avatar_system_records WHERE user_id='' AND record_kind='{table}' WITH LOCAL CHECK OPTION;
            ALTER VIEW avatar_system_write_{table} ALTER COLUMN storage_id SET DEFAULT nextval('avatar_user_record_id_seq');
            ALTER VIEW avatar_system_write_{table} ALTER COLUMN record_kind SET DEFAULT '{table}';
            ALTER VIEW avatar_system_write_{table} ALTER COLUMN user_id SET DEFAULT '';
            CREATE VIEW {table} WITH (security_invoker=true) AS
                SELECT {columns} FROM avatar_system_write_{table}
        """)
