"""File versions observed by a durable conversation run."""
from psycopg import sql

from avatar.core.schema_registry import SchemaRegistry


_MATERIAL_VERSION = "md5(jsonb_build_array(sha256,visibility,filename,relative_path,caption,updated_at,extraction_version,animation_digest)::text)"


def install_run_file_projections(connection):
    schema = SchemaRegistry.namespace(connection)
    SchemaRegistry.install_objects(connection, sql.SQL("""
        CREATE OR REPLACE FUNCTION avatar_run_file_versions(owner_id text, thread_id text)
        RETURNS TABLE(id text, sha256 text, description text, filename text)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {0}, pg_temp AS $body$
            SELECT id,sha256,md5(description),filename FROM chat_files
            WHERE user_id=$1 AND conversation_id=$2 AND referenced AND origin!='attachment'
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
        $body$;

        CREATE OR REPLACE FUNCTION avatar_run_material_versions(owner_id text, caller_id text)
        RETURNS TABLE(id text, version text)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {0}, pg_temp AS $body$
            SELECT id,{1} FROM attachments WHERE user_id=$1 AND (user_id=$2 OR is_public)
        $body$;

        CREATE OR REPLACE FUNCTION avatar_run_folder_versions(owner_id text, caller_id text)
        RETURNS TABLE(path text, version text)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {0}, pg_temp AS $body$
            SELECT path,md5(jsonb_build_array(caption,visibility)::text)
            FROM material_folders WHERE user_id=$1 AND (user_id=$2 OR visibility='public')
        $body$;

        CREATE OR REPLACE FUNCTION avatar_run_file_fences(caller_id text, thread_id text, owner_id text)
        RETURNS TABLE(attachment_revision timestamptz, material_fence bigint, folder_fence bigint, file_fence bigint)
        LANGUAGE sql STABLE STRICT SECURITY INVOKER SET search_path TO {0}, pg_temp AS $body$
            SELECT (SELECT updated_at FROM attachment_collections WHERE user_id=$3),
                   (SELECT bit_xor(hashtextextended(id||':'||{1},0)) FROM attachments WHERE user_id=$3),
                   (SELECT bit_xor(hashtextextended(path||':'||caption||':'||visibility,0))
                    FROM material_folders WHERE user_id=$3),
                   (SELECT bit_xor(hashtextextended(concat_ws(':',id,sha256,description,filename),0))
                    FROM chat_files WHERE user_id=$1 AND conversation_id=$2 AND referenced AND origin!='attachment'
                      AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP))
        $body$;

        REVOKE EXECUTE ON FUNCTION avatar_run_file_versions(text,text),avatar_run_material_versions(text,text),
            avatar_run_folder_versions(text,text),avatar_run_file_fences(text,text,text) FROM PUBLIC
    """).format(schema, sql.SQL(_MATERIAL_VERSION)))
