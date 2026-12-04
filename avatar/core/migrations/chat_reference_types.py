"""Account-partitioned chat file and saved-material associations."""

from avatar.core.migrations.account_record_types import WRITE_VIEW_PREFIX

MIGRATION = 'user-data-chat-references-v11'
FILES = 'chat_file_usages'
MATERIALS = 'chat_message_materials'
FIELDS = {'chat_ref_message_id': 'bigint', 'chat_ref_file_id': 'text',
          'chat_ref_attachment_id': 'text', 'chat_ref_position': 'integer'}
COLUMN_NAMES = {'chat_ref_message_id': 'message_id', 'chat_ref_file_id': 'file_id',
                'chat_ref_attachment_id': 'attachment_id', 'chat_ref_position': 'position'}
RECORDS = {
    FILES: (None, 'chat_ref_message_id chat_ref_file_id', {}, ''),
    MATERIALS: (None, 'chat_ref_message_id chat_ref_attachment_id chat_ref_position', {'position': '0'}, ''),
}
PARENTS = {FILES: ('chat_files','file_id'), MATERIALS: ('attachments','attachment_id')}
WRITE_VIEWS = frozenset(WRITE_VIEW_PREFIX + kind for kind in RECORDS)
