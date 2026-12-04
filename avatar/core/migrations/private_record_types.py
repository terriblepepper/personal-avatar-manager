"""Column layouts and business keys for the second account-partition migration."""

FIELDS = {
    'profile_draft': 'text', 'profile_status': 'text', 'profile_reason': 'text',
    'last_modified_at': 'text', 'acs_input': 'text', 'acs_document': 'text',
    'reuse_signed_acs': 'integer',
    'learning_conversation': 'text', 'learning_build': 'text',
    'enabled': 'bigint', 'last_message_id': 'bigint', 'mode': 'text',
    'day': 'text', 'sources': 'text', 'samples': 'text',
    'device_hash': 'text', 'os': 'text', 'browser': 'text', 'webview': 'text', 'ip': 'text',
    'first_seen': 'text', 'last_seen': 'text', 'visitor_id': 'text',
    'asset_id': 'text', 'filename': 'text', 'mime': 'text', 'size': 'bigint',
    'sha256': 'text', 'source_attachment_id': 'text', 'relative_path': 'text',
    'skill_id': 'text', 'name': 'text', 'description': 'text', 'instructions': 'text', 'manifest': 'text',
    'intent_id': 'text', 'intent_conversation': 'text', 'intent_status': 'text',
    'intent_task_id': 'text', 'message_id': 'bigint',
    'memory_session_id': 'text', 'memory_task_id': 'text', 'memory_content': 'text',
    'source_message_id': 'bigint',
    'notification_id': 'bigint', 'notice_kind': 'text', 'notice_session_id': 'text', 'notice_task_id': 'text',
    'title': 'text', 'notice_content': 'text', 'read_at': 'text', 'deleted_at': 'text', 'dedupe_key': 'text',
    'category': 'text', 'target_page': 'text', 'admin_only': 'bigint',
}

RECORDS = {
    'profile_records': (-14, 'profile_draft last_modified_at profile_status profile_reason updated_at acs_input acs_document reuse_signed_acs',
                        {'draft': "'{}'", 'last_modified_at': "''", 'status': "'draft'", 'reason': "''",
                         'acs_input': "'{}'", 'acs_document': "'{}'"}, ''),
    'style_learning_settings': (None, 'learning_conversation enabled last_message_id updated_at',
                                {'enabled': '0', 'last_message_id': '0'}, ''),
    'style_learning_runs': (None, 'learning_build mode day sources samples created_at', {}, ''),
    'login_devices': (None, 'device_hash os browser webview ip first_seen last_seen', {}, ''),
    'town_visitor_requests': (None, 'visitor_id created_at', {}, ''),
    'knowledge_assets': (None, 'asset_id filename mime size sha256 kind caption created_at source_attachment_id relative_path',
                         {'caption': "''", 'source_attachment_id': "''", 'relative_path': "''"}, ''),
    'agent_skills': (None, 'skill_id name description instructions manifest enabled created_at updated_at',
                     {'enabled': '1'}, 'enabled IN (0,1)'),
    'agent_intents': (None, 'intent_id intent_conversation document created_at intent_status intent_task_id message_id',
                      {'status': "'pending'"}, ''),
    'agent_task_memories': (None, 'memory_session_id memory_task_id memory_content created_at source_message_id', {}, ''),
    'agent_notifications': (None, 'notification_id notice_kind notice_session_id notice_task_id title notice_content created_at read_at deleted_at dedupe_key category target_page admin_only',
                            {'id': "nextval('agent_notifications_id_seq')", 'category': "'chat'",
                             'target_page': "''", 'admin_only': '0', 'id': "nextval('agent_notifications_id_seq')"}, ''),
}

COLUMN_NAMES = {
    'profile_draft': 'draft', 'profile_status': 'status', 'profile_reason': 'reason',
    'learning_conversation': 'conversation_id', 'learning_build': 'build_id',
    'asset_id': 'id', 'skill_id': 'id', 'intent_id': 'id', 'intent_conversation': 'conversation_id',
    'intent_status': 'status', 'intent_task_id': 'task_id',
    'memory_session_id': 'session_id', 'memory_task_id': 'task_id', 'memory_content': 'content',
    'notification_id': 'id', 'notice_kind': 'kind', 'notice_session_id': 'session_id',
    'notice_task_id': 'task_id', 'notice_content': 'content',
}

OWNER_SECOND = frozenset(('style_learning_settings','style_learning_runs','knowledge_assets',
                          'agent_skills','agent_intents','agent_notifications'))
NULLABLE = frozenset(('reuse_signed_acs','intent_task_id','message_id','source_message_id',
                     'notice_session_id','notice_task_id','read_at','deleted_at'))

# Partitioned uniqueness includes user_id. These legacy keys also stay globally unique.
GLOBAL_KEYS = {
    'style_learning_settings': 'learning_conversation', 'style_learning_runs': 'learning_build',
    'knowledge_assets': 'asset_id', 'agent_skills': 'skill_id', 'agent_intents': 'intent_id',
    'agent_notifications': 'notification_id',
}
