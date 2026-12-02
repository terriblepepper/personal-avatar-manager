"""Shared protocol errors and legacy management tables retained for rollback."""


class ManagementTaskError(ValueError):
    """An error with a fixed description safe to return to a protocol peer."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def initialize_system_tasks(db):
    db.execute("""CREATE TABLE IF NOT EXISTS system_management_tasks(
        local_aic TEXT NOT NULL, peer_aic TEXT NOT NULL, group_id TEXT NOT NULL,
        session_key TEXT NOT NULL, session_id TEXT NOT NULL, task_id TEXT NOT NULL,
        command_id TEXT NOT NULL, document TEXT NOT NULL, deadline DOUBLE PRECISION,
        PRIMARY KEY(local_aic,peer_aic,group_id,session_key,task_id),
        UNIQUE(local_aic,peer_aic,group_id,session_key,command_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS system_management_continuations(
        local_aic TEXT NOT NULL, peer_aic TEXT NOT NULL, group_id TEXT NOT NULL,
        session_key TEXT NOT NULL, task_id TEXT NOT NULL, command_id TEXT NOT NULL,
        PRIMARY KEY(local_aic,peer_aic,group_id,session_key,command_id),
        FOREIGN KEY(local_aic,peer_aic,group_id,session_key,task_id)
            REFERENCES system_management_tasks ON DELETE CASCADE)""")
