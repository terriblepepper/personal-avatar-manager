"""Install database-verified model metadata without exposing credentials."""
from avatar.core.schema_registry import SchemaRegistry
from psycopg import sql

from avatar.models.schema import MODEL_PROJECTIONS


def install_model_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    for statement in MODEL_PROJECTIONS:
        SchemaRegistry.install_objects(connection, sql.SQL(statement).format(schema))
    SchemaRegistry.install_objects(connection, """REVOKE EXECUTE ON FUNCTION avatar_model_fences(text[]),
        avatar_embedding_configured(text), avatar_platform_model_reference(text,text) FROM PUBLIC""")
