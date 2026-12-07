"""File-owned read projections for account and profile applications."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


def install_filename_profile_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_profile_file_revision(owner text) RETURNS text
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT updated_at::text FROM {s}.attachment_collections WHERE user_id=$1
        $body$;

        CREATE OR REPLACE FUNCTION avatar_files_migration_state(owner text)
        RETURNS TABLE(files bigint,chat_files bigint,files_modified_at text,has_folders boolean)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER AS $body$
            SELECT (SELECT count(*) FROM {s}.attachments WHERE user_id=$1),
                   (SELECT count(*) FROM {s}.chat_files WHERE user_id=$1),
                   {s}.avatar_profile_file_revision($1),
                   EXISTS(SELECT FROM {s}.material_folders WHERE user_id=$1)
        $body$;

        REVOKE ALL ON FUNCTION avatar_files_migration_state(text),avatar_profile_file_revision(text) FROM PUBLIC
    """).format(s=schema))
