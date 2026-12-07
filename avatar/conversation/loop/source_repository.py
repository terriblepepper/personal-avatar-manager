"""Access fences and visible sources for a conversation run."""
from avatar.contracts.db import StatementSpec

BIND_MODEL_OWNER = StatementSpec('bind_conversation_model_owner',
    "SELECT set_config('avatar.model_user_id',%s,true)")
_SOURCE_IDENTITY = """
    a.last_modified_at,a.identity_status,
    CASE WHEN a.user_id=%s THEN avatar_run_owner_profile_version(a.user_id)
         ELSE md5(a.profile) END AS profile,
    b.id AS soul,b.checksum AS soul_version,
    models.llm_checksum AS model,models.embedding_checksum AS embedding
"""
IDENTITY = StatementSpec('conversation_source_identity', f"""
    SELECT {_SOURCE_IDENTITY}
    FROM avatar_public_identity(%s,true) a
    LEFT JOIN LATERAL avatar_approved_soul_style(a.user_id,NULL) b ON true
    JOIN LATERAL avatar_model_fences(ARRAY[a.user_id]) models ON true
    WHERE a.aic=%s AND a.account_status='active'
""")
RESTORE_SESSION = StatementSpec('conversation_restore_session',
    'SELECT * FROM chat_conversations WHERE id=%s AND user_id=%s')
ACTIVE_LEASE = StatementSpec('conversation_source_active_lease', """
    SELECT 1 FROM chat_conversations WHERE id=%s AND user_id=%s AND lease_until=to_timestamp(%s)
""")
LEASE_TIMESTAMP = StatementSpec('conversation_source_lease_timestamp', """
    SELECT extract(epoch FROM lease_until) AS lease_until FROM chat_conversations WHERE id=%s AND user_id=%s
""")
PARENT = StatementSpec('conversation_source_parent', """
    SELECT c.tools_config FROM chat_conversations c
    WHERE c.id=%s AND c.user_id=%s AND avatar_account_status(c.user_id)='active'
""")
FILES = StatementSpec('conversation_source_files',
    'SELECT * FROM avatar_run_file_versions(%s,%s)')
MATERIALS = StatementSpec('conversation_source_materials',
    'SELECT * FROM avatar_run_material_versions(%s,%s)')
FOLDERS = StatementSpec('conversation_source_folders',
    'SELECT * FROM avatar_run_folder_versions(%s,%s)')
CHILD = StatementSpec('conversation_source_child', """
    SELECT 1 FROM chat_conversations WHERE user_id=%s AND id=%s AND (id=%s OR parent_id=%s)
""")
SOURCE_FENCE = StatementSpec('conversation_source_fence', f"""
    SELECT {_SOURCE_IDENTITY},avatar_account_status(p.user_id) AS caller_status,a.account_status AS target_status,
        p.tools_config,p.skills_updated_at,pinned.checksum AS pinned_soul,
        files.attachment_revision,skills.skill_revision,files.material_fence,files.folder_fence,skills.skill_fence,
        (SELECT bit_xor(hashtextextended(concat_ws(':',skill_id,enabled,authorized,last_used_at),0))
           FROM chat_session_skills WHERE conversation_id=p.id AND user_id=p.user_id) AS session_skill_fence,files.file_fence
    FROM chat_conversations p
    JOIN chat_conversations child ON child.id=%s AND child.user_id=p.user_id AND (child.id=p.id OR child.parent_id=p.id)
    JOIN LATERAL avatar_public_identity(%s,true) a ON a.aic=%s
    JOIN LATERAL avatar_model_fences(ARRAY[a.user_id]) models ON true
    LEFT JOIN LATERAL avatar_approved_soul_style(a.user_id,NULL) b ON true
    LEFT JOIN LATERAL avatar_approved_soul_style(a.user_id,%s) pinned ON true
    CROSS JOIN LATERAL avatar_run_file_fences(p.user_id,p.id,a.user_id) files
    CROSS JOIN LATERAL avatar_run_skill_fences(a.user_id) skills
    WHERE p.user_id=%s AND p.id=%s
""")


def set_model_owner(session, owner):
    session.query_one(BIND_MODEL_OWNER, (owner,))


def snapshot(db, caller_id, parent_id, owner, aic):
    if owner != caller_id:
        set_model_owner(db, owner)
    identity = db.query_one(IDENTITY, (caller_id, owner, aic))
    parent = db.query_one(PARENT, (parent_id, caller_id))
    if not identity or not parent:
        return identity, parent, (), (), ()
    return (identity, parent, db.query_all(FILES, (caller_id, parent_id)),
            db.query_all(MATERIALS, (owner, caller_id)), db.query_all(FOLDERS, (owner, caller_id)))


def child_visible(db, owner, child_id, parent_id):
    return db.query_one(CHILD, (owner, child_id, parent_id, parent_id)) is not None


def source_fence(db, caller, child_id, owner, aic, soul_id, parent_id):
    if caller != owner:
        set_model_owner(db, owner)
    return db.query_one(SOURCE_FENCE, (caller, child_id, owner, aic, soul_id, caller, parent_id))


def restore_session(db, session_id, owner):
    return db.query_one(RESTORE_SESSION, (session_id, owner))


def lease_active(db, session_id, owner, lease):
    return db.query_one(ACTIVE_LEASE, (session_id, owner, lease)) is not None


def lease_timestamp(db, session_id, owner):
    return db.query_one(LEASE_TIMESTAMP, (session_id, owner))
