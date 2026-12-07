"""Physical PostgreSQL schema for the rag domain."""

from avatar.core.schema_access import RelationAccess
from avatar.core.schema_registry import SchemaDefinition


SCHEMA = SchemaDefinition(
    table_names=(
        'file_rag_documents',
        'file_rag_publications',
        'file_rag_nodes',
        'file_rag_vectors',
        'file_rag_vector_stage',
        'file_rag_epochs',
        'file_rag_gc',
        'rag_schedule_users',
    ),
    tables=(
        """CREATE TABLE file_rag_documents (
            source TEXT NOT NULL,
            file_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            revision TEXT NOT NULL DEFAULT '',
            signature TEXT NOT NULL DEFAULT '',
            coverage TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ,
            lease_until TIMESTAMPTZ NOT NULL DEFAULT to_timestamp(0),
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT to_timestamp(0),
            generation BIGINT NOT NULL DEFAULT 0,
            cache_epoch TEXT NOT NULL DEFAULT '',
            force_rebuild BOOLEAN NOT NULL DEFAULT FALSE,
            collection TEXT NOT NULL DEFAULT '',
            active_publication TEXT NOT NULL DEFAULT '',
            legacy_backfill BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (user_id, source, file_id),
            CHECK (source IN ('profile','chat'))
        )""",
        """CREATE TABLE file_rag_publications (
            id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            source TEXT NOT NULL,
            file_id TEXT NOT NULL,
            revision TEXT NOT NULL,
            signature TEXT NOT NULL,
            collection TEXT NOT NULL,
            coverage TEXT NOT NULL,
            record_ids TEXT NOT NULL,
            manifest TEXT NOT NULL,
            lexical_ready BOOLEAN NOT NULL DEFAULT FALSE,
            legacy BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL,
            version BIGINT NOT NULL DEFAULT 1,
            PRIMARY KEY (user_id, id),
            UNIQUE (id),
            UNIQUE (user_id, source, file_id, id)
        )""",
        """CREATE TABLE file_rag_nodes (
            source TEXT NOT NULL,
            file_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            ordinal BIGINT NOT NULL,
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            PRIMARY KEY (user_id, source, file_id, ordinal)
        )""",
        """CREATE TABLE file_rag_vectors (
            user_id TEXT NOT NULL,
            publication_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            file_id TEXT,
            source TEXT,
            lexical_text TEXT,
            lexical_metadata TEXT,
            tokens TEXT NOT NULL DEFAULT '',
            vector_document TEXT,
            vector_metadata JSONB,
            embedding REAL[],
            version BIGINT NOT NULL DEFAULT 1,
            tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple'::regconfig,tokens)) STORED,
            PRIMARY KEY (user_id, publication_id, node_id)
        ) PARTITION BY HASH (user_id)""",
        """CREATE TABLE file_rag_vector_stage (
            user_id TEXT NOT NULL,
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            file_id TEXT,
            source TEXT,
            lexical_text TEXT,
            lexical_metadata TEXT,
            tokens TEXT NOT NULL DEFAULT '',
            vector_document TEXT,
            vector_metadata JSONB,
            embedding REAL[],
            version BIGINT NOT NULL DEFAULT 1,
            tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple'::regconfig,tokens)) STORED,
            PRIMARY KEY (user_id, collection, record_id)
        )""",
        """CREATE TABLE file_rag_epochs (
            user_id TEXT NOT NULL,
            epoch TEXT NOT NULL,
            PRIMARY KEY (user_id)
        )""",
        """CREATE TABLE file_rag_gc (
            user_id TEXT NOT NULL,
            source TEXT NOT NULL,
            file_id TEXT NOT NULL,
            collection TEXT NOT NULL,
            record_id TEXT NOT NULL,
            delete_after TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (user_id, collection, record_id)
        )""",
        """CREATE TABLE rag_schedule_users (
            user_id TEXT NOT NULL,
            last_served TIMESTAMPTZ NOT NULL DEFAULT to_timestamp(0),
            PRIMARY KEY (user_id)
        )""",
    ),
    partitions=(
        ('file_rag_vectors', 16),
    ),
    indexes=(
        """CREATE INDEX file_rag_documents_queue ON file_rag_documents (next_attempt_at, user_id, file_id) WHERE status IN ('queued','running','stale')""",
        """CREATE INDEX file_rag_documents_publication ON file_rag_documents (user_id, active_publication)""",
        """CREATE INDEX file_rag_publications_file ON file_rag_publications (user_id, source, file_id, created_at DESC)""",
        """CREATE INDEX file_rag_nodes_record ON file_rag_nodes (user_id, collection, record_id)""",
        """CREATE INDEX file_rag_vectors_keyword ON file_rag_vectors USING gin (tsv)""",
        """CREATE INDEX file_rag_vector_stage_keyword ON file_rag_vector_stage USING gin (tsv)""",
        """CREATE INDEX file_rag_gc_pending ON file_rag_gc (delete_after, user_id)""",
    ),
    foreign_keys=(
        """ALTER TABLE file_rag_documents ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_publications ADD FOREIGN KEY (user_id, source, file_id) REFERENCES file_rag_documents(user_id, source, file_id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_nodes ADD FOREIGN KEY (user_id, source, file_id) REFERENCES file_rag_documents(user_id, source, file_id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_vectors ADD FOREIGN KEY (user_id, publication_id) REFERENCES file_rag_publications(user_id, id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_vectors ADD FOREIGN KEY (user_id, source, file_id, publication_id)
        REFERENCES file_rag_publications(user_id, source, file_id, id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_vector_stage ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_epochs ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE file_rag_gc ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE rag_schedule_users ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
    ),
)


ACCESS = (
    RelationAccess('file_rag_documents', owner_column='user_id', runtime_write=True, extra_read="(file_rag_documents.source='profile' AND EXISTS (SELECT FROM attachments a\n             WHERE (a.user_id,a.id)=(file_rag_documents.user_id,file_rag_documents.file_id)))\n             OR (file_rag_documents.source='chat' AND EXISTS (SELECT FROM chat_files f\n             WHERE (f.user_id,f.id)=(file_rag_documents.user_id,file_rag_documents.file_id)\n             AND (f.expires_at IS NULL OR f.expires_at>now())))"),
    RelationAccess('file_rag_publications', owner_column='user_id', runtime_write=True, extra_read="(file_rag_publications.source='profile' AND EXISTS (SELECT FROM attachments a\n             WHERE (a.user_id,a.id)=(file_rag_publications.user_id,file_rag_publications.file_id)))\n             OR (file_rag_publications.source='chat' AND EXISTS (SELECT FROM chat_files f\n             WHERE (f.user_id,f.id)=(file_rag_publications.user_id,file_rag_publications.file_id)\n             AND (f.expires_at IS NULL OR f.expires_at>now())))"),
    RelationAccess('file_rag_nodes', owner_column='user_id', runtime_write=True, extra_read="(file_rag_nodes.source='profile' AND EXISTS (SELECT FROM attachments a\n             WHERE (a.user_id,a.id)=(file_rag_nodes.user_id,file_rag_nodes.file_id)))\n             OR (file_rag_nodes.source='chat' AND EXISTS (SELECT FROM chat_files f\n             WHERE (f.user_id,f.id)=(file_rag_nodes.user_id,file_rag_nodes.file_id)\n             AND (f.expires_at IS NULL OR f.expires_at>now())))"),
    RelationAccess('file_rag_vectors', owner_column='user_id', runtime_write=True, extra_read='EXISTS (SELECT FROM file_rag_publications p\n              WHERE (p.user_id,p.id)=(file_rag_vectors.user_id,file_rag_vectors.publication_id))'),
    RelationAccess('file_rag_vector_stage', owner_column='user_id', runtime_write=True),
    RelationAccess('file_rag_epochs', owner_column='user_id', runtime_write=True),
    RelationAccess('file_rag_gc', owner_column='user_id', runtime_write=True),
    RelationAccess('rag_schedule_users', owner_column='user_id', runtime_write=True),
)


DISPATCH_TRIGGERS = (
    ('index', 'file_rag_documents', 'INSERT OR UPDATE OF status,next_attempt_at,generation', """
        IF NEW.status='queued' THEN
            PERFORM avatar_emit('work', 'index');
        END IF;
    """),
)
