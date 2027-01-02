"""AiGateway 管理面 API + 静态资源托管。

职责：
- 会话：账号密码登录换服务端会话（HttpOnly Cookie），所有 /api/* 挂在会话后；
- 代理：浏览器不持有网关管理令牌，转发时由本服务注入；
- 托管：生产环境一个进程同时服务 dist/ 与 /api。
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from server.auth.store import (
    AuthError,
    AuthStore,
    LoginRateLimiter,
    admin_db_path_from_env,
    max_sessions_per_account,
    session_idle_ttl_seconds,
    session_max_ttl_seconds,
)
from server.auth.permissions import (
    ACTIONS,
    DYNAMIC,
    INTERNAL_ROLES,
    PUBLIC,
    ROLES_ZH,
    SELF,
    PermissionStore,
    PermissionStoreError,
    actions_for_ops,
    audit_filter_for,
    classify_route,
    evaluate,
    matrix_payload,
)
from server.system.backups import (
    backup_dirs_from_env,
    build_backup_args,
    scan_backup_dirs,
)
from server.pricing import service as pricing_service
from server.pricing import drafts as pricing_drafts_service
from server.pricing import simulate as pricing_simulate_service
from server.subscriptions import access as subscription_access
from server.subscriptions import lifecycle as subscription_lifecycle_service
from server.subscriptions import service as subscription_service
from server.system import gateway_routes as gateway_routes_module
from server.system import routes as system_routes_module
from server.system import catalog_governance as catalog_governance_module
from server.system import alerts as alerts_module
from server.auth import bindings as bindings_module
from server.auth import password_reset as password_reset_module
from server.system.gateway_routes import (
    gateway_circuits,
    gateway_config,
    gateway_reload,
    gateway_routes,
    gateway_schema,
    gateway_status,
    gateway_version,
    health,
    presets,
)
from server.system.routes import (
    changes,
    create_system_backup,
    system_backups,
    system_config,
    system_usage_timezone,
)
from server.auth import routes as auth_routes
from server.onboarding import mail as onboarding_mail
from server.onboarding import retry_worker as onboarding_retry
from server.onboarding import routes as onboarding_routes
from server.onboarding import sso_routes
from server.auth.context import (
    _LOGIN_LIMITER,
    _REAUTH_LIMITER,
    _account_public,
    _actor_id,
    _admin_db_unavailable,
    _auth_error,
    _client_ip,
    _forbidden,
    _get_auth_store,
    _get_permission_store,
    _json_body,
    _permissions_for_account,
    _role_of,
    _session,
    _set_account_cookie,
)
from server.auth.routes import (
    _set_account_enabled,
    auth_invite_accept,
    auth_invite_info,
    auth_permissions_matrix,
    change_auth_password,
    create_auth_account,
    disable_auth_account,
    enable_auth_account,
    invite_auth_account,
    list_auth_accounts,
    list_auth_events,
    list_auth_sessions,
    login,
    logout,
    reauth,
    reset_auth_account_password,
    revoke_auth_session,
    revoke_other_auth_sessions,
    session,
    set_auth_account_role,
)
from server.system import change_routes as change_routes_module
from server.system import write_confirm as write_confirm_module
from server.system.change_flow import (
    _REDACT_KEYS,
    _change_context,
    _check_ops_permission,
    _gateway_client,
    _gateway_reload,
    _gateway_sees_expiry,
    _plans,
    _prune_plans,
    _redact,
    _run_admin,
    _sensitive_ops,
    _touches_keys_store,
    _used_tokens,
    _validate_change_proposal,
)
from server.system.change_routes import (
    change_apply,
    change_plan,
)
from server.system import inventory_routes as inventory_routes
from server.system import playground_routes as playground_routes
from server.usage import routes as usage_routes
from server.system.inventory_routes import (
    endpoints,
    probe_endpoint,
    provider_models,
    providers,
)
from server.usage.routes import (
    dictionary,
    keys,
    organizations,
    usage_aggregate,
    usage_events,
    usage_facets,
    usage_summary,
)
from server.system.change_records import (
    CHANGE_CATEGORIES,
    _changes_legacy,
    _load_changes,
)
from server.core.key_status import (
    _KEY_USAGE_LOOKUP_MAX,
    _key_usage,
    _load_key_status_maps,
    _new_model_key_status,
    _not_expired,
    _usage_offset_minutes,
)
from server.core.read_helpers import (
    _RFC3339_SECONDS,
    _decode_json_lists,
    _optional_columns,
    _rfc3339_unix,
    _select_columns,
)
from server.pricing import routes as pricing_routes
from server.pricing.routes import (
    _price_state,
    _subscription_error_response,
    costs_allocation,
    costs_allocation_run,
    costs_periods,
    costs_subscription_bills,
    prices,
    pricing_billing_plan_detail,
    pricing_billing_plan_holding_detail,
    pricing_billing_plan_holdings,
    pricing_billing_plan_versions,
    pricing_billing_plans,
    pricing_credit_ledger,
    pricing_credit_pack_detail,
    pricing_credit_pack_versions,
    pricing_credit_packs,
    pricing_fee_detail,
    pricing_fee_versions,
    pricing_fees,
    pricing_official_drafts,
    pricing_rule_detail,
    pricing_rule_versions,
    pricing_rules,
    pricing_simulate,
    pricing_subscription_templates,
    subscription_detail,
    subscription_verify_key,
    subscriptions_list,
)
from server.tracking import common as tracking_common
from server.tracking import lifecycle as tracking_lifecycle
from server.tracking.lifecycle import (
    _build_tracking_runner,
    _tracking_allow_loopback,
    _tracking_env_flag,
    _tracking_notify,
    _tracking_scheduler_loop,
    start_tracking_scheduler,
    stop_tracking_scheduler,
    tracking_timezone_offset_minutes,
)
from server.tracking import runner as tracking_runner_service
from server.tracking import scheduler as tracking_scheduler_service
from server.tracking import store as tracking_store
from server.tracking import workflow as tracking_workflow
from server.auth.permission_audit import permission_changes
from server.usage.summary import (
    DAY_OFFSET_KEY,
    UsageSummaryError,
    aggregate as aggregate_usage,
    facets as facet_usage,
    impact_key_calls as impact_key_calls_daily,
    impact_models as impact_models_daily,
    impact_org_calls as impact_org_calls_daily,
    key_usage as key_usage_daily,
    normalize_offset,
    offset_label,
    parse_offset_minutes,
    registry_day_offset_raw,
    reporting_offset_minutes,
    stored_day_offset,
    summary as summary_usage,
    timezone_fields,
)
from server.usage.health import (
    normalize_gateway_health,
    stored_usage_rebuilt_at,
    usage_db_health,
)

from server.usage.impact import (
    _affected_models,
    _changed_ids,
    _estimate_impact,
    _key_ids,
    _key_impact,
    _key_recent_calls,
    _org_ids,
    _org_impact,
    _org_recent_calls,
    team_lifecycle_affected_orgs,
    team_member_affected_orgs,
    team_preview_affected_orgs,
)


GATEWAY_BASE_URL = os.environ.get("GATEWAY_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
# 给浏览器侧的客户端地址：管理面容器里访问网关常用内网主机名（如 http://gateway:8080），
# 这个地址发给用户复制就得是用户机器能访问的地址；没配时退回 GATEWAY_BASE_URL。
GATEWAY_PUBLIC_URL = (os.environ.get("GATEWAY_PUBLIC_URL") or GATEWAY_BASE_URL).strip().rstrip("/")
GATEWAY_ADMIN_TOKEN = os.environ.get("GATEWAY_ADMIN_TOKEN", "")
COOKIE_NAME = "agw_session"
COOKIE_SECURE = os.environ.get("ADMIN_COOKIE_SECURE", "0") == "1"
ADMIN_DB = admin_db_path_from_env()
# V1.6 SSO 提供商注册表注入点（测试可替换；默认按环境变量构建，不打印 secret）。
_SSO_REGISTRY = None


def get_sso_registry():
    if _SSO_REGISTRY is not None:
        return _SSO_REGISTRY
    override = getattr(sso_routes, "_REGISTRY_OVERRIDE", None)
    if override is not None:
        return override
    return sso_routes.build_registry_from_env()
DIST = Path(os.environ.get("ADMIN_DIST", Path(__file__).resolve().parent.parent / "dist"))
REGISTRY_DB = os.environ.get("GATEWAY_REGISTRY_SQLITE_PATH", "")
KEYS_DB = os.environ.get("GATEWAY_KEYS_SQLITE_PATH", "")
GATEWAY_LOG = os.environ.get("GATEWAY_LOG_PATH", "")
USAGE_DB = os.environ.get("GATEWAY_USAGE_SQLITE_PATH", "")
BACKUP_DIRS = backup_dirs_from_env(ADMIN_DB, os.environ.get("GATEWAY_BACKUP_DIRS"))
# 写入路径：管理面只做「谁在改、改什么」，落库永远交给网关二进制的 admin apply。
GATEWAY_BIN = os.environ.get("GATEWAY_BIN") or shutil.which("ai-gateway-passthrough") or ""
PLAN_TTL_SECONDS = int(os.environ.get("CHANGE_PLAN_TTL_SECONDS", "600"))
# M2.8 / M8.2：估「谁会受影响」时往回看多少天的用量
IMPACT_WINDOW_DAYS = int(os.environ.get("CHANGE_IMPACT_WINDOW_DAYS", "30"))

logger = logging.getLogger("agw.admin")


def _configure_admin_logging() -> None:
    """显式配置 agw.admin 应用日志：uvicorn 默认不配置 root，未显式配置时 INFO 被丢弃（只剩 WARNING 走 lastResort）。

    只绑定 agw.admin 自己的处理器并停止向 root 传播，不碰 uvicorn 的 logger，避免重复打印 access/error 日志。
    现有 INFO 调用（change.plan/apply、usage.rebuild、tracking 调度、system.backup）只记操作元数据，不含凭据/口令。
    """
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_configure_admin_logging()
CORS_ORIGINS = [o.strip() for o in os.environ.get("ADMIN_CORS_ORIGINS", "http://localhost:5177,http://localhost:5173").split(",") if o.strip()]

app = FastAPI(title="AiGateway Admin", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)



# ── 会话 ──────────────────────────────────────────────
# M9.4 敏感操作二次验证：当前密码核对、短时一次性凭证、按计划上下文绑定。
REAUTH_SCOPE = "change.apply"
REAUTH_TTL_SECONDS = 300
SENSITIVE_CHANGE_OPS = frozenset({
    "key.create", "key.revoke", "key.set_expiry", "key.block", "key.unblock", "key.delete",
    "org.delete", "user.delete", "team.delete", "project.delete",
    "provider.set_secret",
    "mcp_credential.set",
    "price.publish", "price_rule.publish", "provider_fee.publish",
    "credit_pack.publish", "credit_ledger.append",
    "billing_plan.publish", "billing_plan_holding.upsert",
    "model_alias.upsert", "endpoint_price_binding.upsert", "endpoint_price_binding.remove",
    "subscription_cost.record",
    "subscription_binding.upsert", "subscription_binding.remove",
    "quota.upsert", "quota.remove", "model_group.upsert",
})
_MUST_CHANGE_ALLOWED = {
    "/api/auth/session",
    "/api/auth/password/change",
    "/api/auth/logout",
    "/api/auth/sessions",
}
_MUST_CHANGE_PUBLIC_PREFIXES = (
    "/api/auth/login",
    "/api/auth/register/",
    "/api/auth/register",
    "/api/auth/invite/",
    "/api/auth/invite/accept",
    "/api/auth/sso/",
    "/api/health",
)
_MUST_CHANGE_ALLOWED_PATHS = {"/api/auth/invite/accept"}




























_TEAM_INVITE_LIST_ROUTE = re.compile(r"^/api/teams/([^/]+)/invitations$")
_TEAM_INVITE_ACTION_ROUTE = re.compile(r"^/api/teams/([^/]+)/invitations/([^/]+)/(?:resend|revoke)$")


def _team_invite_route_team_id(method: str, path: str) -> str | None:
    """命中四个已登记团队邀请路由时返回路径中的 team_id，否则返回 None（精确形状，不做宽匹配）。"""
    verb = method.upper()
    if verb in ("GET", "POST"):
        match = _TEAM_INVITE_LIST_ROUTE.match(path)
        if match:
            return match.group(1)
    if verb == "POST":
        match = _TEAM_INVITE_ACTION_ROUTE.match(path)
        if match:
            return match.group(1)
    return None


def _path_registered_on_other_method(path: str) -> bool:
    """路径已登记为某个 /api/ 路由（方法可能不同），把方法不匹配交给路由层返回 405。"""
    from starlette.routing import compile_path

    def flatten(routes):
        for route in routes:
            original = getattr(route, "original_router", None)
            if original is not None:
                yield from flatten(getattr(original, "routes", []))
            else:
                yield route

    for route in flatten(app.routes):
        route_path = getattr(route, "path", None)
        if not route_path or not str(route_path).startswith("/api/"):
            continue
        regex, _, _ = compile_path(route_path)
        if regex.match(path):
            return True
    return False


@app.middleware("http")
async def enforce_password_change(request: Request, call_next):
    """先拦强制改密，再按动作做默认拒绝的权限校验（PUBLIC/SELF/DYNAMIC 放行）。"""
    path = request.url.path
    if path.startswith("/api/"):
        requirement = classify_route(request.method, path)
        open_path = path in _MUST_CHANGE_ALLOWED or path in _MUST_CHANGE_ALLOWED_PATHS or any(
            path.startswith(prefix) for prefix in _MUST_CHANGE_PUBLIC_PREFIXES
        )
        ctx = None if (requirement and requirement[0] == "public") else _session(request)
        if not open_path and ctx is not None and ctx.get("must_change_password"):
            return JSONResponse(
                {"error": "must_change_password", "message": "请先修改密码。"},
                status_code=403,
            )
        if ctx is not None and requirement is not None:
            kind, action = requirement
            if kind == "action" and action:
                role = _role_of(ctx.get("account_id"))
                bound = False
                if role in ("org_admin", "org_member", "internal_member"):
                    from server import main as main_module
                    from server.auth import bindings as bindings

                    bound = bindings.bound_ok(main_module, ctx.get("account_id"))
                decision = evaluate(role, action, bound=bound)
                if not decision.allowed:
                    # #480：组织目录/详情对无绑定或绑定失效账号按「看不到任何组织」处理：
                    # 放行到只读处理层，由数据范围失败关闭返回空目录与 404（不泄露存在性）。
                    org_read_route = action == "identity.read" and re.match(
                        r"^/api/organizations(?:/[^/]+)?$", path
                    ) is not None
                    allowed_by_org_read = org_read_route and decision.reason in ("no_role", "no_binding")
                    # #142 C1：独立团队管理员经四个已登记团队邀请路由放行到处理器，
                    # 处理器仍是范围权威（团队启用、角色、团队管理员与邀请资格）。
                    allowed_team_invite = False
                    if (
                        not allowed_by_org_read
                        and action == "team.invite"
                        and decision.reason == "no_binding"
                        and role in ("org_admin", "org_member", "internal_member")
                    ):
                        team_id = _team_invite_route_team_id(request.method, path)
                        if team_id:
                            from server import main as main_module
                            from server.auth import bindings as bindings

                            allowed_team_invite = bindings.is_team_admin(
                                main_module, ctx.get("account_id"), team_id
                            )
                    if not (allowed_by_org_read or allowed_team_invite):
                        return _forbidden(action, reason=decision.reason)
        elif ctx is not None and requirement is None:
            if _path_registered_on_other_method(path):
                return await call_next(request)
            return JSONResponse(
                {"error": "forbidden", "action": None, "reason": "unregistered_route", "message": "接口未登记权限动作，默认拒绝。"},
                status_code=403,
            )
    return await call_next(request)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _unauthorized() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


# ── 认证 / 账号 / 会话 / 邀请 / 改密 / 权限事件路由（APIRouter：注册顺序与原路由块一致）──
app.include_router(auth_routes.router)
app.include_router(onboarding_routes.router)
app.include_router(sso_routes.router)
app.include_router(gateway_routes_module.router)

# ── 网关代理（全部需要会话）──────────────────────────
async def _forward(request: Request, path: str, method: str, body: bytes | None = None, timeout: float = 10.0) -> JSONResponse:
    if _session(request) is None:
        return _unauthorized()
    if not GATEWAY_ADMIN_TOKEN:
        return JSONResponse({"error": "admin_token_not_configured"}, status_code=503)

    headers = {"Authorization": f"Bearer {GATEWAY_ADMIN_TOKEN}", "Accept": "application/json"}
    if body:
        headers["Content-Type"] = "application/json"
    try:
        async with _gateway_client(timeout) as client:
            upstream = await client.request(method, f"{GATEWAY_BASE_URL}{path}", headers=headers, content=body)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": "gateway_unreachable", "detail": type(exc).__name__}, status_code=502)

    if upstream.status_code == 401:
        # 网关拒绝管理面令牌属于配置问题，不能把 401 透传给浏览器触发登出
        return JSONResponse({"error": "gateway_auth_failed"}, status_code=503)
    try:
        body = upstream.json()
    except ValueError:
        body = {"error": "gateway_invalid_json", "status": upstream.status_code}
    return JSONResponse(body, status_code=upstream.status_code)














_MODEL_NAME = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,128}$")






async def _record_reload(ip: str, reload_info: dict, follow_up: str | None, actor: str = "admin") -> None:
    """把一次重载记进审计（M9.1 的「重载」分类）。

    只记审计、不改数据，仍然由网关二进制来写——审计表只有它一个写入方。
    记不上也不能影响重载本身的响应：只记日志。
    已知的覆盖不到：有人拿令牌直接调网关的重载接口，这里不会知道；登记库坏掉时
    写前校验会拒绝这一行（重载失败的那一条恰恰写不进去）。
    """
    if not GATEWAY_BIN or not REGISTRY_DB:
        return
    reason = f"应用 {follow_up} 后自动重载" if follow_up else "手动重载"
    if reload_info.get("ok"):
        loaded = reload_info.get("endpoint_count")
        outcome = "ok"
        detail = f"已加载 {loaded} 个接入点" if loaded is not None else "网关已换新快照"
    else:
        outcome = "failed"
        detail = _reload_failure_text(reload_info.get("detail"))[:300]
    doc = {
        "change_id": "r_" + uuid.uuid4().hex[:20],
        "actor": str(actor or "admin"),
        "reason": reason,
        "source_ip": ip,
        "ops": [],
        "kind": "reload",
        "detail": detail,
        "outcome": outcome,
    }
    try:
        code, _, stderr, _ = await _run_admin(doc, plan_only=False)
        if code != 0:
            logger.warning("reload audit not written: exit=%s %s", code, stderr[:200])
    except Exception as exc:  # 审计失败不能拖垮重载
        logger.warning("reload audit failed: %s", type(exc).__name__)


def _reload_failure_text(detail: object) -> str:
    """重载失败的原因翻成给人看的话。审计是给人查的，不该是一串程序里的类别名。"""
    text = str(detail or "结果未知")
    # 手动重载拿到的是网关接口的错误码；应用后的自动重载拿到的是「错误码: 异常类别」
    if text == "gateway_unreachable":
        return "网关不可达"
    if text.startswith("gateway_unreachable:"):
        return "网关不可达（" + text.split(":", 1)[1].strip() + "）"
    if text == "admin_token_not_configured":
        return "管理面没有配置网关管理令牌"
    if text == "gateway_auth_failed":
        return "网关管理令牌错误（管理面与网关不一致）"
    if text == "admin_surface_disabled":
        return "网关管理接口未开启"
    if text == "registry_not_configured":
        return "网关未配置登记库"
    return text


def _reload_outcome(response: JSONResponse) -> dict:
    try:
        body = json.loads(bytes(response.body))
    except (TypeError, ValueError):
        body = {}
    if response.status_code < 400 and body.get("reloaded"):
        return {"ok": True, "endpoint_count": body.get("endpoint_count")}
    return {"ok": False, "detail": body.get("reason_text") or body.get("reason") or body.get("error") or f"HTTP {response.status_code}"}




# ── 登记库只读查询（网关没有列表接口，管理面只读直连）──
# 展示用列（图标、品牌色、多模态、思考档位）是后加的，老库可以缺。列表接口先问一句库的实际情况：
# 列在就一并带出来，不在就不带这个键——是「不带键」，不是 null（null 表示「有这一列、但没登记」）。
# 所以前端类型里这几个字段都按可选处理。
_ENDPOINT_DISPLAY_COLUMNS = ("input_modalities", "effort_levels", "effort_default")
# 接入方（M2.1）：图标、品牌色，加上模板键、官网、取 key 链接、排序与凭证状态三列。
# credential_ciphertext 故意不取——密文对它自己的保险柜之外没有用途，列表更不该拿。
_PROVIDER_DISPLAY_COLUMNS = (
    "logo",
    "logo_color",
    "type",
    "website",
    "api_key_url",
    "sort_order",
    "credential_mode",
    "credential_hint",
    "credential_fingerprint",
)
# 密钥表上签发用得到的四个可选列（M4.1）：建库脚本建全，老库可以缺。到期列数据面要读，其余三列只给人看。
_KEY_OPTIONAL_COLUMNS = (
    "expires_at", "key_prefix", "created_at", "note", "allowed_models", "blocked", "key_alias",
    "user_id", "organization_id", "team_id", "project_id", "agent_id", "is_service_account",
)


def _builtin_tenant_id() -> str:
    """单租户内置参数：不向用户暴露；沿用身份库已有行的 tenant_id，空库默认 t1。"""
    if KEYS_DB and Path(KEYS_DB).exists():
        try:
            conn = sqlite3.connect(f"file:{KEYS_DB}?mode=ro", uri=True, timeout=5)
            try:
                for table in ("organizations", "dictionary_entries", "virtual_keys", "users"):
                    try:
                        row = conn.execute(
                            f"SELECT tenant_id FROM {table} WHERE tenant_id IS NOT NULL AND tenant_id != '' LIMIT 1"
                        ).fetchone()
                    except sqlite3.Error:
                        continue
                    if row and row[0]:
                        return str(row[0])
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return "t1"




def _inject_builtin_tenant(ops: list) -> None:
    """把内置租户参数写进身份库写操作；用户不需要也不应该填租户。"""
    default = _builtin_tenant_id()
    for op in ops:
        if not isinstance(op, dict):
            continue
        name = op.get("op")
        if name == "org.upsert":
            op["tenant_id"] = default
        elif name == "dictionary.upsert":
            op["tenant_id"] = default
        elif name in ("user.upsert", "team.upsert", "project.upsert", "agent.upsert"):
            op["tenant_id"] = default


# ── 虚拟 Key 只读查询 ────────────────────────────────
_ENDPOINT_ID = re.compile(r"^[a-z0-9_-]{1,64}$")






# ── 用量汇总：只读网关落库的 usage_daily 日汇总表（M5.2 / M5.3）──
def _usage_summary_error(exc: UsageSummaryError) -> JSONResponse:
    status = 422 if exc.code == "invalid_parameters" else 503
    body: dict = {"error": exc.code}
    if exc.detail:
        body["detail"] = exc.detail
    return JSONResponse(body, status_code=status)






# ── 用量事件检索（M5.1）与访问审计（M9.2）：同一份数据的两个问法 ──────
# 只读查询网关落库的 usage_events。筛选条件一律参数化绑定，不拼接 SQL。
# 事件里只有归属与计量字段，本来就没有请求内容；接口也只输出这组固定字段。

_STATUS_CLASSES = {"2xx": 200, "4xx": 400, "5xx": 500}

# 查询结果的固定列。契约测试会核对，多一个「像内容」的字段都不行。
EVENT_COLUMNS = [
    "request_id", "ts", "org_id", "org_kind", "subject_kind", "subject_id", "virtual_key_id",
    "project_id", "application_id", "tool_id", "model", "endpoint_id", "status_code",
    "tokens_in", "tokens_out", "cached_tokens", "usage_state", "latency_ms", "ttft_ms",
    "mcp_tool_calls", "mcp_rounds", "upstream_attempts", "circuit_probe",
    "project_source", "application_source", "tool_source",
    "key_type", "key_project_id",
]


def _usage_query(sql: str, args: list) -> list[dict]:
    conn = sqlite3.connect(f"file:{USAGE_DB}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _usage_ready() -> JSONResponse | None:
    if not USAGE_DB or not Path(USAGE_DB).exists():
        return JSONResponse({"error": "usage_db_not_configured"}, status_code=503)
    return None






# ── 变更写入：plan / apply（唯一写入方是网关二进制 admin apply）──
















# ── 库存 / 接入点 / 身份 / 用量读路由（APIRouter：注册顺序与原路由块一致）──
app.include_router(inventory_routes.router)
app.include_router(usage_routes.router)
app.include_router(inventory_routes.providers_router)
app.include_router(playground_routes.router)


# ── 价格表 / 订阅 / 成本只读路由（APIRouter 注册；实现见 server/pricing_routes.py）──
app.include_router(pricing_routes.router)














# ── 变更写入路由（APIRouter：注册顺序与原路由块一致）──
app.include_router(change_routes_module.router)
app.include_router(write_confirm_module.router)


# ── 系统配置 / 备份 / 统计时区 / 变更记录路由（APIRouter：注册顺序与原路由块一致）──
app.include_router(system_routes_module.router)


# ── 上游动态跟踪调度接线（M15 / V1.2 WP5A）──────────────────────────────


















@app.on_event("startup")
async def _on_startup_tracking_scheduler() -> None:
    await start_tracking_scheduler()


@app.on_event("shutdown")
async def _on_shutdown_tracking_scheduler() -> None:
    await stop_tracking_scheduler()


async def start_subscription_lifecycle_scheduler(*args, **kwargs):
    return await subscription_lifecycle_service.start_subscription_lifecycle_scheduler(*args, **kwargs)


async def stop_subscription_lifecycle_scheduler() -> None:
    await subscription_lifecycle_service.stop_subscription_lifecycle_scheduler()


@app.on_event("startup")
async def _on_startup_subscription_lifecycle() -> None:
    await start_subscription_lifecycle_scheduler()


@app.on_event("shutdown")
async def _on_shutdown_subscription_lifecycle() -> None:
    await stop_subscription_lifecycle_scheduler()


def _mail_worker_disabled() -> bool:
    """测试/禁用环境变量：ADMIN_MAIL_WORKER_DISABLED=1 时不启动后台投递线程。"""
    raw = os.environ.get("ADMIN_MAIL_WORKER_DISABLED", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _mail_worker_store():
    """每次轮询按当前配置解析入驻仓储，保持测试对 ADMIN_DB/_get_auth_store 的 patch 生效。"""
    raw = _get_auth_store()
    return onboarding_mail.onboarding_store_for(raw, ADMIN_DB)


@app.on_event("startup")
async def _on_startup_mail_worker() -> None:
    if _mail_worker_disabled():
        return
    try:
        onboarding_mail.start_worker(store_provider=_mail_worker_store)
    except Exception as exc:  # noqa: BLE001 - worker 启动失败不阻塞只读接口
        logger.warning("mail worker start failed: %s", type(exc).__name__)


@app.on_event("shutdown")
async def _on_shutdown_mail_worker() -> None:
    try:
        onboarding_mail.stop_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("mail worker stop failed: %s", type(exc).__name__)


def _onboarding_retry_worker_disabled() -> bool:
    """测试/禁用环境变量：ONBOARDING_RETRY_WORKER_DISABLED=1 时不启动自动重跑线程。"""
    raw = os.environ.get("ONBOARDING_RETRY_WORKER_DISABLED", "")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _onboarding_retry_worker_store():
    raw = _get_auth_store()
    return onboarding_mail.onboarding_store_for(raw, ADMIN_DB)


def _onboarding_retry_worker_main():
    import sys

    return sys.modules[__name__]


@app.on_event("startup")
async def _on_startup_onboarding_retry_worker() -> None:
    if _onboarding_retry_worker_disabled():
        return
    try:
        onboarding_retry.start_worker(
            store_provider=_onboarding_retry_worker_store,
            main_provider=_onboarding_retry_worker_main,
        )
    except Exception as exc:  # noqa: BLE001 - worker 启动失败不阻塞接口
        logger.warning("onboarding retry worker start failed: %s", type(exc).__name__)


@app.on_event("shutdown")
async def _on_shutdown_onboarding_retry_worker() -> None:
    try:
        onboarding_retry.stop_worker()
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding retry worker stop failed: %s", type(exc).__name__)


# ── 对话通道（M12.1）──────────────────────────────────
# 放在托管之前：SPA 的兜底路由会把没匹配到的 /api/* 也接过去。
from server.chat.routes import router as chat_router
from server.chat.form_routes import router as form_router  # noqa: E402
from server.tracking.api import router as tracking_router  # noqa: E402

app.include_router(chat_router)
app.include_router(form_router)
app.include_router(tracking_router)
app.include_router(catalog_governance_module.router)
app.include_router(alerts_module.router)
app.include_router(password_reset_module.router)


# ── 托管 dist ─────────────────────────────────────────
# index.html 是唯一「文件名不变、内容会变」的产物：不告诉浏览器回源核对，
# 它就会拿启发式缓存继续跑旧前端壳（重建后表现成「页面没变化」）。带哈希的
# 静态资源挂在 /assets 下，文件名随内容变，照旧由浏览器缓存。
INDEX_HEADERS = {"Cache-Control": "no-cache"}

if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{full_path:path}")
async def spa(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse({"error": "not_found"}, status_code=404)
    candidate = (DIST / full_path).resolve()
    if full_path and candidate.is_file() and str(candidate).startswith(str(DIST.resolve())):
        return FileResponse(candidate)
    index = DIST / "index.html"
    if index.is_file():
        return FileResponse(index, headers=INDEX_HEADERS)
    return JSONResponse({"error": "ui_not_built", "detail": "run npm run build"}, status_code=404)


def __getattr__(name: str):
    """调度状态在 tracking.lifecycle 单例模块里；main 属性按需透出（测试读取 main._TRACKING_SCHEDULER_*）。"""
    if name in ("_TRACKING_SCHEDULER_TASK", "_TRACKING_SCHEDULER_STOP"):
        return getattr(tracking_lifecycle, name)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
