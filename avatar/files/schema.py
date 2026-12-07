"""Physical PostgreSQL schema for the files domain."""

from avatar.core.schema_access import RelationAccess
from avatar.core.schema_registry import SchemaDefinition


SCHEMA = SchemaDefinition(
    table_names=(
        'material_folders',
        'attachments',
        'attachment_collections',
        'chat_files',
        'chat_file_usages',
        'chat_message_materials',
        'conversation_diagrams',
    ),
    immutable_owners=('attachments', 'chat_files'),
    tables=(
        """CREATE TABLE material_folders (
            user_id TEXT NOT NULL,
            path TEXT NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            visibility TEXT,
            PRIMARY KEY (user_id, path)
        )""",
        """CREATE TABLE attachments (
            id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size BIGINT NOT NULL,
            sha256 TEXT NOT NULL,
            extracted_text TEXT NOT NULL DEFAULT '',
            extraction_status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            saved_at TIMESTAMPTZ,
            visibility TEXT NOT NULL DEFAULT 'private',
            updated_at TIMESTAMPTZ,
            relative_path TEXT NOT NULL DEFAULT '',
            visibility_override BOOLEAN NOT NULL DEFAULT FALSE,
            extraction_version BIGINT NOT NULL DEFAULT 0,
            animation_metadata TEXT NOT NULL DEFAULT '{}',
            animation_digest TEXT NOT NULL DEFAULT '',
            content_revision BIGINT NOT NULL DEFAULT 1,
            search_key TEXT GENERATED ALWAYS AS (lower(filename || ' ' || caption || ' ' || relative_path)) STORED,
            parse_status TEXT GENERATED ALWAYS AS (extraction_status) STORED,
            is_public BOOLEAN GENERATED ALWAYS AS (saved_at IS NOT NULL AND visibility='public') STORED,
            PRIMARY KEY (user_id, id),
            UNIQUE (id)
        )""",
        """CREATE TABLE attachment_collections (
            user_id TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (user_id)
        )""",
        """CREATE TABLE chat_files (
            id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size BIGINT NOT NULL,
            extracted_text TEXT NOT NULL DEFAULT '',
            extraction_status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            promoted_id TEXT,
            origin TEXT NOT NULL DEFAULT 'upload',
            generated_message_id BIGINT,
            referenced BOOLEAN NOT NULL DEFAULT TRUE,
            source_label TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            parse_checked BOOLEAN NOT NULL DEFAULT FALSE,
            extraction_version BIGINT NOT NULL DEFAULT 0,
            sha256 TEXT NOT NULL DEFAULT '',
            md5 TEXT NOT NULL DEFAULT '',
            expires_at TIMESTAMPTZ,
            animation_metadata TEXT NOT NULL DEFAULT '{}',
            animation_digest TEXT NOT NULL DEFAULT '',
            source_animation_id TEXT,
            PRIMARY KEY (user_id, id),
            UNIQUE (id)
        )""",
        """CREATE TABLE chat_file_usages (
            message_id BIGINT NOT NULL,
            file_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            PRIMARY KEY (user_id, message_id, file_id)
        )""",
        """CREATE TABLE chat_message_materials (
            message_id BIGINT NOT NULL,
            attachment_id TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            user_id TEXT NOT NULL,
            PRIMARY KEY (user_id, message_id, attachment_id)
        )""",
        """CREATE TABLE conversation_diagrams (
            id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            cache_key TEXT NOT NULL,
            source TEXT NOT NULL,
            svg TEXT NOT NULL,
            png BYTEA NOT NULL,
            blocked BOOLEAN NOT NULL DEFAULT FALSE,
            height BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            promoted_id TEXT,
            expires_at TIMESTAMPTZ,
            PRIMARY KEY (user_id, id),
            UNIQUE (id),
            UNIQUE (user_id, conversation_id, cache_key)
        )""",
    ),
    indexes=(
        """CREATE INDEX attachments_public ON attachments (is_public, user_id) WHERE is_public""",
        """CREATE INDEX attachments_owner_recent ON attachments (user_id, created_at DESC)""",
        """CREATE INDEX chat_files_expiry ON chat_files (expires_at) WHERE NOT referenced AND expires_at IS NOT NULL""",
        """CREATE INDEX chat_files_conversation ON chat_files (user_id, conversation_id, created_at)""",
        """CREATE INDEX chat_files_content ON chat_files (user_id, conversation_id, sha256, md5)""",
        """CREATE INDEX chat_files_message ON chat_files (user_id, generated_message_id)""",
        """CREATE INDEX conversation_diagrams_expiry ON conversation_diagrams (expires_at) WHERE expires_at IS NOT NULL""",
    ),
    integrity=(
        """CREATE FUNCTION enforce_file_message_scope() RETURNS trigger
        LANGUAGE plpgsql SET search_path FROM CURRENT AS $body$
        DECLARE message_key bigint;
        DECLARE conversation_key text;
        DECLARE expected_role text;
        BEGIN
            IF TG_TABLE_NAME='chat_files' THEN
                IF TG_OP='UPDATE' AND NEW.conversation_id IS DISTINCT FROM OLD.conversation_id THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='File conversation is immutable';
                END IF;
                message_key := NEW.generated_message_id;
                conversation_key := NEW.conversation_id;
                expected_role := 'assistant';
                IF message_key IS NULL THEN RETURN NEW; END IF;
            ELSE
                message_key := NEW.message_id;
                expected_role := 'user';
                SELECT conversation_id INTO conversation_key
                FROM chat_files WHERE user_id=NEW.user_id AND id=NEW.file_id FOR SHARE;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM chat_messages m
                JOIN chat_conversations c ON (c.user_id,c.id)=(m.user_id,m.conversation_id)
                WHERE m.user_id=NEW.user_id AND m.id=message_key AND m.role=expected_role
                    AND (c.id=conversation_key OR c.parent_id=conversation_key)
                FOR SHARE OF m,c
            ) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='File and message scope mismatch';
            END IF;
            RETURN NEW;
        END
        $body$""",
        """REVOKE EXECUTE ON FUNCTION enforce_file_message_scope() FROM PUBLIC""",
        """CREATE TRIGGER enforce_file_message_scope BEFORE INSERT OR UPDATE OF generated_message_id,conversation_id
        ON chat_files FOR EACH ROW EXECUTE FUNCTION enforce_file_message_scope()""",
        """CREATE TRIGGER enforce_file_message_scope BEFORE INSERT OR UPDATE OF user_id,message_id,file_id
        ON chat_file_usages FOR EACH ROW EXECUTE FUNCTION enforce_file_message_scope()""",
    ),
    foreign_keys=(
        """ALTER TABLE material_folders ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE attachments ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE attachment_collections ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE chat_files ADD FOREIGN KEY (user_id, conversation_id) REFERENCES chat_conversations(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE chat_files ADD FOREIGN KEY (user_id, promoted_id)
        REFERENCES attachments(user_id, id) ON DELETE SET NULL (promoted_id)""",
        """ALTER TABLE chat_files ADD FOREIGN KEY (user_id, generated_message_id)
        REFERENCES chat_messages(user_id, id) ON DELETE SET NULL (generated_message_id)""",
        """ALTER TABLE chat_files ADD FOREIGN KEY (source_animation_id) REFERENCES attachments(id) ON DELETE CASCADE""",
        """ALTER TABLE chat_file_usages ADD FOREIGN KEY (user_id, message_id) REFERENCES chat_messages(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE chat_file_usages ADD FOREIGN KEY (user_id, file_id) REFERENCES chat_files(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE chat_message_materials ADD FOREIGN KEY (user_id, message_id) REFERENCES chat_messages(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE chat_message_materials ADD FOREIGN KEY (user_id, attachment_id) REFERENCES attachments(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE conversation_diagrams ADD FOREIGN KEY (user_id, conversation_id) REFERENCES chat_conversations(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE conversation_diagrams ADD FOREIGN KEY (promoted_id) REFERENCES attachments(id) ON DELETE SET NULL""",
    ),
)


ACCESS = (
    RelationAccess('material_folders', owner_column='user_id', runtime_write=True, extra_read="visibility='public'"),
    RelationAccess('attachments', owner_column='user_id', runtime_write=True, extra_read="visibility='public' AND saved_at IS NOT NULL"),
    RelationAccess('attachment_collections', owner_column='user_id', runtime_write=True),
    RelationAccess('chat_files', owner_column='user_id', runtime_write=True, extra_read="EXISTS (SELECT FROM agent_shared_workspaces w WHERE w.conversation_id=chat_files.conversation_id AND ((w.scope='task' AND EXISTS (SELECT FROM agent_task_members m WHERE m.task_id=w.scope_id AND m.user_id=NULLIF(current_setting('avatar.user_id',true),'') AND NOT m.hidden)) OR (w.scope='session' AND EXISTS (SELECT FROM agent_session_members m WHERE m.session_id=w.scope_id AND m.user_id=NULLIF(current_setting('avatar.user_id',true),'') AND NOT m.hidden)))) OR EXISTS (SELECT FROM agent_task_files t JOIN agent_task_members m ON m.task_id=t.task_id\n             WHERE t.file_id=chat_files.id AND m.user_id=NULLIF(current_setting('avatar.user_id',true),'')\n             AND NOT m.hidden)"),
    RelationAccess('chat_file_usages', owner_column='user_id', runtime_write=True),
    RelationAccess('chat_message_materials', owner_column='user_id', runtime_write=True),
    RelationAccess('conversation_diagrams', owner_column='user_id', runtime_write=True),
)
