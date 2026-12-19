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
import subprocess
import time

import httpx
from fastapi.responses import JSONResponse
from urllib.parse import urlparse


_plans: dict[str, dict] = {}
_REDACT_KEYS = {"secret", "plaintext", "key_hash", "token", "authorization"}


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
    prefixes = ("org.", "subject.", "dictionary.", "key.")
    return any(str(op.get("op", "")).startswith(prefixes) for op in doc.get("ops", []) if isinstance(op, dict))


def _prune_plans() -> None:
    main = _main()
    now = time.time()
    for token in [t for t, entry in main._plans.items() if entry["expires_at"] < now]:
        main._plans.pop(token, None)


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
    try:
        body = upstream.json()
    except ValueError:
        body = {}
    if upstream.status_code >= 400:
        reason = body.get("reason") or body.get("error") or f"HTTP {upstream.status_code}"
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


def _check_ops_permission(ctx: dict, ops: object) -> JSONResponse | None:
    main = _main()
    if not isinstance(ops, list):
        return None
    needed = main.actions_for_ops(ops)
    if needed is None:
        return main._forbidden(None, "变更文档含有未登记动作的操作，默认拒绝。", reason="unknown_op")
    role = main._role_of(ctx.get("account_id"))
    for action in needed:
        decision = main.evaluate(role, action)
        if not decision.allowed:
            return main._forbidden(action, reason=decision.reason)
    return None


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
