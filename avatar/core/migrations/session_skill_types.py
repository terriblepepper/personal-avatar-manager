"""Account-partitioned skill grants for chat sessions."""

from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX

MIGRATION = 'user-data-session-skills-v12'
TABLE = 'chat_session_skills'
WRITE_VIEW = WRITE_VIEW_PREFIX + TABLE
FIELDS = {'chat_skill_conversation': 'text', 'chat_skill_id': 'text', 'chat_skill_enabled': 'bigint',
          'chat_skill_last_used_at': 'text', 'chat_skill_authorized': 'bigint'}
COLUMN_NAMES = {'chat_skill_conversation': 'conversation_id', 'chat_skill_id': 'skill_id',
                'chat_skill_enabled': 'enabled', 'chat_skill_last_used_at': 'last_used_at',
                'chat_skill_authorized': 'authorized'}
DEFAULTS = {'enabled': '1', 'last_used_at': "''", 'authorized': '0'}
RECORDS = {TABLE: (None, ' '.join(FIELDS), DEFAULTS, 'chat_skill_enabled IN (0,1)')}
