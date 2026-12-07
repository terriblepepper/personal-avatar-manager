"""Read-only conversation skill status for authenticated owners."""
from fastapi import HTTPException

from avatar.contracts.db import AccountScope
from avatar.conversation.tools import repository


class SessionSkills:
    def __init__(self, database):
        self.database = database

    def owned(self,db,user_id,conversation_id):
        row = repository.owned(db, user_id, conversation_id)
        if not row:raise HTTPException(404,'会话不存在')
        return row

    def list(self, user_id, conversation_id):
        with self.database.read(AccountScope(user_id)) as db:
            self.owned(db, user_id, conversation_id)
        return []
