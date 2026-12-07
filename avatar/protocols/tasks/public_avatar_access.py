"""Read a public identity and manage the caller's visitor quota."""
import json

from fastapi import HTTPException
from wit.acps.identity.acs import AcsContractError, validate_registry_acs

from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import AccountScope
from avatar.profiles.repository import ProfileRepository
from avatar.protocols.tasks.visitor_quota import get_limits, save_limits


class PublicAvatarAccess:
    def __init__(self, database):
        self.database = database
        self.accounts = AccountRepository(database)
        self.profiles = ProfileRepository(database)

    def own_limits(self, owner):
        with self.database.read(AccountScope(owner)) as db:
            return get_limits(db, owner)

    def update_limits(self, owner, limits):
        with self.database.write(AccountScope(owner)) as db:
            save_limits(db, owner, limits)
        return limits

    def target(self, target):
        row = self.profiles.public_identity(target)
        if not row:
            raise HTTPException(404, '公开分身不存在')
        return row

    def bound_avatar(self, principal):
        # 已验签的外部主体尚无平台账户上下文，只按 issuer 和 subject 查找其绑定。
        owner = self.accounts.oidc_owner(principal['issuer'], principal['subject'])
        if owner is None:
            raise HTTPException(404, '当前统一身份尚未绑定分身；未自动创建账户')
        row = self.profiles.public_identity(owner, owner_only=True)
        if not row:
            raise HTTPException(404, '当前账户尚未创建分身')
        return {'avatar_user_id': owner, 'avatar_aic': row['aic'], 'identity_status': row['identity_status']}

    def completed_acs(self, target):
        """直接实体返回经核验的 Registry ACS；旧实体仍明确标记本地补齐来源。"""
        row = self.target(target)
        if row['identity_status'] != 'active' or row['account_status'] != 'active' or row['aic'].startswith('DEMO-'):
            raise HTTPException(409, '正式分身当前不可用')
        published = self.profiles.published_acs(row['user_id'], row['aic'])
        if not published:
            raise HTTPException(409, '正式分身当前不可用')
        try:
            document = published['acs_document']
            if isinstance(document, str):
                document = json.loads(document)
            validate_registry_acs(document)
        except (AcsContractError, json.JSONDecodeError):
            raise HTTPException(503, '本地完整 ACS 尚未就绪') from None
        direct = document.get('entityMeta', {}).get('registrationMode') == 'direct'
        return {'source': 'registry-verified' if direct else 'local-validated-copy',
                'registry_updated': direct, 'acs': document}
