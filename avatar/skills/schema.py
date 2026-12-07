"""Physical PostgreSQL schema for the skills domain."""

from avatar.core.schema_access import RelationAccess
from avatar.core.schema_registry import SchemaDefinition


SCHEMA = SchemaDefinition(
    table_names=(
        'agent_skills',
        'agent_skill_collections',
    ),
    immutable_owners=('agent_skills',),
    tables=(
        """CREATE TABLE agent_skills (
            id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            instructions TEXT NOT NULL,
            manifest TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            content_revision BIGINT NOT NULL DEFAULT 1,
            PRIMARY KEY (user_id, id),
            UNIQUE (id)
        )""",
        """CREATE TABLE agent_skill_collections (
            user_id TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (user_id)
        )""",
    ),
    foreign_keys=(
        """ALTER TABLE agent_skills ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
        """ALTER TABLE agent_skill_collections ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE""",
    ),
)


ACCESS = (
    RelationAccess('agent_skills', owner_column='user_id', runtime_write=True),
    RelationAccess('agent_skill_collections', owner_column='user_id', runtime_write=True),
)
