"""Bounded model projection reads for authorized administrator detail pages."""
from avatar.contracts.db import StatementSpec


_ADMIN_MODELS = StatementSpec('models.admin_llm_configs', """SELECT user_id,config AS model_config
    FROM account_model_settings WHERE kind='llm' AND is_complete AND user_id=ANY(%s::text[])""")
_ADMIN_CAPABILITIES = StatementSpec('models.admin_capabilities', """SELECT c.user_id,c.value FROM model_artifact_cache c
    JOIN unnest(%s::text[],%s::text[],%s::text[]) k(user_id,signature,digest)
      USING(user_id,signature,digest) WHERE c.kind='capabilities'""")


def administrative_llm_configs(db, owners):
    return db.query_all(_ADMIN_MODELS, (owners,))


def administrative_capabilities(db, keys):
    return db.query_all(_ADMIN_CAPABILITIES, tuple(map(list, zip(*keys)))) if keys else []
