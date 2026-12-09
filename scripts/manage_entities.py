# 模块说明：个人派生身份维护队列入口：默认仅排队，停服后可 --execute 离线处理；plan-sni 只读输出迁移规划。
"""个人派生身份运维入口；读取 .env 后运行，复用管理员持久队列。"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from avatar.accounts.repository import AccountRepository
from avatar.contracts.db import ServiceScope
from avatar.conversation.identity_repository import ConversationIdentityRepository
from avatar.core.config import Settings
from avatar.core.db import Database
from avatar.profiles.provision_repository import audit_profile_event
from avatar.runtime.schema import has_existing_account
from avatar.profiles.entity_lifecycle import EntityLifecycleService
from avatar.profiles.repository import ProfileRepository
from avatar.protocols.registration.lifecycle import RegistrationLifecycle
from avatar.protocols.registration.entity import staged_entity_metadata
from avatar.protocols.transport.endpoints import entity_endpoints, entity_oidc_identity


async def execute(args):
    settings = Settings.from_env()
    with Database.open_existing(settings.data_dir, settings.database_url, service_url=settings.database_service_url,
                            existing_account=has_existing_account, audit=audit_profile_event) as database:
        await manage(args, settings, database)


async def manage(args, settings, database):
    if args.action in ('plan','plan-sni'):
        if args.execute:
            raise ValueError('plan-sni 只读，不允许 --execute')
        with database.read(ServiceScope('Preview personal identity endpoint')) as db:
            rows = ProfileRepository.identity_inventory(db, user_id=args.user_id, demo_only=args.all_demo)
            for row in rows:
                web_app_url = json.loads(row['acs_document']).get('webAppUrl', '')
                endpoints = entity_endpoints(settings, row['user_id'], allocate=False, db=db, web_app_url=web_app_url)
                endpoint = endpoints[0] if endpoints else None
                staged = staged_entity_metadata(settings.data_dir, row['user_id']) or {}
                print(json.dumps({'user_id': row['user_id'], 'current_aic': row['aic'],
                                  'staged_aic': staged.get('aic'), 'endpoint': endpoint,
                                  'entityMeta': entity_oidc_identity(settings, row['user_id'], db=db),
                                  'notice': '只读规划。单端口注册会保留固定端口，域名端点需要已保存的 Web App URL 前缀。'}, ensure_ascii=False))
        return
    service = EntityLifecycleService(
        database, settings, RegistrationLifecycle(database, settings=settings), ConversationIdentityRepository(),
    )
    with database.read(ServiceScope('Select personal identity maintenance candidates')) as db:
        admin = AccountRepository.root_actor(db)
        if not admin:
            raise ValueError('根管理员尚未初始化')
        if args.all_demo:
            if args.action != 'register':
                raise ValueError('--all-demo 仅用于首次 Demo 迁移')
            users = [r['user_id'] for r in ProfileRepository.identity_inventory(db, demo_only=True, active_only=True)]
        elif args.user_id:
            users = [args.user_id]
        else:
            raise ValueError('请指定 --user-id 或 register --all-demo')
        if ProfileRepository.running_identity_job(db):
            raise ValueError('有维护任务正在执行，请等待后台完成，不要并行启动运维程序')
    for user_id in users:
        service.enqueue(dict(admin), user_id, args.action)
    # 应停止应用的维护队列再使用 --execute；生产正常运行时仅排队交给现有服务处理。
    if args.execute:
        while await service.once():
            pass
    with database.read(ServiceScope('Read personal identity maintenance results')) as db:
        for user_id in users:
            job = ProfileRepository.latest_identity_job(db, user_id)
            print(json.dumps({'user_id': user_id, **dict(job)}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description='个人正式身份维护；不输出私钥、Token 或账号密码')
    parser.add_argument('action', choices=('register', 'renew', 'unregister', 'plan','plan-sni'))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--user-id')
    scope.add_argument('--all-demo', action='store_true')
    parser.add_argument('--execute', action='store_true', help='应用已停止时执行队列；默认只排队')
    args = parser.parse_args()
    try:
        asyncio.run(execute(args))
    except Exception as exc:
        print(f'操作未完成（{type(exc).__name__}），请检查配置与维护队列；保留原 ATR 状态。', file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
