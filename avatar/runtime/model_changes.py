"""Coordinate index invalidation with the transaction that saves model settings."""
from avatar.knowledge.model_refresh import schedule, visual_identity
from avatar.knowledge.repository import active_soul_owners
from avatar.models.embedding import index_identity
from avatar.rag.invalidation import invalidate, modalities
from avatar.rag.stores.repository import indexed_owners


def derived_owners(db):
    return set(indexed_owners(db)) | set(active_soul_owners(db))


def model_changed(db, owner, previous, current, *, embedding=False, embedding_key_changed=False):
    if embedding:
        format_changed = (previous.get('multimodal_enabled') and current.get('multimodal_enabled')
                          and previous.get('_embedding_image_format') != current.get('_embedding_image_format'))
        changed = index_identity(previous) != index_identity(current) or format_changed
        visual = bool(previous.get('multimodal_enabled')) != bool(current.get('multimodal_enabled'))
        if embedding_key_changed or changed:
            invalidate(db, owner, force=visual)
        if changed:
            schedule(db, owner, embedding=True)
        return
    before, after = modalities(previous), modalities(current)
    if before != after:
        invalidate(db, owner)
    if after[0] and visual_identity(previous) != visual_identity(current):
        schedule(db, owner, visual=True)
