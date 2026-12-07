"""Persisted actor, source and file grants for a chat generation."""
from avatar.contracts.db import StatementSpec


CUTOFF = StatementSpec('generation_material_cutoff', 'SELECT CURRENT_TIMESTAMP AS cutoff')
EFFORT = StatementSpec('generation_reasoning_effort', """
    SELECT tools_config::jsonb->>'reasoning_effort' AS effort FROM chat_conversations
    WHERE user_id=%s AND id=%s
""")
VERSIONS = StatementSpec('generation_model_versions', """
    SELECT llm_job_version AS model_settings, embedding_job_version AS embedding_settings
    FROM avatar_model_fences(ARRAY[%s]::text[])
""")
_TOKEN_FENCE = """
    SELECT 1 FROM chat_generation_jobs WHERE task_id=%s AND user_id=%s AND state='running'
      AND ("authorization"::jsonb->>'claim_token') IS NOT DISTINCT FROM %s
"""
ACTIVE_CLAIM = StatementSpec('generation_active_claim', _TOKEN_FENCE)
LOCK_CLAIM = StatementSpec('generation_lock_active_claim', _TOKEN_FENCE + ' FOR UPDATE')


def material_cutoff(db):
    return db.query_one(CUTOFF)['cutoff'].isoformat()


def effort(db, owner, conversation):
    row = db.query_one(EFFORT, (owner, conversation))
    return row['effort'] if row else None


def model_versions(db, owner):
    return db.query_one(VERSIONS, (owner,)) or {}


def active_claim(db, task_id, owner, claim, *, lock=False):
    return db.query_one(LOCK_CLAIM if lock else ACTIVE_CLAIM, (task_id, owner, claim)) is not None
