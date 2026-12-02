"""Route message storage to one account's physical PostgreSQL table."""

import re
from datetime import datetime, timezone
from hashlib import sha256

from psycopg import sql


_TABLE_NAME = re.compile(r'chat_messages_u_[0-9a-f]{24}')


def table_name_for(user_id):
    return 'chat_messages_u_' + sha256(user_id.encode('utf-8')).hexdigest()[:24]


def validate_table_name(name):
    if not _TABLE_NAME.fullmatch(name):
        raise ValueError('Invalid chat message table name')
    return name


def table_identifier(name):
    return sql.Identifier(validate_table_name(name))


def _registered_table(user_id, name):
    if validate_table_name(name) != table_name_for(user_id):
        raise RuntimeError('Chat message table registry does not match its owner')
    return name


def existing_user_table(db, user_id):
    raw = getattr(db, 'raw', db)
    row = raw.execute('SELECT table_name FROM chat_message_tables WHERE user_id=%s', (user_id,)).fetchone()
    return _registered_table(user_id, row[0]) if row else None


def ensure_user_table(db, user_id):
    if (name := existing_user_table(db, user_id)) is not None:
        return name

    raw = getattr(db, 'raw', db)
    owner = raw.execute('SELECT current_schema() FROM users WHERE id=%s FOR UPDATE', (user_id,)).fetchone()
    if not owner:
        raise ValueError('Chat message table requires an existing account')
    if (name := existing_user_table(db, user_id)) is not None:
        return name

    schema = owner[0]
    name = table_name_for(user_id)
    table = sql.Identifier(schema, name)
    sequence = sql.Identifier(schema, 'chat_messages_id_seq').as_string(raw)
    raw.execute(sql.SQL("""CREATE TABLE {} (
        id BIGINT PRIMARY KEY DEFAULT nextval({}::regclass),
        user_id TEXT NOT NULL CHECK (user_id = {}),
        channel TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,
        profile_modified_at TEXT NOT NULL DEFAULT '', conversation_id TEXT, responder_aic TEXT, responder_name TEXT,
        tool_events TEXT NOT NULL DEFAULT '[]', used_skills TEXT NOT NULL DEFAULT '[]', task_event TEXT NOT NULL DEFAULT '{{}}'
    )""").format(table, sql.Literal(sequence), sql.Literal(user_id)))
    for suffix, keys in (
        ('_conversation_profile', '(conversation_id,profile_modified_at,id)'),
        ('_conversation', '(conversation_id,id)'),
        ('_responder', '(responder_aic) WHERE responder_aic IS NOT NULL'),
    ):
        raw.execute(sql.SQL('CREATE INDEX {} ON {} {}').format(
            sql.Identifier(name + suffix), table, sql.SQL(keys)))
    raw.execute(sql.SQL("""CREATE TRIGGER user_chat_message_conversation
        BEFORE INSERT OR UPDATE OF conversation_id, id ON {} FOR EACH ROW EXECUTE FUNCTION {}()
    """).format(table, sql.Identifier(schema, 'avatar_trigger_user_chat_message_conversation')))
    raw.execute(sql.SQL("""CREATE TRIGGER user_chat_message_delete
        AFTER DELETE ON {} FOR EACH ROW EXECUTE FUNCTION {}()
    """).format(table, sql.Identifier(schema, 'avatar_trigger_user_chat_message_delete')))
    raw.execute('INSERT INTO chat_message_tables(user_id,table_name,created_at) VALUES (%s,%s,%s)',
                (user_id, name, datetime.now(timezone.utc).isoformat()))
    return name


def drop_user_table(db, user_id):
    raw = getattr(db, 'raw', db)
    owner = raw.execute('SELECT current_schema() FROM users WHERE id=%s FOR UPDATE', (user_id,)).fetchone()
    if not owner or not (name := existing_user_table(db, user_id)):
        return
    table = sql.Identifier(owner[0], name)
    raw.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(table))
    if raw.execute(sql.SQL('SELECT 1 FROM {} LIMIT 1').format(table)).fetchone():
        raise RuntimeError('Cannot drop a chat message table that contains messages')
    raw.execute('DELETE FROM chat_message_tables WHERE user_id=%s', (user_id,))
    raw.execute(sql.SQL('DROP TABLE {}').format(table))


def all_user_tables(db):
    raw = getattr(db, 'raw', db)
    return [(user_id, _registered_table(user_id, name)) for user_id, name in
            raw.execute('SELECT user_id,table_name FROM chat_message_tables ORDER BY user_id')]


def message_query(db, table, query, params=()):
    return db.execute(query.replace('{messages}', table_identifier(table).as_string()), params)


def insert_message(db, user_id, **fields):
    table = ensure_user_table(db, user_id)
    columns = sql.SQL(',').join(map(sql.Identifier, ('user_id', *fields))).as_string()
    placeholders = ','.join('?' for _ in range(len(fields) + 1))
    return message_query(db, table, f'INSERT INTO {{messages}} ({columns}) VALUES ({placeholders}) RETURNING id',
                         (user_id, *fields.values())).fetchone()[0]
