"""Persistence for Soul build and private asset metadata."""
from avatar.contracts.db import StatementSpec


_LIST_ASSETS = StatementSpec('knowledge_list_assets', """
    SELECT * FROM knowledge_assets WHERE user_id = %s ORDER BY created_at DESC, id
""")
_REVIEW_SOURCE = StatementSpec('soul_review_source', """
    SELECT a.* FROM soul_builds b
    JOIN knowledge_assets a ON a.user_id = b.user_id AND a.id = %s
    WHERE b.user_id = %s AND b.id = %s AND b.status IN ('pending', 'approved', 'rejected')
      AND b.asset_ids::jsonb ? a.id
""")
_REVIEW_BUILD = StatementSpec('soul_review_build', """
    SELECT * FROM soul_builds WHERE user_id = %s AND id = %s
      AND status IN ('pending', 'approved', 'rejected')
""")
_REVIEW_OWNER = StatementSpec('soul_review_owner', 'SELECT user_id FROM soul_builds WHERE id=%s')
_REVIEW_ASSETS = StatementSpec('soul_review_assets', """
    SELECT id, filename, mime, caption FROM knowledge_assets
    WHERE user_id = %s AND id = ANY(%s::text[])
""")
_ASSET_EXISTS = StatementSpec('soul_asset_exists', '''
    SELECT 1 FROM knowledge_assets WHERE user_id = %s AND id = %s
''')
_ASSET_LOCATIONS = StatementSpec('soul_asset_locations', '''
    SELECT id,user_id FROM knowledge_assets WHERE id=ANY(%s::text[])
''')


def knowledge_original_locations(db,ids):
    return {row['id']:(row['user_id'],) for row in db.query_all(_ASSET_LOCATIONS,(ids,))}


_INSERT_BUILD = StatementSpec('soul_insert_build', """
    INSERT INTO soul_builds
       (id,user_id,prompt,asset_ids,profile_snapshot,profile_revision,status,stage,
        created_at,updated_at,interview_rounds,asset_captions,question_plan,followup_rounds,
        parent_build,document,chat_samples,rebuild)
    VALUES (%s,%s,%s,%s,%s,%s,'queued','等待后台构建',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
""")


class KnowledgeRepository:
    @staticmethod
    def asset_exists(db, user_id, identifier):
        return db.query_one(_ASSET_EXISTS, (user_id, identifier)) is not None

    @staticmethod
    def asset(db, user_id, identifier):
        statement = StatementSpec('knowledge_asset', """
            SELECT * FROM knowledge_assets WHERE user_id=%s AND id=%s
        """)
        return db.query_one(statement, (user_id,identifier))

    @staticmethod
    def file_path_conflict(db, user_id, paths, exclude_id=''):
        statement = StatementSpec('knowledge_asset_path_conflict', """
            SELECT 1 FROM knowledge_assets WHERE user_id=%s AND id<>%s
              AND coalesce(nullif(relative_path,''),filename)=ANY(%s::text[]) LIMIT 1
        """)
        return db.query_one(statement, (user_id,exclude_id,paths)) is not None

    @staticmethod
    def existing_folders(db, user_id, paths):
        statement = StatementSpec('knowledge_selected_folders', """
            SELECT path FROM knowledge_folders WHERE user_id=%s AND path=ANY(%s::text[])
        """)
        return {row['path'] for row in db.query_all(statement, (user_id,paths))}

    @staticmethod
    def folder_count(db, user_id):
        statement = StatementSpec('knowledge_folder_count', """
            SELECT count(*) AS count FROM knowledge_folders WHERE user_id=%s
        """)
        return db.query_one(statement, (user_id,))['count']

    @staticmethod
    def add_folders(db, user_id, paths):
        statement = StatementSpec('knowledge_create_folders', """
            INSERT INTO knowledge_folders(user_id,path)
            SELECT %s,path FROM unnest(%s::text[]) AS wanted(path)
        """)
        db.execute(statement, (user_id,paths))

    @staticmethod
    def folder_caption_map(db, user_id, paths):
        statement = StatementSpec('knowledge_folder_captions', """
            SELECT path,caption FROM knowledge_folders WHERE user_id=%s AND path=ANY(%s::text[])
        """)
        return {row['path']:row['caption'] for row in db.query_all(statement, (user_id,paths))}

    @staticmethod
    def folder(db, user_id, path):
        statement = StatementSpec('knowledge_folder', """
            SELECT path,caption FROM knowledge_folders WHERE user_id=%s AND path=%s
        """)
        return db.query_one(statement, (user_id,path))

    @staticmethod
    def selected_folders(db, user_id, roots):
        statement = StatementSpec('knowledge_folder_subtrees', """
            SELECT path FROM knowledge_folders WHERE user_id=%s AND
                (path=ANY(%s::text[]) OR EXISTS (SELECT 1 FROM unnest(%s::text[]) root(path)
                WHERE starts_with(knowledge_folders.path,root.path||'/')))
        """)
        return {row['path'] for row in db.query_all(statement, (user_id,roots,roots))}

    @staticmethod
    def selected_files(db, user_id, ids, roots):
        statement = StatementSpec('selected_knowledge_assets', """
            SELECT id,relative_path FROM knowledge_assets WHERE user_id=%s AND (id=ANY(%s::text[]) OR EXISTS (
                SELECT FROM unnest(%s::text[]) root(path) WHERE starts_with(relative_path,root.path||'/')))
        """)
        return db.query_all(statement, (user_id,ids,roots))

    @staticmethod
    def storage_budget(db, user_id):
        statement = StatementSpec('soul_asset_storage_budget', """
            SELECT coalesce(sum(size) FILTER (WHERE source_attachment_id=''),0)::bigint AS used,
                   coalesce(max(size),0) AS largest FROM knowledge_assets WHERE user_id=%s
        """)
        return db.query_one(statement, (user_id,))

    @staticmethod
    def same_asset(db,user_id,checksum):
        statement = StatementSpec('soul_existing_asset_checksum', """
            SELECT * FROM knowledge_assets WHERE user_id=%s AND sha256=%s
        """)
        return db.query_one(statement, (user_id,checksum))

    @staticmethod
    def insert_asset(db, *, identifier, user_id, filename, mime, size, checksum, kind, caption, relative_path,
                     source_attachment_id):
        statement = StatementSpec('soul_insert_asset', """
            INSERT INTO knowledge_assets(id,user_id,filename,mime,size,sha256,kind,caption,created_at,
                                         relative_path,source_attachment_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,%s,%s)
        """)
        db.execute(statement, (identifier,user_id,filename,mime,size,checksum,kind,caption,relative_path,source_attachment_id))

    @staticmethod
    def set_caption(db,user_id,identifier,caption):
        statement = StatementSpec('soul_asset_caption', """
            UPDATE knowledge_assets SET caption=%s WHERE user_id=%s AND id=%s
        """)
        db.execute(statement, (caption,user_id,identifier))

    @staticmethod
    def assets_in_use(db,user_id,ids):
        statement = StatementSpec('soul_assets_referenced', """
            SELECT 1 FROM soul_builds WHERE user_id=%s AND asset_ids::jsonb ?| %s::text[]
              AND status IN ('queued','running','waiting_user','ready','pending') LIMIT 1
        """)
        return db.query_one(statement, (user_id,ids)) is not None

    @staticmethod
    def delete_selection(db,user_id,ids,folders):
        delete_assets = StatementSpec('soul_remove_assets', """
            DELETE FROM knowledge_assets WHERE user_id=%s AND id=ANY(%s::text[])
        """)
        delete_folders = StatementSpec('soul_remove_folders', """
            DELETE FROM knowledge_folders WHERE user_id=%s AND path=ANY(%s::text[])
        """)
        db.execute(delete_assets, (user_id,ids))
        db.execute(delete_folders, (user_id,folders))

    @staticmethod
    def move_folder(db,user_id,path,target):
        update_folders = StatementSpec('soul_move_folder_tree', """
            UPDATE knowledge_folders SET path=%s||substr(path,%s)
            WHERE user_id=%s AND (path=%s OR starts_with(path,%s))
        """)
        update_assets = StatementSpec('soul_move_folder_assets', """
            UPDATE knowledge_assets SET relative_path=%s||substr(relative_path,%s)
            WHERE user_id=%s AND starts_with(relative_path,%s)
        """)
        db.execute(update_folders, (target,len(path)+1,user_id,path,path+'/'))
        db.execute(update_assets, (target,len(path)+1,user_id,path+'/'))

    @staticmethod
    def assets(db, user_id):
        return db.query_all(_LIST_ASSETS, (user_id,))

    @staticmethod
    def review_source(db, user_id, identifier, asset_id):
        return db.query_one(_REVIEW_SOURCE, (asset_id, user_id, identifier))

    @staticmethod
    def review_owner(db, identifier):
        row = db.query_one(_REVIEW_OWNER, (identifier,))
        return row['user_id'] if row else None

    @staticmethod
    def review_build(db, user_id, identifier):
        return db.query_one(_REVIEW_BUILD, (user_id, identifier))

    @staticmethod
    def review_assets(db, user_id, ids):
        return db.query_all(_REVIEW_ASSETS, (user_id, ids))

    @staticmethod
    def insert_build(db, values):
        db.execute(_INSERT_BUILD, values)


_QUEUE_DEPTH = StatementSpec('soul_queue_depth', """
    SELECT count(*) FILTER (WHERE status='queued') AS queued,
           count(*) FILTER (WHERE status='running') AS running
    FROM soul_builds WHERE status IN ('queued','running')
""")


def soul_queue_depth(db):
    return {'soul': db.query_one(_QUEUE_DEPTH)}


_ACTIVE_SOUL_OWNERS = StatementSpec('active_soul_owners', """
    SELECT user_id FROM active_souls
""")


def active_soul_owners(db):
    return [row['user_id'] for row in db.query_all(_ACTIVE_SOUL_OWNERS)]


_PROJECT_REFERENCES = StatementSpec('soul_project_references', """
    SELECT id,origin,memory_tree,memory_fingerprint FROM soul_builds WHERE user_id=%s
""")


def project_references(db, user_id):
    return db.query_all(_PROJECT_REFERENCES, (user_id,))


_APPROVED_STYLE = StatementSpec('approved_soul_style', """
    SELECT * FROM avatar_approved_soul_style(%s,%s)
""")
_AUTO_STYLE_ADVANCE = StatementSpec('soul_automatic_style_descendant', """
    WITH RECURSIVE lineage AS (
        SELECT id,checksum,body_hash,parent_build,origin,auto_learned
        FROM avatar_approved_soul_style(%s,%s) WHERE %s::text IS NOT NULL
        UNION
        SELECT b.id,b.checksum,b.body_hash,b.parent_build,b.origin,b.auto_learned
        FROM lineage head CROSS JOIN LATERAL avatar_approved_soul_style(%s,head.parent_build) b
        WHERE head.id IS DISTINCT FROM %s::text AND head.parent_build<>''
          AND ((head.origin='model_refresh' AND head.body_hash=b.body_hash) OR
               (head.origin='learning' AND head.auto_learned))
    )
    SELECT 1 FROM lineage b WHERE (b.id=%s AND b.checksum=%s)
       OR (%s::text IS NULL AND b.parent_build='' AND b.origin='learning' AND b.auto_learned)
    LIMIT 1
""")


def approved_style_row(db, user_id, build_id=None):
    return db.query_one(_APPROVED_STYLE, (user_id,build_id))


def auto_style_advance(db, owner, previous, checksum, current):
    """Allow only approved automatic descendants of the original, intact style."""
    return db.query_one(_AUTO_STYLE_ADVANCE,(owner,current,current,owner,previous,previous,checksum,previous)) is not None


_LEARNING_ENABLE = StatementSpec('soul_learning_enable_existing', """
    INSERT INTO style_learning_settings(user_id,conversation_id,conversation_ref_id,enabled,last_message_id,updated_at)
    SELECT %s,conversation_id,conversation_id,%s,0,CURRENT_TIMESTAMP
    FROM (VALUES (%s::text)) wanted(conversation_id)
    ON CONFLICT(user_id,conversation_id) DO UPDATE
    SET enabled=excluded.enabled,conversation_ref_id=excluded.conversation_ref_id,updated_at=excluded.updated_at
""")
_LEARNING_CREATE = StatementSpec('soul_learning_add_settings', """
    INSERT INTO style_learning_settings(user_id,conversation_id,conversation_ref_id,enabled,last_message_id,updated_at)
    SELECT %s,conversation_id,conversation_id,false,0,CURRENT_TIMESTAMP
    FROM unnest(%s::text[]) wanted(conversation_id)
    ON CONFLICT(user_id,conversation_id) DO UPDATE SET conversation_ref_id=excluded.conversation_ref_id
    WHERE style_learning_settings.conversation_ref_id IS NULL
""")
_LEARNING_SETTINGS = StatementSpec('soul_learning_read_cursors', """
    SELECT conversation_id,last_message_id FROM style_learning_settings
    WHERE user_id=%s AND conversation_ref_id IS NOT NULL
      AND ((%s AND enabled) OR (NOT %s AND conversation_id=ANY(%s::text[])))
""")
_LEARNING_RESET = StatementSpec('soul_learning_reset_settings', """
    UPDATE style_learning_settings SET enabled=false,updated_at=CURRENT_TIMESTAMP WHERE user_id=%s AND enabled
""")
_LEARNING_STATUS = StatementSpec('soul_learning_status', """
    SELECT (SELECT enabled FROM style_learning_settings WHERE user_id=%s AND conversation_ref_id IS NOT NULL AND conversation_id=%s) AS enabled,
           (SELECT updated_at FROM style_learning_memory WHERE user_id=%s) AS learned_at,
           (SELECT to_jsonb(last) FROM (
                SELECT b.id,b.status,b.stage,b.error,b.updated_at
                FROM style_learning_runs r JOIN soul_builds b ON (b.user_id,b.id)=(r.user_id,r.build_ref_id)
                WHERE r.user_id=%s AND r.sources::jsonb @> jsonb_build_array(jsonb_build_object('conversation_id',%s::text))
                ORDER BY r.created_at DESC LIMIT 1
            ) last) AS last
""")
_CANCEL_LEARNING = StatementSpec('soul_learning_cancel_disabled', """
    WITH canceled AS (
        UPDATE soul_builds b SET status='canceled',stage='已停用自动学习',updated_at=CURRENT_TIMESTAMP
        FROM style_learning_runs r
        WHERE b.user_id=%s AND (b.user_id,b.id)=(r.user_id,r.build_ref_id) AND r.mode='auto'
          AND r.sources::jsonb @> jsonb_build_array(jsonb_build_object('conversation_id',%s::text))
          AND b.status IN ('queued','running')
        RETURNING b.user_id,b.id
    )
    UPDATE style_learning_runs r SET samples='[]' FROM canceled c
    WHERE (r.user_id,r.build_ref_id)=(c.user_id,c.id)
""")


def configure_learning(db,user_id,identifier,enabled):
    db.execute(_LEARNING_ENABLE,(user_id,enabled,identifier))
    if not enabled:
        db.execute(_CANCEL_LEARNING,(user_id,identifier))


def learning_cursors(db,user_id,selected,automatic):
    if selected:
        db.execute(_LEARNING_CREATE,(user_id,selected))
    return {row['conversation_id']:row['last_message_id']
            for row in db.query_all(_LEARNING_SETTINGS,(user_id,automatic,automatic,selected))}


def learning_status(db,user_id,identifier):
    return db.query_one(_LEARNING_STATUS,(user_id,identifier,user_id,user_id,identifier))


def reset_learning(db,user_id):
    db.execute(_LEARNING_RESET,(user_id,))


_MEDIA_ASSETS = StatementSpec('soul_media_assets', """
    SELECT * FROM knowledge_assets WHERE user_id=%s AND id=ANY(%s::text[]) AND starts_with(mime,'image/')
""")
_VISUAL_ASSETS = StatementSpec('soul_visual_assets', """
    SELECT id,filename,mime FROM knowledge_assets WHERE user_id=%s AND id=ANY(%s::text[])
""")
_PENDING_BUILD = StatementSpec('soul_pending_builds', """
    SELECT id,user_id FROM (
        SELECT id,user_id,created_at,row_number() OVER(PARTITION BY user_id ORDER BY created_at,id) AS rank
        FROM soul_builds WHERE status='queued' AND NOT (user_id=ANY(%s::text[]))
    ) WHERE rank=1 ORDER BY created_at,id LIMIT %s
""")
_PICK_BUILD = StatementSpec('soul_pick_build', """
    SELECT b.id,b.user_id FROM soul_builds b
    WHERE b.status='queued' AND (%s::text IS NULL OR b.id=%s) AND (%s::text IS NULL OR b.user_id=%s)
      AND NOT EXISTS (SELECT 1 FROM soul_builds r WHERE r.user_id=b.user_id AND r.status='running')
    ORDER BY b.created_at,b.id LIMIT 1 FOR UPDATE SKIP LOCKED
""")
_OWNER_CLAIM_LOCK = StatementSpec('soul_owner_claim_lock', """
    SELECT pg_try_advisory_xact_lock(hashtextextended(current_schema()||':soul_claim:'||%s,0)) AS locked
""")
_CLAIM_BUILD = StatementSpec('soul_claim_build', """
    UPDATE soul_builds b SET status='running',progress=2,stage='准备构建',updated_at=CURRENT_TIMESTAMP
    WHERE (b.user_id,b.id)=(%s,%s) AND b.status='queued'
      AND NOT EXISTS (SELECT 1 FROM soul_builds r WHERE r.user_id=b.user_id AND r.status='running')
    RETURNING b.*
""")
_RECOVER_BUILDS = StatementSpec('soul_recover_builds', """
    UPDATE soul_builds SET status='failed',stage='构建中断',
        error='服务重启中断构建，请手动重建；未自动重试收费请求',updated_at=CURRENT_TIMESTAMP
    WHERE status='running'
""")
_CLEAR_STOPPED_LEARNING = StatementSpec('soul_clear_stopped_learning', """
    UPDATE style_learning_runs r SET samples='[]' WHERE r.samples<>'[]' AND EXISTS (
        SELECT 1 FROM soul_builds b WHERE (b.user_id,b.id)=(r.user_id,r.build_ref_id)
          AND b.status IN ('failed','canceled')
    )
""")


def media_assets(db,user_id,identifiers):
    return db.query_all(_MEDIA_ASSETS,(user_id,identifiers))


def visual_assets(db,user_id,identifiers):
    return db.query_all(_VISUAL_ASSETS,(user_id,identifiers))


def pending_builds(db,owners,capacity):
    return db.query_all(_PENDING_BUILD,(owners,capacity))


def claim_build(db,identifier,user_id):
    picked = db.query_one(_PICK_BUILD,(identifier,identifier,user_id,user_id))
    if picked is None or not db.query_one(_OWNER_CLAIM_LOCK,(picked['user_id'],))['locked']:
        return None
    return db.query_one(_CLAIM_BUILD,(picked['user_id'],picked['id']))


def recover_builds(db):
    db.execute(_RECOVER_BUILDS)
    db.execute(_CLEAR_STOPPED_LEARNING)


_REVIEW_DECISION = StatementSpec('soul_review_decision', """
    UPDATE soul_builds SET status=%s,stage=%s,reviewer=%s,reason=%s,
        reviewed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND status='pending'
""")
_ACTIVATE = StatementSpec('soul_activate', """
    INSERT INTO active_souls(user_id,build_id) VALUES(%s,%s)
    ON CONFLICT(user_id) DO UPDATE SET build_id=excluded.build_id,version=active_souls.version+1
""")
_REFRESH_LEARNING_DOCUMENT = StatementSpec('soul_refresh_learning_document', """
    UPDATE style_learning_memory SET document=%s,updated_at=CURRENT_TIMESTAMP WHERE user_id=%s
""")
_REVISE_COLUMNS = frozenset((
    'id','user_id','prompt','asset_ids','profile_snapshot','profile_revision','status','progress','stage',
    'notes','document','error','reviewer','reason','created_at','updated_at','reviewed_at','interview_rounds',
    'interview','observations','phase','asset_captions','question_plan','interview_observations',
    'analyzed_answers','bank_answers','followup_rounds','parent_build','origin','memory_context',
    'memory_fingerprint','memory_tree','chat_samples','rebuild',
))


def finish_review(db, owner, identifier, *, approve, reviewer, reason, document):
    status, stage = ('approved','审核通过') if approve else ('rejected','审核退回')
    db.execute(_REVIEW_DECISION, (status,stage,reviewer,reason,owner,identifier))
    if approve:
        db.execute(_ACTIVATE,(owner,identifier))
        db.execute(_REFRESH_LEARNING_DOCUMENT,(document,owner))


def revise_build(db, owner, identifier, values, *, create):
    if not values.keys() <= _REVISE_COLUMNS:
        raise ValueError('Unexpected Soul build fields')
    if create:
        columns = ','.join(values)
        placeholders = ','.join(['%s'] * len(values))
        statement = StatementSpec('soul_revise_fork', f'INSERT INTO soul_builds ({columns}) VALUES ({placeholders})')
        db.execute(statement, tuple(values.values()))
    else:
        changes = ','.join(f'{key}=%s' for key in values)
        statement = StatementSpec('soul_revise_update', f'UPDATE soul_builds SET {changes} WHERE user_id=%s AND id=%s')
        db.execute(statement, (*values.values(),owner,identifier))


_OWN_BUILD = StatementSpec('soul_owned_build', """
    SELECT * FROM soul_builds WHERE user_id=%s AND id=%s
""")
_OWN_BUILD_LOCK = StatementSpec('soul_owned_build_lock', _OWN_BUILD.sql + ' FOR UPDATE')
_ACTIVE_BUILD = StatementSpec('soul_owned_active_build', """
    SELECT b.* FROM active_souls a JOIN soul_builds b ON (a.user_id,a.build_id)=(b.user_id,b.id)
    WHERE a.user_id=%s
""")
_HAS_OPEN_BUILD = StatementSpec('soul_open_build', """
    SELECT 1 FROM soul_builds WHERE user_id=%s AND status IN ('queued','running','waiting_user','ready','pending') LIMIT 1
""")
_USER_BUILD_COUNT = StatementSpec('soul_user_build_bounded_count', """
    SELECT count(*) AS total FROM (
        SELECT 1 FROM soul_builds WHERE user_id=%s AND origin NOT IN ('learning','model_refresh') LIMIT 100
    ) queued
""")
_OWN_ASSETS = StatementSpec('soul_exact_owned_assets', """
    SELECT * FROM knowledge_assets WHERE user_id=%s AND id=ANY(%s::text[])
""")
_RETRY_BUILD = StatementSpec('soul_retry_build', """
    UPDATE soul_builds SET status='queued',error='',stage=%s,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND status='failed'
""")
_CANCEL_BUILD = StatementSpec('soul_cancel_build', """
    UPDATE soul_builds SET status='canceled',stage='已取消',updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND status IN ('queued','running','waiting_user','ready','pending')
""")
_CLEAR_LEARNING_SAMPLES = StatementSpec('soul_clear_canceled_samples', """
    UPDATE style_learning_runs SET samples='[]' WHERE user_id=%s AND build_id=%s
""")
_SAVE_ANSWERS = StatementSpec('soul_questionnaire_draft', """
    UPDATE soul_builds SET bank_answers=%s,updated_at=%s WHERE user_id=%s AND id=%s
""")
_SUBMIT_ANSWERS = StatementSpec('soul_questionnaire_submit', """
    UPDATE soul_builds SET bank_answers=%s,interview=%s,phase='followup',status='queued',
        stage='题库已完成，准备模型补充提问',interview_observations='[]',analyzed_answers=0,updated_at=%s
    WHERE user_id=%s AND id=%s
""")
_SAVE_INTERVIEW = StatementSpec('soul_interview_answer', """
    UPDATE soul_builds SET interview=%s,phase=%s,status='queued',stage='已收到补充，等待继续分析',
        error='',reviewer=NULL,reason='',reviewed_at=NULL,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s
""")
_SUBMIT_REVIEW = StatementSpec('soul_submit_review', """
    UPDATE soul_builds SET status='pending',stage='等待管理员审核',updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s
""")
_UPDATE_MEMORY = StatementSpec('soul_update_memory_tree', """
    UPDATE soul_builds SET memory_tree=%s WHERE user_id=%s AND id=%s
""")
_DELETE_LEARNING_RUN = StatementSpec('soul_delete_learning_run', """
    DELETE FROM style_learning_runs WHERE user_id=%s AND build_id=%s
""")
_DELETE_BUILD = StatementSpec('soul_delete_build', """
    DELETE FROM soul_builds WHERE user_id=%s AND id=%s
""")
_DELETE_HISTORICAL = StatementSpec('soul_delete_historical_builds', """
    DELETE FROM soul_builds b WHERE b.user_id=%s AND b.origin!='learning'
      AND b.status NOT IN ('queued','running','waiting_user','ready','pending')
      AND NOT EXISTS (SELECT 1 FROM active_souls a WHERE (a.user_id,a.build_id)=(b.user_id,b.id))
    RETURNING b.id,b.origin,b.memory_tree
""")
_DEACTIVATE = StatementSpec('soul_deactivate', 'DELETE FROM active_souls WHERE user_id=%s')
_CLEAR_ASSET_UPDATES = StatementSpec('soul_clear_asset_updates', """
    DELETE FROM knowledge_asset_updates WHERE user_id=%s
""")


def owned_build(db,user_id,identifier,*,lock=False):
    return db.query_one(_OWN_BUILD_LOCK if lock else _OWN_BUILD,(user_id,identifier))


def current_build(db,user_id):
    return db.query_one(_ACTIVE_BUILD,(user_id,))


def has_open_build(db,user_id):
    return db.query_one(_HAS_OPEN_BUILD,(user_id,)) is not None


def build_limit_reached(db,user_id):
    return db.query_one(_USER_BUILD_COUNT,(user_id,))['total']>=100


def owned_assets(db,user_id,ids):
    return db.query_all(_OWN_ASSETS,(user_id,ids)) if ids else []


def retry_build(db,user_id,identifier,stage):
    db.execute(_RETRY_BUILD,(stage,user_id,identifier))


def cancel_build(db,user_id,identifier):
    if not db.execute(_CANCEL_BUILD,(user_id,identifier)):
        return False
    db.execute(_CLEAR_LEARNING_SAMPLES,(user_id,identifier))
    return True


def questionnaire_answers(db,user_id,identifier,answers,stamp,*,interview=None):
    if interview is None:
        db.execute(_SAVE_ANSWERS,(answers,stamp,user_id,identifier))
    else:
        db.execute(_SUBMIT_ANSWERS,(answers,interview,stamp,user_id,identifier))


def interview_answer(db,user_id,identifier,interview,phase):
    db.execute(_SAVE_INTERVIEW,(interview,phase,user_id,identifier))


def submit_review(db,user_id,identifier):
    db.execute(_SUBMIT_REVIEW,(user_id,identifier))


def update_memory_tree(db,user_id,identifier,memory):
    db.execute(_UPDATE_MEMORY,(memory,user_id,identifier))


def delete_build(db,user_id,identifier):
    db.execute(_DELETE_LEARNING_RUN,(user_id,identifier))
    db.execute(_DELETE_BUILD,(user_id,identifier))


def delete_historical_builds(db,user_id):
    return db.query_all(_DELETE_HISTORICAL,(user_id,))


def deactivate(db,user_id):
    db.execute(_DEACTIVATE,(user_id,))
    db.execute(_CLEAR_ASSET_UPDATES,(user_id,))


_RECENT_REFRESH = StatementSpec('soul_recent_index_refresh', """
    SELECT id,status,memory_tree,parent_build FROM soul_builds
    WHERE user_id=%s AND origin='model_refresh' AND status IN ('queued','running')
    ORDER BY (status='queued') DESC,created_at DESC LIMIT 1
""")
_FINISH_REFRESH = StatementSpec('soul_finish_index_refresh', """
    UPDATE soul_builds SET status='approved',progress=100,stage='索引重构完成，已自动通过',
        reason='沿用已获批的原输入与风格',reviewed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND id=%s AND status='running'
""")
_SWITCH_ACTIVE = StatementSpec('soul_switch_active_version', """
    UPDATE active_souls SET build_id=%s,version=version+1 WHERE user_id=%s AND build_id=%s
""")
_ASSET_NAMES = StatementSpec('knowledge_asset_names', """
    SELECT id,filename FROM knowledge_assets WHERE user_id=%s ORDER BY created_at,id
""")


def recent_refresh(db,user_id):
    return db.query_one(_RECENT_REFRESH,(user_id,))


def finish_refresh(db,user_id,identifier,parent_build):
    if not db.execute(_FINISH_REFRESH,(user_id,identifier)):
        return False
    if not db.execute(_SWITCH_ACTIVE,(identifier,user_id,parent_build)):
        raise RevisionChanged('当前 Soul 已变化，未替换已生效版本')
    return True


class RevisionChanged(ValueError):
    pass


def owned_asset_names(db,user_id):
    return db.query_all(_ASSET_NAMES,(user_id,))


_DETACH_SOURCE = StatementSpec('soul_detach_source_attachments', """
    UPDATE knowledge_assets SET source_attachment_id=''
    WHERE user_id=%s AND source_attachment_id=ANY(%s::text[])
""")


def detach_source_attachments(db,user_id,ids):
    if ids:
        db.execute(_DETACH_SOURCE,(user_id,ids))


_TOUCH_COLLECTION = StatementSpec('soul_touch_knowledge_collection', """
    INSERT INTO knowledge_collections(user_id,updated_at) VALUES(%s,%s)
    ON CONFLICT(user_id) DO UPDATE SET updated_at=excluded.updated_at
""")
_QUEUE_ASSET_CHANGE = StatementSpec('soul_asset_changed', """
    INSERT INTO knowledge_asset_updates(user_id,revision,error,updated_at)
    SELECT %s,%s,'',%s WHERE EXISTS(SELECT 1 FROM active_souls WHERE user_id=%s)
    ON CONFLICT(user_id) DO UPDATE SET revision=excluded.revision,error='',attempts=0,updated_at=excluded.updated_at
""")
_COLLECTION_STAMP = StatementSpec('soul_collection_stamp', """
    SELECT updated_at FROM knowledge_collections WHERE user_id=%s
""")
_FOLDERS = StatementSpec('soul_knowledge_folders', """
    SELECT path,caption FROM knowledge_folders WHERE user_id=%s ORDER BY path
""")
_PENDING_ASSET_CHANGE = StatementSpec('soul_asset_change_status', """
    SELECT error,NOT EXISTS(SELECT 1 FROM soul_builds b WHERE b.user_id=q.user_id AND
         b.status IN ('waiting_user','ready','pending')) AS runnable FROM knowledge_asset_updates q WHERE q.user_id=%s
""")
_FOLDER_CAPTION = StatementSpec('soul_knowledge_folder_caption', """
    UPDATE knowledge_folders SET caption=%s WHERE user_id=%s AND path=%s AND (%s OR caption='')
""")
_MOVE_ASSET = StatementSpec('soul_knowledge_asset_rename', """
    UPDATE knowledge_assets SET filename=%s,relative_path=%s WHERE user_id=%s AND id=%s
""")
_ASSET_SYNC_READY = StatementSpec('soul_asset_sync_ready', """
    SELECT q.* FROM knowledge_asset_updates q WHERE q.attempts<%s
      AND (NOT EXISTS(SELECT 1 FROM active_souls a WHERE a.user_id=q.user_id) OR NOT EXISTS (
        SELECT 1 FROM soul_builds b WHERE b.user_id=q.user_id
          AND b.status IN ('queued','running','waiting_user','ready','pending')))
      AND q.updated_at<=CURRENT_TIMESTAMP-(CASE WHEN q.attempts=0 THEN 3 ELSE 15*q.attempts*q.attempts END)*interval '1 second'
    ORDER BY q.updated_at LIMIT 128
""")
_ASSET_SYNC_LOCK = StatementSpec('soul_asset_sync_lock', """
    SELECT 1 FROM knowledge_asset_updates
    WHERE user_id=%s AND revision=%s AND attempts=%s FOR UPDATE SKIP LOCKED
""")
_FINISH_ASSET_SYNC = StatementSpec('soul_asset_sync_done', """
    DELETE FROM knowledge_asset_updates WHERE user_id=%s AND revision=%s
""")
_ASSET_SYNC_ERROR = StatementSpec('soul_asset_sync_error', """
    UPDATE knowledge_asset_updates SET error=%s,attempts=%s,updated_at=CURRENT_TIMESTAMP
    WHERE user_id=%s AND revision=%s AND attempts=%s
""")


def touch_knowledge(db,user_id,stamp,revision=None):
    db.execute(_TOUCH_COLLECTION,(user_id,stamp))
    if revision:
        db.execute(_QUEUE_ASSET_CHANGE,(user_id,revision,stamp,user_id))


def collection_stamp(db,user_id):
    row=db.query_one(_COLLECTION_STAMP,(user_id,))
    return row['updated_at'] if row else ''


def knowledge_folders(db,user_id):
    return db.query_all(_FOLDERS,(user_id,))


def pending_asset_change(db,user_id):
    return db.query_one(_PENDING_ASSET_CHANGE,(user_id,))


def folder_caption(db,user_id,path,caption,*,override=True):
    db.execute(_FOLDER_CAPTION,(caption,user_id,path,override))


def rename_asset(db,user_id,identifier,filename,relative_path):
    db.execute(_MOVE_ASSET,(filename,relative_path,user_id,identifier))


def due_asset_sync(db,max_attempts):
    return db.query_all(_ASSET_SYNC_READY,(max_attempts,))


def claim_asset_sync(db,request):
    return db.query_one(_ASSET_SYNC_LOCK,(request['user_id'],request['revision'],request['attempts'])) is not None


def finish_asset_sync(db,request):
    db.execute(_FINISH_ASSET_SYNC,(request['user_id'],request['revision']))


def asset_sync_error(db,request,message,attempts):
    db.execute(_ASSET_SYNC_ERROR,(message,attempts,request['user_id'],request['revision'],request['attempts']))


_BUILD_DETAIL = StatementSpec('soul_build_detail', """
    SELECT id,status,origin,prompt,updated_at,created_at,stage,progress,error,reason,phase,
        asset_ids,interview_rounds,document,interview,question_plan,bank_answers FROM soul_builds
    WHERE user_id=%s AND id=%s
""")
_BUILD_SUMMARIES = StatementSpec('soul_build_summaries', """
    SELECT id,status,origin,prompt,updated_at,created_at,stage,progress,error,reason,phase,asset_ids,interview_rounds,
        CASE WHEN id=%s OR status IN ('ready','pending') THEN document END AS document,
        CASE WHEN status='waiting_user' THEN interview END AS interview,
        CASE WHEN status='waiting_user' THEN question_plan END AS question_plan,
        CASE WHEN status='waiting_user' THEN bank_answers END AS bank_answers
    FROM soul_builds WHERE user_id=%s AND (origin!='learning' OR id=%s)
    ORDER BY id IS NOT DISTINCT FROM %s DESC,created_at DESC,id LIMIT 100
""")
_LEARNED_AT = StatementSpec('soul_learning_timestamp', """
    SELECT updated_at FROM style_learning_memory WHERE user_id=%s
""")
_LAST_LEARNING = StatementSpec('soul_last_learning_build', """
    SELECT id,status,stage,error,updated_at FROM soul_builds WHERE user_id=%s AND origin='learning'
    ORDER BY created_at DESC LIMIT 1
""")
_LAST_PROMPT = StatementSpec('soul_last_manual_prompt', """
    SELECT prompt FROM soul_builds WHERE user_id=%s AND origin NOT IN ('learning','model_refresh')
    ORDER BY created_at DESC LIMIT 1
""")
_LAST_LEARNED = StatementSpec('soul_last_approved_learning', """
    SELECT * FROM soul_builds WHERE user_id=%s AND origin='learning' AND status='approved'
        AND observations!='[]' ORDER BY created_at DESC LIMIT 1
""")
_RECORD_MEMORY_TREE = StatementSpec('soul_record_running_memory_tree', """
    UPDATE soul_builds SET memory_tree=%s WHERE user_id=%s AND id=%s AND status='running'
""")
_RECORD_MEMORY_RESULT = StatementSpec('soul_record_running_memory_result', """
    UPDATE soul_builds SET memory_context=%s,memory_fingerprint=%s
    WHERE user_id=%s AND id=%s AND status='running'
""")


def build_detail(db,user_id,identifier):
    return db.query_one(_BUILD_DETAIL,(user_id,identifier))


def build_summaries(db,user_id,active_id):
    return db.query_all(_BUILD_SUMMARIES,(active_id,user_id,active_id,active_id))


def last_learning(db,user_id):
    return db.query_one(_LAST_LEARNING,(user_id,))


def learned_at(db,user_id):
    row=db.query_one(_LEARNED_AT,(user_id,))
    return row['updated_at'] if row else None


def last_prompt(db,user_id):
    row=db.query_one(_LAST_PROMPT,(user_id,))
    return row['prompt'] if row else ''


def last_learned(db,user_id):
    return db.query_one(_LAST_LEARNED,(user_id,))


def record_memory_tree(db,user_id,identifier,memory_tree):
    return db.execute(_RECORD_MEMORY_TREE,(memory_tree,user_id,identifier))


def record_memory_result(db,user_id,identifier,memory_context,fingerprint):
    return db.execute(_RECORD_MEMORY_RESULT,(memory_context,fingerprint,user_id,identifier))


def advance_running_build(db,user_id,identifier,changes,*,keep_progress=False):
    if not changes or not changes.keys() <= _REVISE_COLUMNS - {'user_id','id','created_at'}:
        raise ValueError('Unexpected running Soul fields')
    assignments = ','.join(f'{key}=greatest(progress,%s)' if key=='progress' and keep_progress else f'{key}=%s'
                           for key in changes)
    condition = 'id=%s AND status=\'running\''
    params = (*changes.values(),identifier)
    if user_id is not None:
        condition += ' AND user_id=%s'
        params += (user_id,)
    statement = StatementSpec('soul_advance_running',f'UPDATE soul_builds SET {assignments} WHERE {condition}')
    return db.execute(statement,params)


_CLEAR_FAILED_SAMPLES = StatementSpec('soul_clear_failed_samples', """
    UPDATE style_learning_runs r SET samples='[]' WHERE (r.user_id,r.build_id)=(%s,%s)
      AND EXISTS (SELECT 1 FROM soul_builds b WHERE (b.user_id,b.id)=(r.user_id,r.build_ref_id)
                  AND b.status IN ('failed','canceled'))
""")


def clear_failed_samples(db,user_id,identifier):
    db.execute(_CLEAR_FAILED_SAMPLES,(user_id,identifier))


_RECENT_AUTO = StatementSpec('soul_learning_daily_run', """
    SELECT 1 FROM style_learning_runs WHERE user_id=%s AND day=%s AND mode='auto' LIMIT 1
""")
_LEARNING_PROGRESS = StatementSpec('soul_learning_running_build', """
    SELECT 1 FROM soul_builds WHERE user_id=%s AND origin IN ('learning','model_refresh')
      AND status IN ('queued','running') LIMIT 1
""")
_NEW_LEARNING_RUN = StatementSpec('soul_learning_new_run', """
    INSERT INTO style_learning_runs(build_id,build_ref_id,user_id,mode,day,sources,samples,created_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
""")
_RETRY_LEARNING = StatementSpec('soul_learning_latest_failure', """
    SELECT r.sources FROM style_learning_runs r JOIN soul_builds b ON (b.user_id,b.id)=(r.user_id,r.build_ref_id)
    WHERE r.user_id=%s AND b.status='failed' ORDER BY r.created_at DESC LIMIT 1
""")
_LEARNING_OWNERS = StatementSpec('soul_learning_candidate_owners', """
    SELECT DISTINCT s.user_id FROM style_learning_settings s
    JOIN active_souls a ON a.user_id=s.user_id JOIN soul_builds b ON (b.user_id,b.id)=(a.user_id,a.build_id)
    WHERE s.enabled AND s.conversation_ref_id IS NOT NULL AND b.status='approved' AND NOT EXISTS (
        SELECT 1 FROM style_learning_runs r WHERE r.user_id=s.user_id AND r.day=%s AND r.mode='auto'
    )
    ORDER BY s.user_id
""")
_LEARNING_RUN = StatementSpec('soul_learning_run', """
    SELECT * FROM style_learning_runs WHERE user_id=%s AND build_id=%s AND build_ref_id IS NOT NULL
""")
_LEARNING_MEMORY = StatementSpec('soul_learning_previous_document', """
    SELECT document FROM style_learning_memory WHERE user_id=%s
""")
_WRITE_LEARNING_MEMORY = StatementSpec('soul_learning_publish_memory', """
    INSERT INTO style_learning_memory(user_id,document,updated_at) VALUES(%s,%s,CURRENT_TIMESTAMP)
    ON CONFLICT(user_id) DO UPDATE SET document=excluded.document,updated_at=excluded.updated_at
""")
_ADVANCE_CURSORS = StatementSpec('soul_learning_advance_cursors', """
    UPDATE style_learning_settings s
    SET last_message_id=greatest(s.last_message_id,used.through),updated_at=CURRENT_TIMESTAMP
    FROM unnest(%s::text[],%s::bigint[]) AS used(conversation_id,through)
    WHERE s.user_id=%s AND s.conversation_ref_id=used.conversation_id
""")


def learned_today(db,user_id,day):
    return db.query_one(_RECENT_AUTO,(user_id,day)) is not None


def learning_in_progress(db,user_id):
    return db.query_one(_LEARNING_PROGRESS,(user_id,)) is not None


def new_learning_run(db,build_id,user_id,automatic,day,sources,samples):
    db.execute(_NEW_LEARNING_RUN,(build_id,build_id,user_id,'auto' if automatic else 'manual',day,sources,samples))


def failed_learning(db,user_id):
    return db.query_one(_RETRY_LEARNING,(user_id,))


def learning_candidates(db,day):
    return [row['user_id'] for row in db.query_all(_LEARNING_OWNERS,(day,))]


def learning_run(db,user_id,identifier):
    return db.query_one(_LEARNING_RUN,(user_id,identifier))


def learning_memory(db,user_id):
    return db.query_one(_LEARNING_MEMORY,(user_id,))


def finish_learning(db,user_id,identifier,parent,document,sources):
    if not db.execute(_SWITCH_ACTIVE,(identifier,user_id,parent)):
        raise RevisionChanged('生效版本已变化，未覆盖新版本')
    db.execute(_WRITE_LEARNING_MEMORY,(user_id,document))
    db.execute(_ADVANCE_CURSORS,(
        [item['conversation_id'] for item in sources],[item['through'] for item in sources],user_id,
    ))
    db.execute(_CLEAR_LEARNING_SAMPLES,(user_id,identifier))
