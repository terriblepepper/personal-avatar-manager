# 模块说明：服务器本机创建额外管理员：交互输入密码、哈希保存、生成资料草稿并留审计，不提升或覆盖已有账户。
"""可信本机账户运维，交互创建管理员或绑定已核验的 OIDC 身份。"""
import argparse
import getpass
from psycopg import IntegrityError
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from avatar.core.config import Settings
from avatar.core.db import Database
from avatar.profiles.provision_repository import audit_profile_event
from avatar.runtime.schema import has_existing_account
from avatar.accounts.schemas import Credentials
from avatar.profiles.admin_reads import bind_operator_account as bind_account
from avatar.profiles.admin_reads import create_operator_admin as create_admin
from pydantic import ValidationError


def main():
    parser = argparse.ArgumentParser(description="服务器本机账户运维")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create-admin", help="交互创建管理员")
    create.add_argument("username", help="3–40 位字母、数字、点、横线或下划线")
    bind = actions.add_parser("bind-oidc", help="关联已核验的 Keycloak 身份")
    bind.add_argument("username")
    bind.add_argument("subject", help="Keycloak 用户详情中的稳定 User ID，不能填写手机号")
    bind.add_argument("--issuer", help="默认使用 AVATAR_OIDC_ISSUER")
    for command in (create, bind):
        command.add_argument("--data-dir", type=Path, help="业务文件目录；数据库使用 DATABASE_URL")
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.action == "create-admin":
        password = getpass.getpass("管理员密码（8–128 位，不回显）: ")
        if password != getpass.getpass("再次输入密码: "):
            parser.error("两次输入的密码不一致")
        try:
            credentials = Credentials(username=args.username, password=password)
        except ValidationError:
            parser.error("用户名或密码不符合要求；用户名 3–40 位指定字符，密码 8–128 位")
    try:
        with Database.open_existing((args.data_dir or settings.data_dir).resolve(), settings.database_url, service_url=settings.database_service_url,
                            existing_account=has_existing_account, audit=audit_profile_event) as database:
            if args.action == "create-admin":
                create_admin(database, credentials)
            else:
                bind_account(database, args.username, (args.issuer or settings.oidc_issuer).rstrip("/"), args.subject)
    except ValueError as exc:
        parser.error(str(exc))
    except IntegrityError:
        parser.error("用户名已存在，请选择新用户名；此命令不会提升或覆盖已有账户" if args.action == "create-admin"
                     else "统一身份已被关联，拒绝合并或覆盖")
    if args.action == "create-admin":
        print(f"管理员 {args.username} 已创建。OIDC 关闭时可本地登录；启用后须核验并关联 Keycloak 身份。")
    else:
        print("关联完成，后续使用已关联的 Keycloak 账号登录；原业务数据保留。")


if __name__ == "__main__":
    main()
