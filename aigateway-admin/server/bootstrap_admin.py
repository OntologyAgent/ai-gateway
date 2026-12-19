"""本机初始化首个管理员账号的命令行工具。

共享口令登录已移除，管理面不再有网络入口的“默认管理员”。首个内部管理员在服务器本机执行：

    ADMIN_DB=/path/gw-admin.db ./.venv/bin/python -m server.bootstrap_admin --login-name admin

默认输出一次性邀请链接与令牌（只出现这一次），由管理员本人打开链接设置密码；也可加
--password-stdin 从标准输入读一行密码直接激活账号（供脚本 / 自动化初始化用，密码不进命令行参数、不进日志）。
账号已存在时只返回已有账号信息，不重置密码。管理库路径优先取 --db，其次环境变量 ADMIN_DB。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any
from urllib.parse import quote

from server.auth.store import (
    AuthError,
    AuthStore,
    admin_db_path_from_env,
)
from server.auth.permissions import (
    PermissionStore,
    PermissionStoreError,
    ensure_role_for_bootstrap,
)


def _invite_public(invite: dict[str, Any]) -> dict[str, Any]:
    return {
        "token": invite["token"],
        "link": "/accept-invite#token=" + quote(invite["token"], safe=""),
        "expires_at": invite["expires_at"],
    }


def _read_password_stdin() -> str:
    raw = sys.stdin.readline()
    return raw.rstrip("\r\n")


def _grant_bootstrap_role(db_path: str, account_id: str) -> None:
    try:
        ensure_role_for_bootstrap(db_path, account_id)
    except PermissionStoreError as exc:
        raise AuthError("admin_db_unavailable", 503, "权限角色写入失败：" + str(exc))


def _find_account(store: AuthStore, login_name: str) -> dict[str, Any] | None:
    target = login_name.strip().lower()
    for account in store.list_accounts():
        if account["login_name"].strip().lower() == target:
            return account
    return None


def _print_error(message: str) -> int:
    sys.stderr.write(message.rstrip() + "\n")
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m server.bootstrap_admin",
        description="创建首个管理面内部管理员账号（本机命令，不经过网络）。",
    )
    parser.add_argument("--login-name", required=True, help="管理员登录名（不强制邮箱，最长 128 字符）")
    parser.add_argument("--display-name", default="", help="展示名（可选，默认用登录名）")
    parser.add_argument("--db", default="", help="管理库 ADMIN_DB 路径；省略时读环境变量 ADMIN_DB")
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="从标准输入读一行密码并直接激活账号；不传则输出一次性邀请链接",
    )
    args = parser.parse_args(argv)

    db_path = args.db or admin_db_path_from_env()
    if not db_path:
        return _print_error("未指定管理库：用 --db 或设置环境变量 ADMIN_DB。")
    login_name = args.login_name.strip() if isinstance(args.login_name, str) else ""
    if not login_name:
        return _print_error("--login-name 不能为空。")

    store = AuthStore(db_path)
    try:
        store.initialize()
    except AuthError as exc:
        return _print_error(f"管理库不可用：{exc.message}")

    existing = _find_account(store, login_name)
    if existing is not None:
        if args.password_stdin and existing["status"] == "invited":
            password = _read_password_stdin()
            try:
                _, invite = store.issue_invite(existing["id"], created_by="bootstrap")
                account = store.accept_invite(invite["token"], password)
                _grant_bootstrap_role(db_path, account["id"])
            except AuthError as exc:
                return _print_error(f"设置密码失败：{exc.message}")
            print(json.dumps({"activated": True, "account": account}, ensure_ascii=False))
            return 0
        try:
            _grant_bootstrap_role(db_path, existing["id"])
        except AuthError as exc:
            return _print_error(f"角色授予失败：{exc.message}")
        print(json.dumps({"existing": True, "account": existing}, ensure_ascii=False))
        return 0

    try:
        account, invite = store.create_account(
            login_name, "internal", args.display_name or "", created_by="bootstrap", invite=True
        )
    except AuthError as exc:
        return _print_error(f"创建管理员失败：{exc.message}")

    if args.password_stdin:
        password = _read_password_stdin()
        try:
            store.accept_invite(invite["token"], password)
            account = store.get_account(account["id"])
            _grant_bootstrap_role(db_path, account["id"])
        except AuthError as exc:
            return _print_error(f"设置密码失败：{exc.message}")
        print(json.dumps({"created": True, "account": account}, ensure_ascii=False))
        return 0

    try:
        _grant_bootstrap_role(db_path, account["id"])
    except AuthError as exc:
        return _print_error(f"角色授予失败：{exc.message}")
    print(json.dumps({"created": True, "account": account, "invite": _invite_public(invite)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
