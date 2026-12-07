"""模型配置变更的索引失效通知；由调用方事务提交，不加载索引器。"""
import hashlib
import uuid

from avatar.contracts.db import AccountScope
from avatar.core.db import dump
from avatar.models.embedding import index_identity
from avatar.rag.stores.repository import has_updating_documents, invalidate_documents


def invalidate(db,user_id,*,force=False):
    invalidate_documents(db,user_id,epoch=uuid.uuid4().hex if force else None)


def signature(embedding,model):
    return hashlib.sha256(dump(['file-index-v3',index_identity(embedding),modalities(model)]).encode()).hexdigest()


def modalities(config):
    return tuple(bool(config.get(key)) for key in ('vision_enabled','audio_enabled'))


def index_status(database, owner, result):
    with database.read(AccountScope(owner)) as db:
        updating = has_updating_documents(db,owner)
    return {**result, 'index_updating': bool(updating)}
