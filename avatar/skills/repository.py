"""Owner-scoped reads of skill history."""
from avatar.contracts.db import StatementSpec


_LIST = StatementSpec('skill_list', """SELECT id,name,description,manifest,enabled,created_at,updated_at
    FROM agent_skills WHERE user_id=%s ORDER BY created_at,id""")
_GET = StatementSpec('skill_get', 'SELECT * FROM agent_skills WHERE user_id=%s AND id=%s')
_REVISION = StatementSpec('skill_collection_revision', 'SELECT updated_at FROM agent_skill_collections WHERE user_id=%s')


def list_skills(db, user_id):
    return db.query_all(_LIST, (user_id,))


def get_skill(db, user_id, skill_id):
    return db.query_one(_GET, (user_id, skill_id))


def collection_revision(db, user_id):
    return db.query_one(_REVISION, (user_id,))

def collection_revisions(db, owners):
    statement = StatementSpec('skill_collection_revisions', """
        SELECT user_id,updated_at FROM agent_skill_collections WHERE user_id=ANY(%s::text[])
    """)
    return {row['user_id']: row['updated_at'] for row in db.query_all(statement, (owners,))}
