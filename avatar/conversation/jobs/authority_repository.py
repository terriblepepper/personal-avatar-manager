"""Verify the durable claim on a streaming generation."""
from dataclasses import dataclass

from avatar.contracts.db import StatementSpec
from avatar.contracts.ports import RunConflict


RUNNING_GENERATION = StatementSpec('run_generation_current_claim', """
    SELECT 1 FROM chat_generation_jobs j
    WHERE j.task_id=%s AND j.user_id=%s AND j.state='running' AND avatar_account_status(j.user_id)='active'
      AND (j."authorization"::jsonb->>'claim_token') IS NOT DISTINCT FROM %s
""")


@dataclass(frozen=True, slots=True)
class GenerationAuthority:
    task_id: str
    user_id: str
    claim_token: str | None

    def verify(self, session):
        if not session.query_one(RUNNING_GENERATION, (self.task_id, self.user_id, self.claim_token)):
            raise RunConflict('原请求已结束，未继续执行或保存回答')
