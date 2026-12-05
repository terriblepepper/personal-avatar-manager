"""Storage columns for the remaining account-owned business domains."""
import re

MIGRATION = 'user-data-business-records-v17'
TABLES = {
    'chat_conversations': ('conv', 'user_id'),
    'chat_files': ('cfile', 'user_id'),
    'chat_generation_jobs': ('cjob', 'user_id'),
    'agent_peer_sessions': ('psess', 'creator_id'),
    'agent_dialogues': ('pdialog', 'user_id'),
    'agent_dialogue_messages': ('pmsg', None),
    'agent_session_members': ('psmem', 'user_id'),
    'agent_task_members': ('ptmem', 'user_id'),
    'agent_task_files': ('ptfile', None),
    'agent_shared_workspaces': ('pwork', None),
    'attachments': ('attach', 'user_id'),
    'file_rag_documents': ('rdoc', 'user_id'),
    'file_rag_nodes': ('rnode', 'user_id'),
    'rag_publications': ('rpub', 'user_id'),
}
DERIVED_OWNERS = {
    'agent_dialogue_messages': ('agent_dialogues', 'dialogue_id'),
    'agent_task_files': ('agent_dialogues', 'task_id'),
    'agent_shared_workspaces': ('chat_conversations', 'conversation_id'),
}
VERSIONED = frozenset(('attachments', 'chat_files', 'file_rag_documents', 'rag_publications'))
WRITE_PREFIX = 'account_record_'
VIEWS = set(TABLES) | {WRITE_PREFIX + table for table in TABLES}
# Skip only current legacy DDL. Functions that still back unmigrated writers remain installed.
RELATION_DDL = re.compile(
    r'^\s*(?:CREATE TABLE IF NOT EXISTS\s+(\w+)|CREATE (?:UNIQUE )?INDEX IF NOT EXISTS \w+\s+ON\s+(\w+)'
    r'|CREATE OR REPLACE TRIGGER \w+[\s\S]*?\bON\s+(\w+))',re.I)


def column(table, name):
    prefix, owner = TABLES[table]
    return 'user_id' if name == owner else f'{prefix}_{name}'


def legacy_ddl(statement):
    match = RELATION_DDL.match(statement)
    return bool(match and any(name in TABLES for name in match.groups() if name))
