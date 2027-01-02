"""变更写入基础设施：计划内存表、子进程 admin apply、网关重载与提案校验（从 main.py 迁出）。

配置（ADMIN_DB / REGISTRY_DB / KEYS_DB / GATEWAY_* / PLAN_TTL_SECONDS）、logger、
权限助手（_role_of / _forbidden / evaluate / actions_for_ops）与跟踪数据访问
经 server.main 动态解析；_plans 计划表仍由 main._plans 指向同一字典，测试可清除/读取。
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
from fastapi.responses import JSONResponse
from urllib.parse import urlparse


_plans: dict[str, dict] = {}
# 已成功应用过的令牌与到期时间：计划表里不保留已用项（既有行为保持不变），再次提交凭这张表
# 命中 422 change_token_used 而不是落到未知令牌。与计划同生命周期，随 _prune_plans 清理，内存有界。
_used_tokens: dict[str, float] = {}
_REDACT_KEYS = {"secret", "plaintext", "key_hash", "token", "authorization"}

# 需要有效组织成员关系（bound=True）才能写入的全局角色。internal_member 与组织角色一样受绑定裁剪。
BOUND_SCOPE_ROLES = ("org_admin", "org_member", "internal_member")


def _main():
    from server import main

    return main


def _redact(value):
    """响应里任何看起来像密钥的字段一律打码；写路径当前不产生密钥，这条是给 key.create 预留的。"""
    if isinstance(value, dict):
        return {k: ("[redacted]" if k.lower() in _REDACT_KEYS else _redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _touches_keys_store(doc: dict) -> bool:
    """这份变更文档里有没有身份库的操作（org.* / subject.* / dictionary.* / key.*）。ops 来自请求体，逐项确认是对象再看。"""
    prefixes = ("org.", "subject.", "dictionary.", "key.", "user.", "team.", "project.", "agent.")
    return any(str(op.get("op", "")).startswith(prefixes) for op in doc.get("ops", []) if isinstance(op, dict))


def _prune_plans() -> None:
    main = _main()
    now = time.time()
    for token in [t for t, entry in main._plans.items() if entry["expires_at"] < now]:
        main._plans.pop(token, None)
    for token in [t for t, expires_at in _used_tokens.items() if expires_at < now]:
        _used_tokens.pop(token, None)


async def _run_admin(doc: dict, plan_only: bool) -> tuple[int, dict | None, str, str | None]:
    """子进程契约：stdin 变更文档、stdout 报告、stderr 诊断，退出码区分成功/校验/冲突/IO。"""
    main = _main()
    if not main.GATEWAY_BIN:
        return 4, None, "apply_binary_not_configured", None
    if not main.REGISTRY_DB:
        return 4, None, "registry_not_configured", None
    args = [main.GATEWAY_BIN, "admin", "apply", "--registry", main.REGISTRY_DB]
    # 组织、主体与密钥的写入落在身份库，审计仍在登记库，所以两个库都要给。但只有文档里真有身份库操作才带 --keys：
    # 二进制的规则是「带了 --keys，整份变更就按身份库处理」，给纯登记库的变更带上它，
    # 它会跑去身份库里找 providers 表，直接以退出码 4 失败（2026-12-12 实测）。
    if main.KEYS_DB and _touches_keys_store(doc):
        args.extend(["--keys", main.KEYS_DB])
    if plan_only:
        args.append("--plan")
    payload = json.dumps(doc, ensure_ascii=False)

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(args, input=payload, capture_output=True, text=True, timeout=20)

    try:
        proc = await asyncio.to_thread(run)
    except (OSError, subprocess.SubprocessError) as exc:
        main.logger.warning("admin apply spawn failed: %s", type(exc).__name__)
        return 4, None, type(exc).__name__, None

    stderr = (proc.stderr or "").strip()
    if not (proc.stdout or "").strip():
        main.logger.warning("admin apply exit=%s stderr=%s", proc.returncode, stderr[:200])
        return proc.returncode, None, stderr[:500] or "apply_no_output", None
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        return 4, None, "apply_output_not_json", None
    # 签发的明文（M4.1）：二进制只在 apply 第一次成功时把它放在那一条改动的 secret 字段里。
    # 先摘出来单独交回调用方，再给整份报告脱敏——_redact 见到 secret 这个键会打码，留着它当兜底。
    # 预览不生成明文；摘出来的值只进这一次 apply 的响应，不进日志。
    secret = None
    if not plan_only:
        for change in report.get("changes", []) if isinstance(report, dict) else []:
            if isinstance(change, dict) and isinstance(change.get("secret"), str):
                secret = change.pop("secret")
    return proc.returncode, _redact(report), stderr[:500], secret


def _gateway_client(timeout: float = 10.0) -> httpx.AsyncClient:
    """本机/内网的网关绝不走 HTTP_PROXY。

    踩过：环境里设了 HTTP_PROXY 时 httpx 会把 127.0.0.1 也交给代理，网关真挂了
    报出来的是代理的 502，而不是「连不上网关」。外网主机仍然尊重环境代理。
    """
    main = _main()
    host = urlparse(main.GATEWAY_BASE_URL).hostname or ""
    bypass = False
    # host.docker.internal 是容器里看到的宿主机回环：Docker Desktop 会把宿主机代理以
    # HTTP_PROXY 注进容器，而它的 NO_PROXY 通常只有 localhost/127.0.0.1，于是发往宿主机的
    # 请求被交给代理、拿到 502。这里和 localhost 一样直接绕开。
    if host in ("localhost", "host.docker.internal"):
        bypass = True
    else:
        try:
            bypass = ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback
        except ValueError:
            bypass = False
    return httpx.AsyncClient(timeout=timeout, trust_env=not bypass)


async def _gateway_sees_expiry() -> bool:
    """网关启动时有没有看到密钥库的到期列（看 GET /admin/schema 密钥库那一份的 gateway_sees）。

    取不到、看不懂一律按「没看到」：宁可拦住签发，也不签出一把以为会过期的密钥。
    """
    main = _main()
    if not main.GATEWAY_ADMIN_TOKEN:
        return False
    try:
        async with main._gateway_client() as client:
            res = await client.get(
                f"{main.GATEWAY_BASE_URL}/admin/schema",
                headers={"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"},
            )
    except httpx.HTTPError:
        return False
    if res.status_code >= 400:
        return False
    try:
        body = res.json()
    except ValueError:
        return False
    sees = (body.get("keys") or {}).get("gateway_sees") if isinstance(body, dict) else None
    return isinstance(sees, dict) and sees.get("expires_at") is True


async def _gateway_reload() -> dict:

    """落库后的重载。失败必须如实上报，不能把「已落库、未重载」说成成功。"""
    main = _main()
    if not main.GATEWAY_ADMIN_TOKEN:
        return {"called": False, "ok": False, "detail": "admin_token_not_configured"}
    headers = {"Authorization": f"Bearer {main.GATEWAY_ADMIN_TOKEN}"}
    try:
        async with main._gateway_client() as client:
            upstream = await client.post(f"{main.GATEWAY_BASE_URL}/admin/reload", headers=headers)
    except httpx.HTTPError as exc:
        return {"called": True, "ok": False, "detail": f"gateway_unreachable: {type(exc).__name__}"}
    if upstream.status_code == 401:
        return {"called": True, "ok": False, "detail": "gateway_auth_failed"}
    try:
        body = upstream.json()
    except ValueError:
        body = {}
    if upstream.status_code >= 400:
        reason = body.get("reason_text") or body.get("reason") or body.get("error") or f"HTTP {upstream.status_code}"
        return {"called": True, "ok": False, "detail": str(reason)[:300]}
    return {"called": True, "ok": True, "detail": None, "endpoint_count": body.get("endpoint_count")}


def _sensitive_ops(ops: object) -> list[str]:
    """这份变更文档里触发二次验证的操作（去重、按名字排序，便于响应稳定）。"""
    main = _main()
    if not isinstance(ops, list):
        return []
    found: set[str] = set()
    for item in ops:
        if isinstance(item, dict):
            op = item.get("op")
            if isinstance(op, str) and op in main.SENSITIVE_CHANGE_OPS:
                found.add(op)
    return sorted(found)


def _change_context(change_token: str) -> str:
    return hashlib.sha256(change_token.encode("utf-8")).hexdigest()


def _keys_rows(main, sql: str, params: tuple = ()):
    """只读身份库；失败返回 None（调用方失败关闭）。"""
    db = main.KEYS_DB
    if not db or not Path(db).exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _scope_problem(
    main, ctx: dict, ops: list, role: str
) -> JSONResponse | None:
    """组织/团队角色写入范围：

    - org_admin：绑定组织下的团队/团队成员/项目（项目绑定再收窄到项目）。
    - org_member / internal_member：只有在目标团队是启用中的团队管理员
      （team_memberships.role=admin 且团队/所属组织启用）时，才能维护该团队成员与
      本团队项目；不能新建/改/停用团队本身，也不能维护组织成员关系。
    """
    from server.auth import bindings as bindings_module

    scope = bindings_module.scope_for_ctx(main, ctx)
    if scope.get("unrestricted"):
        return None
    org_ids = set(scope.get("org_ids") or ([scope["org_id"]] if scope.get("org_id") else []))
    if scope.get("invalid") or not org_ids:
        return main._forbidden(None, "组织成员关系无效或缺失，不能执行写入。", reason="no_binding")
    # #101 Q3：绑定角色在旧身份库上提交密钥写时，写前失败关闭 503 并给迁移提示（detail 同读接口与用户写前）。
    if any(isinstance(op, dict) and str(op.get("op") or "").startswith("key.") for op in ops):
        from server.system.change_routes import _identity_model_not_ready_problem

        problem = _identity_model_not_ready_problem(main)
        if problem is not None:
            return problem
    org_id = str(scope.get("org_id") or next(iter(org_ids)))
    account_id = str(ctx.get("account_id") or "")
    is_org_admin = role == "org_admin"
    admin_org_ids = set(scope.get("admin_org_ids") or [])
    admin_team_ids = set(scope.get("admin_team_ids") or [])
    # 拒绝时带上本次操作对应的权限动作，便于调用方区分是哪项写权限不够。
    current_action: list[str | None] = [None]

    def deny(message: str) -> JSONResponse:
        return main._forbidden(current_action[0], message, reason="out_of_scope")

    def is_team_admin(team_id: str) -> JSONResponse | bool:
        if not account_id:
            return deny("缺少账号身份，不能维护团队。")
        if bindings_module.is_team_admin(main, account_id, team_id):
            return True
        return deny("只有启用中的团队管理员可以维护该团队成员与项目。")

    def check_team(
        op: dict, is_upsert: bool, *, require_org_admin: bool = True
    ) -> JSONResponse | None:
        if require_org_admin and not is_org_admin:
            return deny("只有平台超管或组织管理员可以维护团队本身。")
        if not isinstance(op, dict):
            return deny("操作形状不合法。")
        team_id = str(op.get("id") or op.get("team_id") or "")
        if not team_id and not is_upsert:
            return deny("缺少团队 id。")
        rows = _keys_rows(main, "SELECT organization_id FROM teams WHERE id = ?", (team_id,))
        if rows is None:
            return deny("身份库读不了，无法校验团队范围。")
        allowed_orgs = admin_org_ids if require_org_admin else org_ids
        if rows:
            if rows[0]["organization_id"] not in allowed_orgs:
                return deny("只能操作所属组织下的团队。")
            if is_upsert and op.get("organization_id") not in allowed_orgs:
                return deny("只能操作所属组织下的团队。")
        elif is_upsert:
            if op.get("organization_id") not in allowed_orgs:
                return deny("只能操作所属组织下的团队。")
        else:
            return deny("只能操作所属组织下的团队。")
        return None

    def check_team_member(op: dict, upsert: bool) -> JSONResponse | None:
        team_id = str(op.get("team_id") or "")
        problem = check_team({"team_id": team_id}, is_upsert=False, require_org_admin=False)
        if problem is not None:
            return problem
        team_rows = _keys_rows(main, "SELECT organization_id FROM teams WHERE id = ?", (team_id,))
        if team_rows is None or not team_rows or team_rows[0]["organization_id"] not in org_ids:
            return deny("只能维护所属组织下的团队成员。")
        team_org = str(team_rows[0]["organization_id"])
        if not (is_org_admin and team_org in admin_org_ids):
            admin = is_team_admin(team_id)
            if admin is not True:
                return admin
        user_id = str(op.get("user_id") or "")
        if not user_id:
            return deny("缺少用户 id。")
        rows = _keys_rows(
            main,
            "SELECT enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
            (user_id, team_org),
        )
        if rows is None:
            return deny("身份库读不了，无法校验成员范围。")
        if not rows:
            return deny("只能维护所属组织内的成员。")
        if upsert and not bool(rows[0]["enabled"]):
            return deny("该用户在所属组织内的成员关系已停用。")
        return None

    def check_org_member(op: dict) -> JSONResponse | None:
        if not is_org_admin:
            return deny("只有平台超管或组织管理员可以维护组织成员关系。")
        if not isinstance(op, dict):
            return deny("操作形状不合法。")
        org_id = str(op.get("organization_id") or "")
        if not org_id:
            return deny("缺少组织 id。")
        if org_id not in admin_org_ids:
            return deny("只能维护所属组织的成员关系。")
        if not str(op.get("user_id") or ""):
            return deny("缺少用户 id。")
        return None

    def check_key_create_target(op: dict, team_id: str, explicit_org: str) -> JSONResponse | None:
        """#101 Q2：绑定角色签发密钥前校验用户/项目目标范围与归属；范围外与不存在统一固定文案。

        只校验记录是否存在：记录存在但停用（成员关系/用户/组织/团队/项目停用）仍交网关给可读原因。
        """
        user_id = str(op.get("user_id") or "")
        project_id = str(op.get("project_id") or "")
        if user_id:
            target_org = explicit_org
            if team_id:
                team_rows = _keys_rows(main, "SELECT organization_id FROM teams WHERE id = ?", (team_id,))
                if team_rows is None:
                    return deny("身份库读不了，无法校验目标用户范围。")
                if not target_org and team_rows:
                    target_org = str(team_rows[0]["organization_id"] or "")
                team_member = _keys_rows(
                    main,
                    "SELECT enabled FROM team_memberships WHERE team_id = ? AND user_id = ?",
                    (team_id, user_id),
                )
                if team_member is None:
                    return deny("身份库读不了，无法校验目标用户范围。")
                if not team_member:
                    return deny("用户不存在或不属于所选团队。")
            if target_org:
                member = _keys_rows(
                    main,
                    "SELECT enabled FROM organization_memberships WHERE organization_id = ? AND user_id = ?",
                    (target_org, user_id),
                )
                if member is None:
                    return deny("身份库读不了，无法校验目标用户范围。")
                if not member:
                    return deny("用户不存在或不属于所选团队。" if team_id else "用户不存在或不属于所选组织。")
        if project_id and team_id:
            project_rows = _keys_rows(main, "SELECT team_id FROM projects WHERE id = ?", (project_id,))
            if project_rows is None:
                return deny("身份库读不了，无法校验项目范围。")
            if not project_rows or str(project_rows[0]["team_id"] or "") != team_id:
                return deny("项目不存在或不属于所选团队。")
        return None

    def check_key(op: dict) -> JSONResponse | None:
        if not isinstance(op, dict):
            return deny("操作形状不合法。")
        name = str(op.get("op") or "")
        if name == "key.create":
            team_id = str(op.get("team_id") or "")
            explicit_org = str(op.get("organization_id") or "")
            if explicit_org and explicit_org not in org_ids:
                return deny("不能签发到其他组织的密钥。")
            if is_org_admin:
                if team_id:
                    rows = _keys_rows(
                        main, "SELECT organization_id FROM teams WHERE id = ?", (team_id,)
                    )
                    if rows is None:
                        return deny("身份库读不了，无法校验团队范围。")
                    if not (rows and rows[0]["organization_id"] in admin_org_ids) and team_id not in admin_team_ids:
                        return deny("只能签发所属组织下的团队密钥。")
                else:
                    if not explicit_org:
                        return deny("组织管理员签发个人或 Agent 密钥必须指定所属组织。")
                    if explicit_org not in admin_org_ids:
                        return deny("不能签发到其他组织的密钥。")
            else:
                if not team_id:
                    return deny("团队管理员只能签发归属本团队的密钥。")
                if team_id not in admin_team_ids:
                    return deny("只能管理自己担任管理员的团队密钥。")
            return check_key_create_target(op, team_id, explicit_org)
        key_id = str(op.get("id") or "")
        if not key_id:
            return deny("缺少密钥 id。")
        rows = _keys_rows(
            main,
            "SELECT k.team_id AS team_id, COALESCE(k.organization_id, t.organization_id) AS organization_id "
            "FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id WHERE k.id = ?",
            (key_id,),
        )
        if rows is None:
            return deny("身份库读不了，无法校验密钥范围。")
        if not rows:
            return deny("只能操作所属组织或本团队的密钥。")
        key_org = rows[0]["organization_id"]
        key_team = rows[0]["team_id"]
        if is_org_admin and key_org in admin_org_ids:
            return None
        if key_team and key_team in admin_team_ids:
            return None
        return deny("只能操作所属组织或本团队的密钥。")

    def check_project(op: dict, is_upsert: bool) -> JSONResponse | None:
        project_id = str(op.get("id") or "")
        if not project_id:
            return deny("缺少项目 id。")
        target_team_id = ""
        target_org = None
        if is_upsert:
            target_team_id = str(op.get("team_id") or "")
            rows = _keys_rows(
                main, "SELECT organization_id FROM teams WHERE id = ?", (target_team_id,)
            )
            if rows is None:
                return deny("身份库读不了，无法校验团队范围。")
            if not rows or rows[0]["organization_id"] not in org_ids:
                return deny("项目只能挂在所属组织下的团队。")
            target_org = rows[0]["organization_id"]
        existing = _keys_rows(
            main,
            "SELECT p.team_id AS team_id, t.organization_id AS organization_id FROM projects p LEFT JOIN teams t ON t.id = p.team_id WHERE p.id = ?",
            (project_id,),
        )
        if existing is None:
            return deny("身份库读不了，无法校验项目范围。")
        if existing and existing[0]["organization_id"] not in org_ids:
            return deny("只能操作所属组织下的项目。")
        if not existing and not is_upsert:
            return deny("只能操作所属组织下的项目。")
        project_org = existing[0]["organization_id"] if existing else target_org
        if not (is_org_admin and project_org in admin_org_ids):
            team_id = target_team_id or (str(existing[0]["team_id"] or "") if existing else "")
            if team_id and team_id in admin_team_ids:
                return None
            if is_upsert:
                admin = is_team_admin(team_id)
                if admin is not True:
                    return admin
            elif not (account_id and bindings_module.is_team_admin(main, account_id, team_id)):
                return deny("只能操作所属组织下的项目。")
        return None

    for op in ops:
        if not isinstance(op, dict):
            return deny("操作形状不合法。")
        name = str(op.get("op") or "")
        op_actions = main.actions_for_ops([op]) or []
        current_action[0] = op_actions[0] if op_actions else None
        if name.startswith("key."):
            problem = check_key(op)
        elif name in ("org.member.upsert", "org.member.remove"):
            problem = check_org_member(op)
        elif name == "team.upsert":
            problem = check_team(op, is_upsert=True)
        elif name in ("team.disable", "team.enable", "team.delete"):
            problem = check_team(op, is_upsert=False)
        elif name in ("team.member.upsert", "team.member.remove"):
            problem = check_team_member(op, upsert=name == "team.member.upsert")
        elif name == "project.upsert":
            problem = check_project(op, is_upsert=True)
        elif name in ("project.disable", "project.delete"):
            problem = check_project(op, is_upsert=False)
        else:
            problem = deny("组织角色只能写入本组织的成员关系、团队、团队成员与项目。")
        if problem is not None:
            return problem
    return None


def _check_ops_permission(ctx: dict, ops: object) -> JSONResponse | None:
    main = _main()
    if not isinstance(ops, list):
        return None
    needed = main.actions_for_ops(ops)
    if needed is None:
        return main._forbidden(None, "变更文档含有未登记动作的操作，默认拒绝。", reason="unknown_op")
    role = main._role_of(ctx.get("account_id"))
    bound = False
    if role in BOUND_SCOPE_ROLES:
        try:
            from server.auth import bindings as bindings_module

            bound = bindings_module.bound_ok(main, ctx.get("account_id"))
        except Exception:
            bound = False
    internal_team_admin = False
    if (
        role == "internal_member"
        and isinstance(ops, list)
        and bool(ops)
        and all(isinstance(op, dict) and str(op.get("op") or "").startswith("team.") for op in ops)
    ):
        try:
            from server.auth import bindings as bindings_module

            scope = bindings_module.scope_for_ctx(main, ctx)
            internal_team_admin = bool(scope.get("admin_team_ids"))
        except Exception:
            internal_team_admin = False
    for action in needed:
        decision = main.evaluate(role, action, bound=bound)
        if decision.allowed:
            continue
        # internal_member 角色矩阵不含 team.write，但启用中团队管理员按 #482 设计保留本团队
        # 成员维护，并可经由范围守卫拒绝团队生命周期/其他团队（仍按矩阵拒绝非团队操作）。
        if action == "team.write" and internal_team_admin:
            problem = _scope_problem(main, ctx, ops, role)
            if problem is not None:
                return problem
            continue
        return main._forbidden(action, reason=decision.reason)
    from server.core import key_rotation

    problem = key_rotation.rotation_precheck(main, ctx, ops, role)
    if problem is not None:
        return problem
    if role in BOUND_SCOPE_ROLES:
        problem = _scope_problem(main, ctx, ops, role)
        if problem is not None:
            return problem
    return None


# ── 受控开通身份写入口（供 WP04 provisioning / WP05 invitations 调用）──────────

ONBOARDING_UNSUPPORTED_OP = "unsupported_provision_op"
ONBOARDING_SCOPE_INVALID = "identity_scope_invalid"
ONBOARDING_APPLY_FAILED = "identity_apply_failed"

# 仅允许默认开通/邀请接受需要的幂等 upsert；删除、停用、改角色以外的一切操作一律拒绝。
ONBOARDING_PROVISION_OPS = frozenset({
    "org.member.upsert", "team.member.upsert", "team.upsert", "project.upsert",
})
_ORG_MEMBER_FIELDS = frozenset({"op", "user_id", "organization_id", "user_role", "enabled"})
_TEAM_MEMBER_FIELDS = frozenset({"op", "team_id", "user_id", "role", "enabled"})
_TEAM_MODELS_FIELDS = frozenset({
    "op", "id", "tenant_id", "organization_id", "name", "team_alias", "description", "models", "enabled",
})
_PROJECT_MODELS_FIELDS = frozenset({
    "op", "id", "tenant_id", "team_id", "project_alias", "name", "description", "models", "enabled",
})
_ORG_MEMBER_ROLES = frozenset({"org_admin", "org_member"})
_TEAM_MEMBER_ROLES = frozenset({"user", "admin"})


def _provision_result(
    *, ok: bool, error: str | None, change_id: str | None, ops_count: int,
    retryable: bool = False, replayed: bool = False,
) -> dict:
    return {
        "ok": ok,
        "status": "applied" if ok else "failed",
        "error": error,
        "retryable": retryable,
        "change_id": change_id,
        "ops_count": ops_count,
        "replayed": replayed,
    }


def _keys_one(main, sql: str, params: tuple = ()):
    """返回 (row | None, readable)。身份库不可读时 readable=False（调用方失败关闭）。"""
    rows = _keys_rows(main, sql, params)
    if rows is None:
        return None, False
    return (rows[0] if rows else None), True


def _nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _models_ok(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _validate_org_member_op(main, op: dict) -> tuple[dict | None, str | None]:
    if not set(op) <= _ORG_MEMBER_FIELDS:
        return None, ONBOARDING_UNSUPPORTED_OP
    user_id = op.get("user_id")
    organization_id = op.get("organization_id")
    if not _nonempty_str(user_id) or not _nonempty_str(organization_id):
        return None, ONBOARDING_SCOPE_INVALID
    role = op.get("user_role", "org_member")
    if not isinstance(role, str) or role not in _ORG_MEMBER_ROLES:
        return None, ONBOARDING_SCOPE_INVALID
    enabled = op.get("enabled", True)
    if not isinstance(enabled, bool):
        return None, ONBOARDING_UNSUPPORTED_OP
    org_row, readable = _keys_one(
        main, "SELECT id, tenant_id, enabled FROM organizations WHERE id = ?", (organization_id,)
    )
    if not readable or org_row is None or not bool(org_row["enabled"]):
        return None, ONBOARDING_SCOPE_INVALID
    user_row, readable = _keys_one(
        main, "SELECT id, tenant_id FROM users WHERE id = ?", (user_id,)
    )
    if not readable or user_row is None:
        return None, ONBOARDING_SCOPE_INVALID
    if str(user_row["tenant_id"]) != str(org_row["tenant_id"]):
        return None, ONBOARDING_SCOPE_INVALID
    return {
        "op": "org.member.upsert",
        "user_id": user_id,
        "organization_id": organization_id,
        "user_role": role,
        "enabled": enabled,
    }, None


def _validate_team_member_op(
    main, op: dict, batch_org_members: set[tuple[str, str]]
) -> tuple[dict | None, str | None]:
    if not set(op) <= _TEAM_MEMBER_FIELDS:
        return None, ONBOARDING_UNSUPPORTED_OP
    team_id = op.get("team_id")
    user_id = op.get("user_id")
    if not _nonempty_str(team_id) or not _nonempty_str(user_id):
        return None, ONBOARDING_SCOPE_INVALID
    role = op.get("role", "user")
    if not isinstance(role, str) or role not in _TEAM_MEMBER_ROLES:
        return None, ONBOARDING_SCOPE_INVALID
    enabled = op.get("enabled", True)
    if not isinstance(enabled, bool):
        return None, ONBOARDING_UNSUPPORTED_OP
    team_row, readable = _keys_one(
        main,
        "SELECT id, tenant_id, organization_id, enabled FROM teams WHERE id = ?",
        (team_id,),
    )
    if not readable or team_row is None or not bool(team_row["enabled"]):
        return None, ONBOARDING_SCOPE_INVALID
    user_row, readable = _keys_one(
        main, "SELECT id, tenant_id FROM users WHERE id = ?", (user_id,)
    )
    if not readable or user_row is None:
        return None, ONBOARDING_SCOPE_INVALID
    if str(user_row["tenant_id"]) != str(team_row["tenant_id"]):
        return None, ONBOARDING_SCOPE_INVALID
    org_id = team_row["organization_id"]
    if org_id:
        org_row, readable = _keys_one(
            main, "SELECT id, tenant_id, enabled FROM organizations WHERE id = ?", (org_id,)
        )
        if not readable or org_row is None or not bool(org_row["enabled"]):
            return None, ONBOARDING_SCOPE_INVALID
        if str(org_row["tenant_id"]) != str(team_row["tenant_id"]):
            return None, ONBOARDING_SCOPE_INVALID
        member_row, readable = _keys_one(
            main,
            "SELECT enabled FROM organization_memberships WHERE user_id = ? AND organization_id = ?",
            (user_id, org_id),
        )
        if not readable:
            return None, ONBOARDING_SCOPE_INVALID
        has_membership = member_row is not None and bool(member_row["enabled"])
        if not has_membership and (user_id, str(org_id)) not in batch_org_members:
            return None, ONBOARDING_SCOPE_INVALID
    return {
        "op": "team.member.upsert",
        "team_id": team_id,
        "user_id": user_id,
        "role": role,
        "enabled": enabled,
    }, None


def _validate_team_models_op(main, op: dict) -> tuple[dict | None, str | None]:
    """team.upsert 只允许修改 models；其余字段若提供必须与现状一致（不覆盖名称/归属/启用）。"""
    if not set(op) <= _TEAM_MODELS_FIELDS:
        return None, ONBOARDING_UNSUPPORTED_OP
    team_id = op.get("id")
    if not _nonempty_str(team_id) or not _models_ok(op.get("models")):
        return None, ONBOARDING_UNSUPPORTED_OP
    row, readable = _keys_one(
        main,
        "SELECT id, tenant_id, organization_id, name, team_alias, description, enabled "
        "FROM teams WHERE id = ?",
        (team_id,),
    )
    if not readable or row is None or not bool(row["enabled"]):
        return None, ONBOARDING_SCOPE_INVALID
    org_id = row["organization_id"]
    if org_id:
        org_row, readable = _keys_one(
            main, "SELECT id, tenant_id, enabled FROM organizations WHERE id = ?", (org_id,)
        )
        if not readable or org_row is None or not bool(org_row["enabled"]):
            return None, ONBOARDING_SCOPE_INVALID
        if str(org_row["tenant_id"]) != str(row["tenant_id"]):
            return None, ONBOARDING_SCOPE_INVALID
    existing = {
        "tenant_id": row["tenant_id"],
        "organization_id": org_id,
        "name": row["name"],
        "team_alias": row["team_alias"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
    }
    for field, current in existing.items():
        if field not in op:
            continue
        provided = op[field]
        if field == "enabled":
            if not isinstance(provided, bool) or provided is not current:
                return None, ONBOARDING_UNSUPPORTED_OP
        elif provided != current:
            return None, ONBOARDING_UNSUPPORTED_OP
    return {
        "op": "team.upsert",
        "id": team_id,
        "tenant_id": row["tenant_id"],
        "organization_id": org_id,
        "name": row["name"],
        "team_alias": row["team_alias"],
        "description": row["description"],
        "models": list(op["models"]),
        "enabled": bool(row["enabled"]),
    }, None


def _validate_project_models_op(main, op: dict) -> tuple[dict | None, str | None]:
    """project.upsert 只允许修改 models；其余字段若提供必须与现状一致。"""
    if not set(op) <= _PROJECT_MODELS_FIELDS:
        return None, ONBOARDING_UNSUPPORTED_OP
    project_id = op.get("id")
    if not _nonempty_str(project_id) or not _models_ok(op.get("models")):
        return None, ONBOARDING_UNSUPPORTED_OP
    row, readable = _keys_one(
        main,
        "SELECT id, tenant_id, team_id, project_alias, name, description, enabled "
        "FROM projects WHERE id = ?",
        (project_id,),
    )
    if not readable or row is None or not bool(row["enabled"]):
        return None, ONBOARDING_SCOPE_INVALID
    team_id = row["team_id"]
    team_row, readable = _keys_one(
        main,
        "SELECT id, tenant_id, organization_id, enabled FROM teams WHERE id = ?",
        (team_id,),
    )
    if not readable or team_row is None or not bool(team_row["enabled"]):
        return None, ONBOARDING_SCOPE_INVALID
    if str(team_row["tenant_id"]) != str(row["tenant_id"]):
        return None, ONBOARDING_SCOPE_INVALID
    if team_row["organization_id"]:
        org_row, readable = _keys_one(
            main, "SELECT id, tenant_id, enabled FROM organizations WHERE id = ?",
            (team_row["organization_id"],),
        )
        if not readable or org_row is None or not bool(org_row["enabled"]):
            return None, ONBOARDING_SCOPE_INVALID
    existing = {
        "tenant_id": row["tenant_id"],
        "team_id": team_id,
        "project_alias": row["project_alias"],
        "name": row["name"],
        "description": row["description"],
        "enabled": bool(row["enabled"]),
    }
    for field, current in existing.items():
        if field not in op:
            continue
        provided = op[field]
        if field == "enabled":
            if not isinstance(provided, bool) or provided is not current:
                return None, ONBOARDING_UNSUPPORTED_OP
        elif provided != current:
            return None, ONBOARDING_UNSUPPORTED_OP
    return {
        "op": "project.upsert",
        "id": project_id,
        "tenant_id": row["tenant_id"],
        "team_id": team_id,
        "project_alias": row["project_alias"],
        "name": row["name"],
        "description": row["description"],
        "models": list(op["models"]),
        "enabled": bool(row["enabled"]),
    }, None


def _normalize_onboarding_ops(main, ops: object) -> tuple[list[dict] | None, str | None]:
    if not isinstance(ops, list):
        return None, ONBOARDING_UNSUPPORTED_OP
    batch_org_members: set[tuple[str, str]] = set()
    normalized: list[dict] = []
    for item in ops:
        if not isinstance(item, dict):
            return None, ONBOARDING_UNSUPPORTED_OP
        name = item.get("op")
        if not isinstance(name, str) or name not in ONBOARDING_PROVISION_OPS:
            return None, ONBOARDING_UNSUPPORTED_OP
        if name == "org.member.upsert":
            op, error = _validate_org_member_op(main, item)
            if error is None and op is not None:
                key = (str(op["user_id"]), str(op["organization_id"]))
                if op.get("enabled", True):
                    batch_org_members.add(key)
                else:
                    batch_org_members.discard(key)
        elif name == "team.member.upsert":
            # #543：按文档顺序累计，只认可前面已通过且启用中的组织成员写入。
            op, error = _validate_team_member_op(main, item, batch_org_members)
        elif name == "team.upsert":
            op, error = _validate_team_models_op(main, item)
        else:
            op, error = _validate_project_models_op(main, item)
        if error is not None:
            return None, error
        normalized.append(op)
    return normalized, None


def _onboarding_change_id(normalized_ops: list[dict], idempotency_key: str | None,
                         source_kind: str, source_id: str) -> str:
    key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    seed = key or json.dumps(
        {"ops": normalized_ops, "source": f"{source_kind}:{source_id}"},
        ensure_ascii=False, sort_keys=True,
    )
    return "onb_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


async def apply_onboarding_identity_ops(
    ops: object,
    *,
    source_kind: str = "",
    source_id: str = "",
    operator: str = "onboarding-worker",
    idempotency_key: str | None = None,
    runner=None,
) -> dict:
    """受控内部身份写入口：仅供服务端开通任务调用，不暴露为 HTTP 路由。

    返回稳定结果字典（永不抛出未处理异常、不泄露 SQL / 命令行原始输出）：
      {
        "ok": bool, "status": "applied" | "failed",
        "error": None | "unsupported_provision_op" | "identity_scope_invalid" | "identity_apply_failed",
        "retryable": bool, "change_id": str | None, "ops_count": int, "replayed": bool,
      }

    约定：
    - 只接受 `org.member.upsert`、`team.member.upsert`、`team.upsert`、`project.upsert`；
      team/project upsert 仅允许修改 `models`，其他字段若提供必须与现状一致，避免覆盖名称/归属。
    - 执行前校验目标组织/团队/项目存在且启用、租户与层级匹配、用户存在；身份库不可读按失败关闭。
    - 通过既有 `_run_admin` / `admin apply` 变更通道执行；相同 `idempotency_key` 生成确定性
      change_id，重复调用由网关按幂等重放处理（upsert 不产生重复成员关系）；也可注入 runner 测试。
    - 网关失败（非 0 退出码、报告不成功、执行器异常）统一映射为 identity_apply_failed 且
      retryable=True，由调用方保留任务并重试；空 ops 列表作为无操作成功返回。
    """
    main = _main()
    normalized, error = _normalize_onboarding_ops(main, ops)
    if error is not None:
        return _provision_result(
            ok=False, error=error, change_id=None, ops_count=0, retryable=False
        )
    assert normalized is not None
    change_id = _onboarding_change_id(normalized, idempotency_key, source_kind, source_id)
    if not normalized:
        return _provision_result(ok=True, error=None, change_id=change_id, ops_count=0)
    reason = f"{source_kind}:{source_id}" if source_kind or source_id else "onboarding"
    doc = {
        "change_id": change_id,
        "actor": str(operator or "onboarding-worker"),
        "reason": reason[:500],
        "source_ip": "internal",
        "ops": normalized,
    }
    executor = runner or _run_admin
    try:
        code, report, _detail, _secret = await executor(doc, plan_only=False)
    except Exception:
        return _provision_result(
            ok=False, error=ONBOARDING_APPLY_FAILED, change_id=change_id,
            ops_count=len(normalized), retryable=True,
        )
    ok = code == 0 and isinstance(report, dict) and report.get("ok") is True
    if not ok:
        return _provision_result(
            ok=False, error=ONBOARDING_APPLY_FAILED, change_id=change_id,
            ops_count=len(normalized), retryable=True,
        )
    return _provision_result(
        ok=True,
        error=None,
        change_id=change_id,
        ops_count=len(normalized),
        replayed=bool(report.get("replayed")),
    )


def _validate_change_proposal(
    proposal_id: str, ops: object
) -> tuple[JSONResponse | None, dict | None]:
    """带提案编号的变更文档：校验提案状态与文档一致性；返回（错误响应, 提案详情）。"""
    main = _main()
    try:
        detail = main.tracking_store.get_proposal(main.ADMIN_DB, proposal_id)
    except main.tracking_store.TrackingNotReady as exc:
        return JSONResponse({"error": "tracking_not_ready", "detail": str(exc)}, status_code=503), None
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": "tracking_not_ready", "detail": "跟踪数据读取失败：" + type(exc).__name__},
            status_code=503,
        ), None
    if detail is None:
        return JSONResponse(
            {"error": "tracking_proposal_not_found", "detail": f"找不到跟踪提案：{proposal_id}"},
            status_code=404,
        ), None
    problem = main.tracking_workflow.validate_plan_proposal(
        detail["proposal"], ops if isinstance(ops, list) else []
    )
    if problem is not None:
        status, code, message = problem
        return JSONResponse({"error": code, "detail": message}, status_code=status), None
    return None, detail
