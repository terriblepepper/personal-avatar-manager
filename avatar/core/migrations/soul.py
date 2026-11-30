"""独立知识库素材、后台构建和审核后生效版本。"""


def clear_invalid_asset_sources(db):
    """只有仍指向本人同内容原件的历史导入才保留配额豁免。"""
    db.execute("""UPDATE knowledge_assets k SET source_attachment_id=''
        WHERE k.source_attachment_id<>'' AND NOT EXISTS (
            SELECT 1 FROM attachments a WHERE a.id=k.source_attachment_id
            AND a.user_id=k.user_id AND a.sha256=k.sha256)""")
