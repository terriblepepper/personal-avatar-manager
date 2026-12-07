"""Private originals and collection persistence."""
from datetime import UTC, datetime

from avatar.contracts.db import StatementSpec


def wire_row(row):
    if row:
        for field in ('created_at', 'updated_at', 'saved_at', 'expires_at'):
            if isinstance(row.get(field), datetime):
                row[field] = row[field].astimezone(UTC).isoformat(timespec='microseconds')
    return row


_MOVE_FOLDER_PATHS = StatementSpec('move_folder_paths', """WITH moved_folders AS (
    UPDATE material_folders f SET path=move.new_path
    FROM unnest(%s::text[],%s::text[]) AS move(old_path,new_path)
    WHERE f.user_id=%s AND f.path=move.old_path)
    UPDATE attachments a SET relative_path=move.path,updated_at=%s
    FROM unnest(%s::text[],%s::text[]) AS move(id,path)
    WHERE a.user_id=%s AND a.id=move.id""")
_ATTACHMENT_EXISTS = StatementSpec('stored_attachment_exists', 'SELECT 1 FROM attachments WHERE user_id=%s AND id=%s')
_PARSE_SOURCE_EXISTS = StatementSpec('cached_parse_source_exists', """SELECT EXISTS(
    SELECT FROM attachments WHERE user_id=%s AND sha256=%s
    UNION ALL SELECT FROM chat_files WHERE user_id=%s AND sha256=%s) AS found""")


def move_folder_paths(db, user_id, folders, files, modified):
    old_paths, new_paths = zip(*folders, strict=True)
    file_paths, file_ids = zip(*files, strict=True) if files else ((), ())
    db.execute(_MOVE_FOLDER_PATHS,
               (list(old_paths), list(new_paths), user_id, modified, list(file_ids), list(file_paths), user_id))


def attachment_exists(db, owner, identifier):
    return db.query_one(_ATTACHMENT_EXISTS, (owner, identifier)) is not None


def parse_source_exists(db, user_id, checksum):
    return db.query_one(_PARSE_SOURCE_EXISTS, (user_id, checksum, user_id, checksum))['found']


class FilesRepository:
    attachment_fields = """id,filename,size,content_type,relative_path,created_at,visibility,caption,visibility_override,
        saved_at,updated_at,animation_metadata"""

    @staticmethod
    def file_path_conflict(db, user_id, paths, exclude_id=''):
        statement = StatementSpec('attachment_path_conflict', """SELECT 1 FROM attachments WHERE user_id=%s AND id<>%s
            AND coalesce(nullif(relative_path,''),filename)=ANY(%s::text[]) LIMIT 1""")
        return db.query_one(statement, (user_id, exclude_id, paths)) is not None

    @staticmethod
    def existing_folders(db, user_id, paths):
        statement = StatementSpec('selected_material_folder_paths',
                                  'SELECT path FROM material_folders WHERE user_id=%s AND path=ANY(%s::text[])')
        return {row['path'] for row in db.query_all(statement, (user_id, paths))}

    @staticmethod
    def folder_count(db, user_id):
        statement = StatementSpec('material_folder_count', 'SELECT count(*) AS count FROM material_folders WHERE user_id=%s')
        return db.query_one(statement, (user_id,))['count']

    @staticmethod
    def add_folders(db, user_id, paths):
        statement = StatementSpec('create_material_folders', """INSERT INTO material_folders(user_id,path)
            SELECT %s,path FROM unnest(%s::text[]) AS selected(path)""")
        db.execute(statement, (user_id, paths))

    @staticmethod
    def folder_caption_map(db, user_id, paths):
        statement = StatementSpec('material_folder_captions', """SELECT path,caption FROM material_folders
            WHERE user_id=%s AND path=ANY(%s::text[])""")
        return {row['path']: row['caption'] for row in db.query_all(statement, (user_id, paths))}

    @staticmethod
    def folders(db, user_id):
        statement = StatementSpec('material_folders_for_account', """SELECT path,caption,visibility FROM material_folders
            WHERE user_id=%s ORDER BY path""")
        return db.query_all(statement, (user_id,))

    @staticmethod
    def folder(db, user_id, path):
        statement = StatementSpec('material_folder', """SELECT path,caption,visibility FROM material_folders
            WHERE user_id=%s AND path=%s""")
        return db.query_one(statement, (user_id, path))

    @staticmethod
    def set_folder_caption(db, user_id, path, caption):
        statement = StatementSpec('set_material_folder_caption',
                                  'UPDATE material_folders SET caption=%s WHERE user_id=%s AND path=%s')
        db.execute(statement, (caption, user_id, path))

    @staticmethod
    def set_folder_visibility(db, user_id, paths, visibility):
        statement = StatementSpec('set_material_folder_visibility',
                                  'UPDATE material_folders SET visibility=%s WHERE user_id=%s AND path=ANY(%s::text[])')
        db.execute(statement, (visibility, user_id, paths))

    @staticmethod
    def selected_folders(db, user_id, roots):
        statement = StatementSpec('material_folder_subtrees', """SELECT path FROM material_folders WHERE user_id=%s AND
            (path=ANY(%s::text[]) OR EXISTS(SELECT FROM unnest(%s::text[]) AS root(path)
                WHERE starts_with(material_folders.path,root.path||'/')))""")
        return {row['path'] for row in db.query_all(statement, (user_id, roots, roots))}

    @staticmethod
    def selected_files(db, user_id, ids, roots):
        statement = StatementSpec('material_attachment_selection', """SELECT id FROM attachments WHERE user_id=%s AND
            (id=ANY(%s::text[]) OR EXISTS(SELECT FROM unnest(%s::text[]) AS root(path)
                WHERE starts_with(relative_path,root.path||'/')))""")
        return db.query_all(statement, (user_id, ids, roots))

    @staticmethod
    def folder_contents(db, user_id, prefix):
        statement = StatementSpec('material_folder_attachment_ids', """SELECT id FROM attachments
            WHERE user_id=%s AND starts_with(relative_path,%s)""")
        return db.query_all(statement, (user_id, prefix))

    @staticmethod
    def remove_folders(db, user_id, paths):
        statement = StatementSpec('remove_material_folders', """DELETE FROM material_folders
            WHERE user_id=%s AND path=ANY(%s::text[])""")
        db.execute(statement, (user_id, paths))

    @staticmethod
    def delete_attachments(db, user_id, ids):
        statement = StatementSpec('delete_selected_attachments', """DELETE FROM attachments
            WHERE user_id=%s AND id=ANY(%s::text[])""")
        db.execute(statement, (user_id, ids))

    @staticmethod
    def derived_chat_files(db, user_id, attachment_ids):
        statement = StatementSpec('derived_chats_for_attachments', """SELECT id,conversation_id FROM chat_files
            WHERE user_id=%s AND source_animation_id=ANY(%s::text[])""")
        return db.query_all(statement, (user_id, attachment_ids))

    @staticmethod
    def inherited_visibility_files(db, user_id, ids):
        statement = StatementSpec('attachments_with_inherited_visibility', """SELECT id,relative_path,visibility,saved_at
            FROM attachments WHERE user_id=%s AND NOT visibility_override AND id=ANY(%s::text[])""")
        return db.query_all(statement, (user_id, ids))

    @staticmethod
    def set_inherited_visibility(db, updates):
        statement = StatementSpec('set_attachment_inherited_visibility', """UPDATE attachments
            SET visibility=%s,saved_at=coalesce(saved_at,%s),updated_at=%s WHERE id=%s AND user_id=%s""")
        db.executemany(statement, updates)

    @staticmethod
    def set_explicit_visibility(db, user_id, ids, visibility, stamp):
        statement = StatementSpec('set_attachment_explicit_visibility', """UPDATE attachments
            SET visibility=%s,visibility_override=TRUE,saved_at=coalesce(saved_at,%s),updated_at=%s
            WHERE user_id=%s AND id=ANY(%s::text[]) AND (visibility<>%s OR NOT visibility_override OR saved_at IS NULL)""")
        return db.execute(statement, (visibility, stamp, stamp, user_id, ids, visibility))

    @staticmethod
    def attachment(db, user_id, identifier):
        statement = StatementSpec('owned_attachment', 'SELECT * FROM attachments WHERE user_id=%s AND id=%s')
        return wire_row(db.query_one(statement, (user_id, identifier)))

    @staticmethod
    def attachment_owner(db, identifier):
        statement = StatementSpec('attachment_owner_for_review', 'SELECT user_id FROM attachments WHERE id=%s')
        row = db.query_one(statement, (identifier,))
        return row['user_id'] if row else None

    @staticmethod
    def published_attachment(db, user_id, identifier, *, lock=False):
        statement = StatementSpec('published_attachment_locked' if lock else 'published_attachment',
            """SELECT * FROM attachments WHERE user_id=%s AND id=%s AND visibility='public' AND saved_at IS NOT NULL"""
            + (' FOR SHARE' if lock else ''))
        return wire_row(db.query_one(statement, (user_id, identifier)))

    @staticmethod
    def attachment_paths(db, user_id):
        statement = StatementSpec('material_attachment_paths', 'SELECT id,filename,relative_path FROM attachments WHERE user_id=%s')
        return db.query_all(statement, (user_id,))

    @staticmethod
    def rename_attachment(db, user_id, identifier, filename, path, stamp):
        statement = StatementSpec('rename_attachment', """UPDATE attachments SET filename=%s,relative_path=%s,updated_at=%s
            WHERE user_id=%s AND id=%s""")
        db.execute(statement, (filename, path, stamp, user_id, identifier))

    @staticmethod
    def attachments(db, user_id, ids=None):
        statement = StatementSpec('specified_attachment_summaries' if ids is not None else 'account_attachment_summaries',
            f'SELECT {FilesRepository.attachment_fields} FROM attachments WHERE user_id=%s'
            + (' AND id=ANY(%s::text[])' if ids is not None else ' ORDER BY created_at DESC,id'))
        return [wire_row(row) for row in db.query_all(statement, (user_id, ids) if ids is not None else (user_id,))]

    @staticmethod
    def attachment_revision(db, user_id):
        statement = StatementSpec('attachment_collection_revision',
                                   'SELECT updated_at FROM attachment_collections WHERE user_id=%s')
        return wire_row(db.query_one(statement, (user_id,)))

    @staticmethod
    def touch_collection(db, user_id, revision):
        statement = StatementSpec('touch_attachment_collection', """INSERT INTO attachment_collections(user_id,updated_at)
            VALUES(%s,%s) ON CONFLICT(user_id) DO UPDATE SET updated_at=excluded.updated_at""")
        db.execute(statement, (user_id, revision))

    @staticmethod
    def storage_usage(db, user_id):
        statement = StatementSpec('attachments_storage_usage', 'SELECT coalesce(sum(size),0) AS bytes FROM attachments WHERE user_id=%s')
        return db.query_one(statement, (user_id,))['bytes']

    @staticmethod
    def collection_stats(db, user_id):
        statement = StatementSpec('attachment_collection_stats', """SELECT
            (SELECT coalesce(sum(size),0) FROM attachments WHERE user_id=%s) AS used_bytes,
            (SELECT updated_at FROM attachment_collections WHERE user_id=%s) AS updated_at""")
        return wire_row(db.query_one(statement, (user_id, user_id)))

    @staticmethod
    def duplicate_attachment(db, user_id, checksum):
        statement = StatementSpec('duplicate_material_attachment',
                                   'SELECT 1 FROM attachments WHERE user_id=%s AND sha256=%s LIMIT 1')
        return db.query_one(statement, (user_id, checksum)) is not None

    @staticmethod
    def saved_mermaid(db, user_id, checksum):
        statement = StatementSpec('saved_mermaid_source', """SELECT id,filename FROM attachments
            WHERE user_id=%s AND sha256=%s AND content_type='text/x-mermaid' AND saved_at IS NOT NULL LIMIT 1""")
        return db.query_one(statement, (user_id, checksum))

    @staticmethod
    def store_attachment(db, values):
        statement = StatementSpec('store_attachment', """INSERT INTO attachments(id,user_id,filename,content_type,size,
            sha256,extracted_text,extraction_status,created_at,caption,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""")
        db.execute(statement, values)

    @staticmethod
    def initialize_attachment_details(db, user_id, identifier, path, visibility, visibility_override, saved_at):
        statement = StatementSpec('initial_attachment_details', """UPDATE attachments SET extraction_version=1,
            relative_path=%s,visibility=%s,visibility_override=%s,saved_at=%s WHERE user_id=%s AND id=%s""")
        db.execute(statement, (path, visibility, visibility_override, saved_at, user_id, identifier))

    @staticmethod
    def update_attachment_details(db, user_id, identifier, caption, visibility, override, stamp):
        statement = StatementSpec('update_attachment_details', """UPDATE attachments SET caption=%s,visibility=%s,
            visibility_override=%s,saved_at=coalesce(saved_at,%s),updated_at=%s WHERE user_id=%s AND id=%s""")
        db.execute(statement, (caption, visibility, override, stamp, stamp, user_id, identifier))

    @staticmethod
    def material_catalog(db, user_id, question, include_private):
        statement = StatementSpec('prompt_material_catalog', """SELECT id,filename,left(caption,300) AS caption,
            count(*) OVER () AS total FROM attachments
            WHERE user_id=%s AND (%s OR (visibility='public' AND saved_at IS NOT NULL))
            ORDER BY (strpos(lower(%s),lower(filename))>0 OR strpos(lower(filename),nullif(lower(%s),''))>0
                OR strpos(lower(%s),lower(id))>0) DESC NULLS LAST, created_at DESC,id LIMIT 12""")
        return db.query_all(statement, (user_id, include_private, question, question, question))

    @staticmethod
    def material_context(db, user_id, include_private):
        statement = StatementSpec('material_context', """SELECT id,filename,caption FROM attachments
            WHERE user_id=%s AND (%s OR (visibility='public' AND saved_at IS NOT NULL)) ORDER BY created_at DESC""")
        return db.query_all(statement, (user_id, include_private))

    @staticmethod
    def attachment_summaries(db, owners, ids=None):
        statement = StatementSpec('review_attachment_refs' if ids is not None else 'admin_attachment_inventory',
            f'SELECT user_id,{FilesRepository.attachment_fields} FROM attachments WHERE user_id=ANY(%s::text[])'
            + (' AND id=ANY(%s::text[])' if ids is not None else ' ORDER BY created_at DESC,id'))
        return [wire_row(row) for row in db.query_all(statement, (list(owners), list(ids)) if ids is not None else (list(owners),))]

    @staticmethod
    def message_refs(db, user_id, conversation_id, message_ids):
        statement = StatementSpec('conversation_message_file_refs', """SELECT
            links.message_id,f.id,f.filename,f.conversation_id,f.origin,f.expires_at,
            (SELECT a.id FROM attachments a WHERE a.user_id=f.user_id
                AND (a.id=f.promoted_id OR (f.sha256<>'' AND a.sha256=f.sha256))
                ORDER BY (a.id IS NOT DISTINCT FROM f.promoted_id) DESC,a.created_at,a.id LIMIT 1) AS promoted_id,
            f.content_type,f.size,-1 AS attachment_position
            FROM (
                SELECT user_id,message_id,file_id FROM chat_file_usages WHERE user_id=%s AND message_id=ANY(%s::bigint[])
                UNION SELECT user_id,generated_message_id,id FROM chat_files
                    WHERE user_id=%s AND conversation_id=%s AND generated_message_id=ANY(%s::bigint[])
            ) links JOIN chat_files f ON f.user_id=links.user_id AND f.id=links.file_id
            WHERE f.conversation_id=%s AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP)
            UNION ALL
            SELECT m.message_id,a.id,a.filename,NULL,'material',NULL,a.id,a.content_type,a.size,m.position
            FROM chat_message_materials m JOIN attachments a ON a.user_id=m.user_id AND a.id=m.attachment_id
            WHERE m.user_id=%s AND m.message_id=ANY(%s::bigint[])
            ORDER BY message_id,attachment_position,id""")
        rows = db.query_all(statement, (user_id, message_ids, user_id, conversation_id, message_ids,
                                        conversation_id, user_id, message_ids))
        return [wire_row(row) for row in rows]

    @staticmethod
    def chat_catalog(db, owner, conversation, offset):
        statement = StatementSpec('session_model_file_catalog', """SELECT id,filename,filename AS relative_path,
            left(description,300) AS description,content_type,animation_metadata,'chat' AS source,origin,size
            FROM chat_files WHERE user_id=%s AND conversation_id=%s AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
            ORDER BY created_at DESC,id LIMIT 20 OFFSET %s""")
        return db.query_all(statement, (owner, conversation, offset))

    @staticmethod
    def chat_originals(db, owner, conversation, ids, *, lock=False):
        statement = StatementSpec('owned_chat_originals_locked' if lock else 'owned_chat_originals',
            """SELECT * FROM chat_files WHERE user_id=%s AND conversation_id=%s AND id=ANY(%s::text[])
            AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)"""
            + (' ORDER BY id FOR SHARE' if lock else ''))
        return [wire_row(row) for row in db.query_all(statement, (owner, conversation, ids))]

    @staticmethod
    def chat_duplicate_candidates(db, owner, conversation, checksum):
        statement = StatementSpec('chat_duplicate_candidates', """SELECT id,size,sha256,md5 FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND (sha256=%s OR sha256='')
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)""")
        return db.query_all(statement, (owner, conversation, checksum))

    @staticmethod
    def chat_reference_count(db, owner, conversation):
        statement = StatementSpec('chat_reference_count', """SELECT count(*) AS total FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND referenced AND origin<>'attachment'
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)""")
        return db.query_one(statement, (owner, conversation))['total']

    @staticmethod
    def chat_selected(db, owner, conversation, ids=None):
        statement = StatementSpec('requested_chat_references' if ids is not None else 'persistent_chat_references',
            """SELECT * FROM chat_files WHERE user_id=%s AND conversation_id=%s AND referenced
            AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)"""
            + (' AND id=ANY(%s::text[])' if ids is not None else " AND origin<>'attachment' ORDER BY created_at,id LIMIT 5"))
        params = (owner, conversation, ids) if ids is not None else (owner, conversation)
        return [wire_row(row) for row in db.query_all(statement, params)]

    @staticmethod
    def store_chat_file(db, *, identifier, owner, conversation, filename, mime, size, extracted='', status,
                        created, origin, description, source_label, sha, md5='', referenced, parse_checked=False,
                        extraction_version=0, metadata='{}', animation_digest='', message_id=None, expiring=False):
        statement = StatementSpec('store_chat_file', """INSERT INTO chat_files(
            id,user_id,conversation_id,filename,content_type,size,extracted_text,extraction_status,created_at,
            origin,description,source_label,sha256,md5,referenced,parse_checked,extraction_version,
            animation_metadata,animation_digest,generated_message_id,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    CASE WHEN %s THEN CURRENT_TIMESTAMP + interval '7 days' END)""")
        db.execute(statement, (
            identifier, owner, conversation, filename, mime, size, extracted, status, created, origin,
            description, source_label, sha, md5, referenced, parse_checked, extraction_version, metadata,
            animation_digest, message_id, expiring,
        ))

    @staticmethod
    def delete_chat_file(db, owner, identifier):
        statement = StatementSpec('delete_owned_chat_file', 'DELETE FROM chat_files WHERE user_id=%s AND id=%s')
        db.execute(statement, (owner, identifier))

    @staticmethod
    def chat_digests(db, owner, identifier, sha, md5, *, promoted_id=None):
        statement = StatementSpec('save_chat_file_digests', """UPDATE chat_files SET sha256=%s,md5=%s,
            promoted_id=coalesce(%s,promoted_id) WHERE user_id=%s AND id=%s""")
        db.execute(statement, (sha, md5, promoted_id, owner, identifier))

    @staticmethod
    def set_attachment_animation(db, owner, identifier, metadata):
        statement = StatementSpec('set_attachment_animation', """UPDATE attachments SET animation_metadata=%s
            WHERE user_id=%s AND id=%s""")
        db.execute(statement, (metadata, owner, identifier))

    @staticmethod
    def set_chat_reference(db, owner, identifier, enabled):
        statement = StatementSpec('set_chat_file_reference', """UPDATE chat_files SET referenced=%s
            WHERE user_id=%s AND id=%s AND referenced IS DISTINCT FROM %s""")
        return db.execute(statement, (enabled, owner, identifier, enabled))

    @staticmethod
    def set_chat_description(db, owner, identifier, description):
        statement = StatementSpec('set_chat_file_description', """UPDATE chat_files SET description=%s
            WHERE user_id=%s AND id=%s AND description IS DISTINCT FROM %s""")
        return db.execute(statement, (description, owner, identifier, description))

    @staticmethod
    def link_message_material(db, owner, message_id, attachment_id, position):
        statement = StatementSpec('link_message_material', """INSERT INTO chat_message_materials
            (user_id,message_id,attachment_id,position) VALUES(%s,%s,%s,%s)
            ON CONFLICT(user_id,message_id,attachment_id) DO NOTHING""")
        db.execute(statement, (owner, message_id, attachment_id, position))

    @staticmethod
    def message_material_candidates(db, owner, identifiers, cutoff, *, public_only=False):
        statement = StatementSpec('owned_material_targets', """SELECT id,user_id,size,visibility,filename,
            relative_path,caption,content_type,sha256,animation_metadata,'profile' AS source,%s AS public_only
            FROM attachments WHERE user_id=%s AND (NOT %s OR is_public)
              AND (%s::text[] IS NULL OR id=ANY(%s::text[]))
              AND (%s::timestamptz IS NULL OR created_at<=%s::timestamptz)
            ORDER BY relative_path,filename,id""")
        return db.query_all(statement, (public_only, owner, public_only, identifiers, identifiers, cutoff, cutoff))

    @staticmethod
    def material_delivery_source(db, owner, identifier, cutoff):
        statement = StatementSpec('material_delivery_source', """SELECT id,filename,relative_path,size,sha256,
            content_type,animation_digest,animation_metadata FROM attachments WHERE user_id=%s AND id=%s
              AND (%s::timestamptz IS NULL OR created_at<=%s::timestamptz)""")
        return db.query_one(statement, (owner, identifier, cutoff, cutoff))

    @staticmethod
    def discover_chat_originals(db, owner, storage_owner, conversation, term, limit, offset, grants):
        base = """SELECT id,filename,left(description,300) AS description,content_type,
                   animation_metadata::jsonb->>'title' AS title,origin,'chat' AS source,created_at AS stamp,size
            FROM chat_files WHERE user_id=%s AND conversation_id=%s
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)"""
        if grants is not None:
            query = base + " AND (%s::jsonb->>chat_files.id)=chat_files.sha256"
            params = (storage_owner, conversation, grants)
        else:
            query = base + """ UNION ALL
                SELECT a.id,a.filename,left(a.caption,300),a.content_type,a.animation_metadata::jsonb->>'title',
                       'material','profile',links.stamp,a.size
                FROM (SELECT l.user_id,l.attachment_id,max(m.created_at) AS stamp
                      FROM avatar_workspace_messages(%s,%s,NULL,false) m
                      JOIN chat_message_materials l ON l.user_id=%s AND l.message_id=m.id
                      GROUP BY l.user_id,l.attachment_id) links
                JOIN attachments a ON a.user_id=links.user_id AND a.id=links.attachment_id"""
            params = (storage_owner, conversation, owner, conversation, owner)
        statement = StatementSpec('discover_granted_chat_files' if grants is not None else 'discover_chat_and_material_files',
            'WITH originals AS (' + query + """) SELECT id,filename,description,content_type,title,origin,source,size
            FROM originals WHERE strpos(lower(concat_ws(' ',filename,description,title,content_type,id)),lower(%s))>0
            ORDER BY stamp DESC,id LIMIT %s OFFSET %s""")
        return db.query_all(statement, (*params, term, limit, offset))

    @staticmethod
    def chat_list(db, viewer, storage_owner, conversation):
        statement = StatementSpec('list_workspace_files', """SELECT f.id,f.conversation_id,f.filename,f.content_type,
            f.size,f.created_at,f.description,f.origin,f.source_label,f.expires_at,f.referenced,f.animation_metadata,
            EXISTS(SELECT FROM chat_file_usages u WHERE u.user_id=f.user_id AND u.file_id=f.id) AS sent,
            (SELECT a.id FROM attachments a WHERE a.user_id=%s
                AND (a.id=f.promoted_id OR (f.sha256<>'' AND a.sha256=f.sha256))
                ORDER BY (a.id IS NOT DISTINCT FROM f.promoted_id) DESC,a.created_at,a.id LIMIT 1) AS promoted_id
            FROM chat_files f WHERE f.user_id=%s AND f.conversation_id=%s
              AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP) ORDER BY f.created_at,f.id""")
        return [wire_row(row) for row in db.query_all(statement, (viewer, storage_owner, conversation))]

    @staticmethod
    def history_references(db, owner, parent, conversation):
        statement = StatementSpec('verified_historical_chat_references', """WITH messages AS MATERIALIZED (
            SELECT id FROM avatar_workspace_messages(%s,%s,NULL,false))
            SELECT f.* FROM chat_files f WHERE f.user_id=%s AND f.conversation_id=%s AND f.referenced
              AND (f.expires_at IS NULL OR f.expires_at>CURRENT_TIMESTAMP)
              AND EXISTS(SELECT FROM messages m WHERE
                  m.id=f.generated_message_id OR EXISTS(SELECT FROM chat_file_usages u
                      WHERE u.user_id=f.user_id AND u.file_id=f.id AND u.message_id=m.id))
            ORDER BY f.created_at DESC LIMIT 5""")
        return [wire_row(row) for row in db.query_all(statement, (owner, conversation, owner, parent))]

    @staticmethod
    def session_materials(db, owner, conversation, ids, *, lock=False):
        statement = StatementSpec('session_originals_locked' if lock else 'session_originals', """WITH candidates AS MATERIALIZED (
                SELECT attachment_id,message_id FROM chat_message_materials
                WHERE user_id=%s AND attachment_id=ANY(%s::text[])"""
                + (' FOR SHARE' if lock else '') + """
            ), authorized AS MATERIALIZED (
                SELECT id FROM avatar_workspace_messages(%s,%s,ARRAY(SELECT DISTINCT message_id FROM candidates),%s)
            )
            SELECT a.id,a.filename,a.sha256,a.size,a.content_type,a.animation_metadata,
                'material' AS origin,'profile' AS source FROM attachments a
            WHERE a.user_id=%s AND EXISTS(SELECT FROM candidates c JOIN authorized m ON m.id=c.message_id
                WHERE c.attachment_id=a.id)"""
                + (' ORDER BY a.id FOR SHARE OF a' if lock else ''))
        return db.query_all(statement, (owner, ids, owner, conversation, lock, owner))

    @staticmethod
    def renamed_materials(db, owner, root):
        statement = StatementSpec('materials_in_renamed_folder', """SELECT a.id,a.relative_path,EXISTS(
            SELECT FROM material_folders f WHERE f.user_id=a.user_id AND f.caption<>'' AND
                (f.path=%s OR starts_with(f.path,%s||'/')) AND starts_with(a.relative_path,f.path||'/')
            ) AS description_path_changed
            FROM attachments a WHERE a.user_id=%s AND starts_with(a.relative_path,%s||'/')""")
        return db.query_all(statement, (root, root, owner, root))

    @staticmethod
    def entire_workspace(db, owner, conversation):
        statement = StatementSpec('workspace_all_files', 'SELECT * FROM chat_files WHERE user_id=%s AND conversation_id=%s')
        return [wire_row(row) for row in db.query_all(statement, (owner, conversation))]

    @staticmethod
    def reusable_chat_file(db, owner, conversation, filename, sha):
        statement = StatementSpec('reusable_chat_file', """SELECT id,referenced FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND filename=%s AND sha256=%s AND sha256<>''
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
            ORDER BY created_at,id LIMIT 1""")
        return db.query_one(statement, (owner, conversation, filename, sha))

    @staticmethod
    def retry_file_ids(db, owner, workspace, ids):
        statement = StatementSpec('retryable_workspace_files', """SELECT id FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND id=ANY(%s::text[]) AND referenced
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
            ORDER BY created_at,id LIMIT 5""")
        return [row['id'] for row in db.query_all(statement, (owner, workspace, ids))]

    @staticmethod
    def saved_generated_files(db, owner, workspace, ids):
        statement = StatementSpec('generated_workspace_files', """SELECT id,filename,sha256,size,
            animation_metadata::jsonb->>'html_mode' AS html_mode FROM chat_files WHERE user_id=%s AND conversation_id=%s AND origin='generated'
              AND (%s::text[] IS NULL OR id=ANY(%s::text[]))
              AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)""")
        return db.query_all(statement, (owner, workspace, ids, ids))

    @staticmethod
    def reusable_public_copy(db, owner, workspace, filename, sha, excluded):
        statement = StatementSpec('reusable_public_original_copy', """SELECT id FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND origin='reference' AND source_label='公开资料原件'
              AND filename=%s AND sha256=%s AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
              AND NOT (id=ANY(%s::text[])) ORDER BY created_at,id LIMIT 1""")
        return db.query_one(statement, (owner, workspace, filename, sha, excluded))

    @staticmethod
    def attachment_checksums(db, owner, ids):
        statement = StatementSpec('deleted_attachment_checksums', """SELECT DISTINCT sha256 FROM attachments
            WHERE user_id=%s AND id=ANY(%s::text[]) AND sha256<>''""")
        return [row['sha256'] for row in db.query_all(statement, (owner, ids))]

    @staticmethod
    def missing_parse_sources(db, owner, checksums):
        statement = StatementSpec('missing_model_parse_sources', """SELECT checksum FROM unnest(%s::text[]) AS sources(checksum)
            WHERE NOT EXISTS(SELECT FROM attachments WHERE user_id=%s AND sha256=sources.checksum)
              AND NOT EXISTS(SELECT FROM chat_files WHERE user_id=%s AND sha256=sources.checksum)""")
        return [row['checksum'] for row in db.query_all(statement, (sorted(checksums), owner, owner))]

    @staticmethod
    def linked_chat_files(db, keys):
        if not keys:
            return {}
        owners, ids = zip(*sorted(keys), strict=True)
        statement = StatementSpec('authorized_linked_file_rows', """SELECT f.* FROM chat_files f
            JOIN unnest(%s::text[],%s::text[]) AS wanted(owner,id) ON wanted.owner=f.user_id AND wanted.id=f.id""")
        return {(row['user_id'], row['id']): row for row in db.query_all(statement, (list(owners), list(ids)))}

    @staticmethod
    def mark_workspace_expiry(db, scopes):
        for table in ('chat_files', 'conversation_diagrams'):
            statement = StatementSpec(f'set_{table}_workspace_expiry', f"""UPDATE {table} SET expires_at=%s
                WHERE user_id=%s AND conversation_id=%s AND expires_at IS DISTINCT FROM %s""")
            db.executemany(statement, [(row['expires_at'], row['user_id'], row['conversation_id'], row['expires_at'])
                                       for row in scopes])

    @staticmethod
    def expired_chat_files(db):
        statement = StatementSpec('expired_chat_files_batch', """SELECT * FROM chat_files
            WHERE expires_at<=CURRENT_TIMESTAMP ORDER BY expires_at,user_id,id LIMIT 10 FOR UPDATE SKIP LOCKED""")
        return db.query_all(statement)

    @staticmethod
    def delete_expired_diagrams(db):
        statement = StatementSpec('remove_expired_diagrams', """WITH candidates AS (
            SELECT user_id,id FROM conversation_diagrams WHERE expires_at<=CURRENT_TIMESTAMP
            ORDER BY expires_at,user_id,id LIMIT 100 FOR UPDATE SKIP LOCKED)
            DELETE FROM conversation_diagrams d USING candidates c WHERE d.user_id=c.user_id AND d.id=c.id""")
        return db.execute(statement)

    @staticmethod
    def known_original_locations(db, kind, identifiers):
        if kind == 'chat_files':
            statement = StatementSpec('live_chat_original_locations', """SELECT id,user_id,conversation_id FROM chat_files
                WHERE id=ANY(%s::text[])""")
            return {row['id']: (row['user_id'], row['conversation_id']) for row in db.query_all(statement, (identifiers,))}
        if kind == 'attachments':
            statement = StatementSpec('live_attachment_original_locations', """SELECT id,user_id FROM attachments
                WHERE id=ANY(%s::text[])""")
            return {row['id']: (row['user_id'],) for row in db.query_all(statement, (identifiers,))}
        raise ValueError('Unsupported original collection')

    @staticmethod
    def collection_revision(db, user_id):
        row = FilesRepository.attachment_revision(db, user_id)
        return row['updated_at'] if row else None

    @staticmethod
    def thread_files(db, user_id, conversation_ids):
        statement = StatementSpec('chat_thread_file_rows', """SELECT * FROM chat_files
            WHERE user_id=%s AND conversation_id=ANY(%s::text[])""")
        return db.query_all(statement, (user_id, list(conversation_ids)))

    @staticmethod
    def delete_thread_diagrams(db, user_id, conversation_id):
        statement = StatementSpec('delete_chat_thread_diagrams', """DELETE FROM conversation_diagrams
            WHERE user_id=%s AND conversation_id=%s""")
        return db.execute(statement, (user_id, conversation_id))

    @staticmethod
    def selected_workspace_files(db, owner, workspace, granted):
        statement = StatementSpec('selected_shared_workspace_files', """SELECT * FROM chat_files
            WHERE user_id=%s AND conversation_id=%s AND referenced AND (expires_at IS NULL OR expires_at>CURRENT_TIMESTAMP)
              AND (origin NOT IN ('attachment','generated') OR id=ANY(%s::text[]))
            ORDER BY (origin='attachment') DESC,created_at DESC,id LIMIT 5""")
        return [wire_row(row) for row in db.query_all(statement, (owner, workspace, granted))]

    @staticmethod
    def collection_revisions(db, owners):
        statement = StatementSpec('file_collection_revisions', """
            SELECT user_id,updated_at FROM attachment_collections WHERE user_id=ANY(%s::text[])
        """)
        return {row['user_id']: row['updated_at'] for row in db.query_all(statement, (owners,))}

    @staticmethod
    def referenced_ids(db, owner, conversation):
        statement = StatementSpec('session_referenced_file_ids', """
            SELECT id FROM chat_files WHERE user_id=%s AND conversation_id=%s AND referenced
        """)
        return [row['id'] for row in db.query_all(statement, (owner, conversation))]

    @staticmethod
    def attachment_ids(db, owner):
        statement = StatementSpec('owner_profile_attachment_ids', 'SELECT id FROM attachments WHERE user_id=%s')
        return [row['id'] for row in db.query_all(statement, (owner,))]

    @staticmethod
    def published_attachment_catalog(db, owner, identifiers):
        statement = StatementSpec('published_attachment_catalog', """
            SELECT id,filename FROM attachments WHERE user_id=%s AND id=ANY(%s::text[])
              AND visibility='public' AND saved_at IS NOT NULL
        """)
        return db.query_all(statement, (owner, identifiers))

    @staticmethod
    def recent_material_deliveries(db, owner, conversation):
        statement = StatementSpec('conversation_recent_material_deliveries', """
            SELECT a.id AS file_id,a.filename,a.size FROM avatar_workspace_messages(%s,%s,NULL,false) m
            JOIN chat_message_materials l ON l.user_id=%s AND l.message_id=m.id
            JOIN attachments a ON a.user_id=l.user_id AND a.id=l.attachment_id
            ORDER BY m.id DESC,l.position LIMIT 20
        """)
        return db.query_all(statement, (owner, conversation, owner))
