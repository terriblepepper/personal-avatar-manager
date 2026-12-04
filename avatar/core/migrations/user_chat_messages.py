"""Move legacy chat history into each owner’s physical table in the schema upgrade."""
from psycopg import sql

from avatar.core.chat_messages import all_user_tables, ensure_user_table
from avatar.core.schema.collaboration import MESSAGE_REFERENCE_INDEXES


MIGRATION = 'user-chat-message-tables-v1'
COLUMNS = (
    'id', 'user_id', 'channel', 'role', 'content', 'created_at', 'profile_modified_at',
    'conversation_id', 'responder_aic', 'responder_name', 'tool_events', 'used_skills', 'task_event',
)
INVALID_REFERENCES = sql.SQL("""SELECT 'chat_file_usages' FROM chat_file_usages u
    LEFT JOIN chat_files f ON f.id=u.file_id
    LEFT JOIN {source} m ON m.id=u.message_id
    LEFT JOIN chat_conversations c ON c.id=m.conversation_id
    WHERE m.id IS NULL OR f.id IS NULL OR m.user_id<>f.user_id OR m.role<>'user' OR c.id IS NULL
        OR (f.conversation_id IS DISTINCT FROM c.id AND f.conversation_id IS DISTINCT FROM c.parent_id)
    UNION ALL
    SELECT 'chat_files' FROM chat_files f
    LEFT JOIN {source} m ON m.id=f.generated_message_id
    LEFT JOIN chat_conversations c ON c.id=m.conversation_id
    WHERE f.generated_message_id IS NOT NULL AND (
        m.id IS NULL OR m.user_id<>f.user_id OR m.role<>'assistant' OR c.id IS NULL
        OR (f.conversation_id IS DISTINCT FROM c.id AND f.conversation_id IS DISTINCT FROM c.parent_id))
    UNION ALL
    SELECT 'chat_message_materials' FROM chat_message_materials l
    LEFT JOIN attachments a ON a.id=l.attachment_id
    LEFT JOIN {source} m ON m.id=l.message_id
    WHERE m.id IS NULL OR a.user_id IS DISTINCT FROM m.user_id
    UNION ALL
    SELECT 'agent_intents' FROM agent_intents i LEFT JOIN {source} m ON m.id=i.message_id
    WHERE i.message_id IS NOT NULL AND m.user_id IS DISTINCT FROM i.user_id
    UNION ALL
    SELECT 'agent_task_memories' FROM agent_task_memories t LEFT JOIN {source} m ON m.id=t.source_message_id
    WHERE t.source_message_id IS NOT NULL AND m.user_id IS DISTINCT FROM t.user_id
    LIMIT 1""")


def _validate_legacy(connection, source, source_oid):
    columns = connection.execute("""SELECT attname FROM pg_attribute
        WHERE attrelid=%s AND attnum>0 AND NOT attisdropped""", (source_oid,))
    if {name for (name,) in columns} != set(COLUMNS):
        raise RuntimeError('旧消息表字段与预期不一致，停止迁移以保留原数据')
    connection.execute(sql.SQL("""UPDATE {} m SET user_id=c.user_id FROM chat_conversations c
        WHERE m.user_id IS NULL AND m.conversation_id=c.id""").format(source))
    invalid = connection.execute(sql.SQL("""SELECT 1 FROM {} m LEFT JOIN users u ON u.id=m.user_id
        LEFT JOIN chat_conversations c ON c.id=m.conversation_id AND c.user_id=m.user_id
        WHERE u.id IS NULL OR (m.conversation_id IS NOT NULL AND c.id IS NULL) LIMIT 1""").format(source))
    if invalid.fetchone():
        raise RuntimeError('旧消息存在缺失或不匹配的归属，停止迁移以保留原数据')
    invalid_reference = connection.execute(INVALID_REFERENCES.format(source=source)).fetchone()
    if invalid_reference:
        raise RuntimeError(f'旧消息引用缺失或不匹配（{invalid_reference[0]}），停止迁移以保留原数据')


def _copy_legacy(connection, schema, source):
    columns = sql.SQL(',').join(map(sql.Identifier, COLUMNS))
    expected = {
        owner: (count, earliest, latest)
        for owner, count, earliest, latest in connection.execute(
            sql.SQL('SELECT user_id,count(*),min(id),max(id) FROM {} GROUP BY user_id').format(source))
    }
    copied = 0
    for owner, name in all_user_tables(connection):
        target = sql.Identifier(schema, name)
        if owner in expected:
            connection.execute(sql.SQL('INSERT INTO {} ({}) SELECT {} FROM {} WHERE user_id=%s')
                               .format(target, columns, columns, source), (owner,))
        stats = connection.execute(sql.SQL('SELECT count(*),min(id),max(id) FROM {} WHERE id>0').format(target)).fetchone()
        if stats != expected.get(owner, (0, None, None)):
            raise RuntimeError('单用户消息迁移校验失败，停止迁移以保留原数据')
        copied += stats[0]
    count, highest = connection.execute(sql.SQL('SELECT count(*),max(id) FROM {}').format(source)).fetchone()
    if copied != count:
        raise RuntimeError('消息迁移总行数校验失败，停止迁移以保留原数据')
    return highest


def migrate_user_chat_messages(connection):
    if connection.execute('SELECT 1 FROM data_migrations WHERE name=%s', (MIGRATION,)).fetchone():
        return
    schema, source_oid = connection.execute("""SELECT current_schema(),
        to_regclass(format('%I.chat_messages',current_schema()))::oid""").fetchone()
    source = sql.Identifier(schema, 'chat_messages')
    sequence = sql.Identifier(schema, 'chat_messages_id_seq')
    if source_oid is not None:
        connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(source))
        _validate_legacy(connection, source, source_oid)
    connection.execute(sql.SQL('ALTER SEQUENCE {} OWNED BY NONE').format(sequence))
    for (owner,) in connection.execute('SELECT id FROM users ORDER BY id').fetchall():
        ensure_user_table(connection, owner)

    highest = None
    if source_oid is not None:
        highest = _copy_legacy(connection, schema, source)
        constraints = connection.execute("""SELECT n.nspname,t.relname,c.conname FROM pg_constraint c
            JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace
            WHERE c.contype='f' AND c.confrelid=%s ORDER BY 1,2,3""", (source_oid,)).fetchall()
        for namespace, table, constraint in constraints:
            connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}')
                               .format(sql.Identifier(namespace, table), sql.Identifier(constraint)))
        connection.execute(sql.SQL('DROP TABLE {}').format(source))
    for statement in MESSAGE_REFERENCE_INDEXES:
        connection.execute(statement)
    if highest is not None:
        last_value = connection.execute(sql.SQL('SELECT last_value FROM {}').format(sequence)).fetchone()[0]
        if highest >= last_value:
            # RESTART is transactional. Consume the highest legacy ID, even if it exhausts the sequence.
            connection.execute(sql.SQL('ALTER SEQUENCE {} RESTART WITH {}').format(sequence, sql.Literal(highest)))
            connection.execute('SELECT nextval(%s::regclass)', (sequence.as_string(connection),))
    connection.execute('INSERT INTO data_migrations(name,applied_at) VALUES(%s,CURRENT_TIMESTAMP::text)', (MIGRATION,))
