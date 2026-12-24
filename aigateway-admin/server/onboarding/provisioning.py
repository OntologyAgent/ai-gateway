"""默认开通计划与幂等开通任务执行器。

- `build_provision_plan` 把策略转换成只含必要字段的身份库 upsert 计划；
- `run_job` / `retry_job` 通过 WP03 的受控 `apply_onboarding_identity_ops` 入口执行，
  以幂等键领取任务、失败记录稳定错误码并保留可重试状态；failed 任务不会在
  `run_job` 中自动重跑，由 `retry_job`（管理员任务重试接口）重置为 pending 后再执行；
- 不写 SQL/命令原始输出、密码或令牌到日志、响应与任务记录。
"""

from __future__ import annotations

import inspect
import os
import sqlite3
from collections.abc import Mapping
from typing import Any

from server.auth import identity_sync
from server.auth.store import AuthError, utc_iso
from server.onboarding import policy as policy_mod
from server.system import change_flow as default_change_flow

ERROR_NOT_FOUND = "onboarding_job_not_found"
ERROR_PAYLOAD_INVALID = "onboarding_job_payload_invalid"
ERROR_INTERNAL = "provisioning_internal_error"
ERROR_UNSUPPORTED_OP = "provisioning_unsupported_op"
ERROR_TARGET_INVALID = "provisioning_target_invalid"
ERROR_APPLY_FAILED = "provisioning_apply_failed"

RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
MAX_JOB_ATTEMPTS_DEFAULT = 5
MAX_JOB_ATTEMPTS_ENV = "ONBOARDING_JOB_MAX_ATTEMPTS"

OPERATOR = "onboarding-worker"
PAYLOAD_SCHEMA_VERSION = 1

_ALLOWED_OPS: dict[str, frozenset[str]] = {
    "org.member.upsert": frozenset(
        {"op", "user_id", "organization_id", "user_role", "enabled"}
    ),
    "team.member.upsert": frozenset({"op", "team_id", "user_id", "role", "enabled"}),
    "team.upsert": frozenset(
        {
            "op", "id", "tenant_id", "organization_id", "name",
            "team_alias", "description", "models", "enabled",
        }
    ),
    "project.upsert": frozenset(
        {
            "op", "id", "tenant_id", "team_id", "project_alias",
            "name", "description", "models", "enabled",
        }
    ),
}
_ORG_ROLES = frozenset({"org_admin", "org_member"})
_TEAM_ROLES = frozenset({"user", "admin"})
_ERROR_CODE_MAP = {
    "unsupported_provision_op": ERROR_UNSUPPORTED_OP,
    "identity_scope_invalid": ERROR_TARGET_INVALID,
    "identity_apply_failed": ERROR_APPLY_FAILED,
}


def _clean_id(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def max_job_attempts() -> int:
    """开通任务最大尝试次数：默认 5，可用环境变量在 1..50 内调整。"""
    raw = os.environ.get(MAX_JOB_ATTEMPTS_ENV, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return MAX_JOB_ATTEMPTS_DEFAULT
    return max(1, min(value, 50))


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _models_ok(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and bool(item.strip()) for item in value)
    )


def build_provision_plan(policy: Any, account_id: str) -> dict[str, Any]:
    """把入驻策略转换成最小、幂等、可 JSON 序列化的默认开通计划。"""
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("账号编号不能为空。")
    if not isinstance(policy, Mapping):
        raise ValueError("入驻策略无效。")
    org_id = _clean_id(policy.get("default_organization_id"))
    team_id = _clean_id(policy.get("default_team_id"))
    if not org_id:
        raise ValueError("默认组织不能为空。")
    if not team_id:
        raise ValueError("默认团队不能为空。")
    org_role = policy.get("default_org_role", "org_member")
    if org_role not in policy_mod.ALLOWED_DEFAULT_ORG_ROLES:
        raise ValueError("默认组织角色无效。")
    team_role = policy.get("default_team_role", "user")
    if team_role not in policy_mod.ALLOWED_DEFAULT_TEAM_ROLES:
        raise ValueError("默认团队角色无效。")
    models = policy_mod.normalize_models(policy.get("default_models", []))
    if not models:
        raise ValueError("默认模型列表不能为空。")
    project_raw = policy.get("default_project_id")
    if project_raw is None:
        project_id: str | None = None
    elif isinstance(project_raw, str):
        project_id = project_raw.strip() or None
    else:
        raise ValueError("默认项目无效。")

    ops: list[dict[str, Any]] = [
        {
            "op": "org.member.upsert",
            "user_id": account_id,
            "organization_id": org_id,
            "user_role": org_role,
            "enabled": True,
        },
        {
            "op": "team.member.upsert",
            "team_id": team_id,
            "user_id": account_id,
            "role": team_role,
            "enabled": True,
        },
        {"op": "team.upsert", "id": team_id, "models": list(models)},
    ]
    if project_id:
        ops.append({"op": "project.upsert", "id": project_id, "models": list(models)})
    return {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "account_id": account_id,
        "organization_id": org_id,
        "org_role": org_role,
        "team_id": team_id,
        "team_role": team_role,
        "project_id": project_id,
        "models": list(models),
        "ops": ops,
    }


def _validate_ops(account_id: str, ops: Any) -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        raise ValueError("invalid onboarding job payload")
    normalized: list[dict[str, Any]] = []
    for op in ops:
        if not isinstance(op, Mapping):
            raise ValueError("invalid onboarding job payload")
        name = op.get("op")
        if not isinstance(name, str) or name not in _ALLOWED_OPS:
            raise ValueError("invalid onboarding job payload")
        if not set(op) <= _ALLOWED_OPS[name]:
            raise ValueError("invalid onboarding job payload")
        if name == "org.member.upsert":
            if (
                not _nonempty_str(op.get("organization_id"))
                or op.get("user_id") != account_id
                or op.get("user_role", "org_member") not in _ORG_ROLES
                or ("enabled" in op and not isinstance(op["enabled"], bool))
            ):
                raise ValueError("invalid onboarding job payload")
        elif name == "team.member.upsert":
            if (
                not _nonempty_str(op.get("team_id"))
                or op.get("user_id") != account_id
                or op.get("role", "user") not in _TEAM_ROLES
                or ("enabled" in op and not isinstance(op["enabled"], bool))
            ):
                raise ValueError("invalid onboarding job payload")
        elif name == "team.upsert":
            if (
                not _nonempty_str(op.get("id"))
                or not _models_ok(op.get("models"))
                or ("enabled" in op and not isinstance(op["enabled"], bool))
            ):
                raise ValueError("invalid onboarding job payload")
        else:  # project.upsert
            if (
                not _nonempty_str(op.get("id"))
                or not _models_ok(op.get("models"))
                or ("enabled" in op and not isinstance(op["enabled"], bool))
            ):
                raise ValueError("invalid onboarding job payload")
        normalized.append(dict(op))
    return normalized


def _validate_payload(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise ValueError("invalid onboarding job payload")
    version = payload.get("schema_version")
    if isinstance(version, bool) or version != PAYLOAD_SCHEMA_VERSION:
        raise ValueError("invalid onboarding job payload")
    account_id = payload.get("account_id")
    if not _nonempty_str(account_id):
        raise ValueError("invalid onboarding job payload")
    return _validate_ops(str(account_id), payload.get("ops"))


def _split_runtime(second: Any) -> tuple[Any, Any]:
    """兼容调用方传 change_flow 模块或 main 作为第二个参数。"""
    if second is None:
        return default_change_flow, None
    if callable(getattr(second, "apply_onboarding_identity_ops", None)):
        return second, None
    return default_change_flow, second


def _resolve_main(change_flow_module: Any, explicit_main: Any) -> Any:
    if explicit_main is not None:
        return explicit_main
    getter = getattr(change_flow_module, "_main", None)
    if callable(getter):
        try:
            return getter()
        except Exception:  # noqa: BLE001 - 取不到运行环境时跳过辅助同步
            return None
    return None


def _audit(
    store: Any, event: str, *, account_id: str | None = None, result: str,
    detail: dict[str, Any],
) -> None:
    try:
        store.record_auth_event(
            event,
            target_account_id=account_id if isinstance(account_id, str) and account_id else None,
            method="onboarding_job",
            result=result,
            detail=detail,
        )
    except Exception:  # noqa: BLE001 - 审计失败不影响任务执行
        pass


def _job_result(
    job_id: str, status: str, *, ok: bool, error: str | None = None,
    retryable: bool = False, attempts: int = 0, available_at: int | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "status": status,
        "ok": ok,
        "applied": status == "applied",
        "error": error,
        "retryable": retryable,
        "attempts": attempts,
        "available_at": available_at,
    }


def _result_from_record(job: Mapping[str, Any]) -> dict[str, Any]:
    status = str(job.get("status") or "")
    attempts = int(job.get("attempts") or 0)
    available_at = job.get("available_at")
    if status == "applied":
        return _job_result(job["id"], "applied", ok=True, attempts=attempts, available_at=available_at)
    if status == "failed":
        return _job_result(
            job["id"], "failed", ok=False, error=job.get("last_error"),
            retryable=bool(job.get("retryable")), attempts=attempts, available_at=available_at,
        )
    return _job_result(job["id"], status or "pending", ok=False, attempts=attempts, available_at=available_at)


def _raw_job_state(store: Any, job_id: str) -> dict[str, Any] | None:
    try:
        with store._ro() as conn:
            row = conn.execute(
                "SELECT status, attempts, last_error, available_at FROM admin_onboarding_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001 - 状态读取失败按不存在处理
        return None
    if row is None:
        return None
    return {
        "status": row["status"],
        "attempts": int(row["attempts"]),
        "last_error": row["last_error"],
        "available_at": row["available_at"],
    }


def _evaluate_alerts(main: Any) -> None:
    """失败后尽力触发一次告警评估；任何异常都不能影响任务状态或接口。"""
    if main is None:
        return
    try:
        from server.system import alerts as alerts_module

        alerts_module.evaluate_all(main)
    except Exception:  # noqa: BLE001 - 告警表未建或评估失败时静默
        pass


def _mark_corrupt_job_failed(store: Any, job_id: str) -> bool:
    now = store.now()
    try:
        with store._tx() as conn:
            cur = conn.execute(
                "UPDATE admin_onboarding_jobs SET status='failed', attempts=attempts+1, "
                "last_error=?, lease_until=NULL, retryable=0, updated_at=? "
                "WHERE id=? AND status IN ('pending','running')",
                (ERROR_PAYLOAD_INVALID, utc_iso(now), job_id),
            )
            return cur.rowcount == 1
    except Exception:  # noqa: BLE001 - 数据库不可用时失败关闭
        return False


def _mark_failed(
    store: Any, job_id: str, claimed: Mapping[str, Any], error_code: str, retryable: bool,
    *, account_id: Any, main: Any = None,
) -> dict[str, Any]:
    attempts = int(claimed.get("attempts") or 1)
    now = store.now()
    effective_retryable = bool(retryable) and attempts < max_job_attempts()
    if effective_retryable:
        delay = min(RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)), RETRY_MAX_SECONDS)
        available_at = now + delay
    else:
        available_at = now
    try:
        marked = store.mark_onboarding_job_failed(
            job_id, error_code, available_at=available_at, retryable=effective_retryable,
        )
    except Exception:  # noqa: BLE001
        marked = False
    _audit(
        store, "onboarding_job_failed", account_id=account_id, result="failed",
        detail={
            "job_id": job_id,
            "source_kind": claimed.get("source_kind"),
            "source_id": claimed.get("source_id"),
            "error": error_code,
            "attempts": attempts,
            "retryable": effective_retryable,
        },
    )
    _evaluate_alerts(main)
    if not marked:
        try:
            latest = store.get_onboarding_job(job_id)
        except Exception:  # noqa: BLE001
            latest = None
        if latest is not None:
            return _result_from_record(latest)
    return _job_result(
        job_id, "failed", ok=False, error=error_code, retryable=effective_retryable,
        attempts=attempts, available_at=available_at,
    )


def _sync_identity_user(
    store: Any, main: Any, payload: Mapping[str, Any], ops: list[dict[str, Any]]
) -> None:
    """把管理库账号镜像到身份库 users（按同 id 对齐）；失败由 change_flow 校验兜底。"""
    if main is None:
        return
    keys_db = getattr(main, "KEYS_DB", None)
    if not keys_db:
        return
    account_id = payload.get("account_id")
    try:
        account = store.get_account(account_id)
    except Exception:  # noqa: BLE001 - 账号不存在或库不可用时交给 change_flow 失败关闭
        return
    org_id = payload.get("organization_id")
    if not _nonempty_str(org_id):
        org_id = next(
            (
                op.get("organization_id")
                for op in ops
                if op.get("op") == "org.member.upsert" and _nonempty_str(op.get("organization_id"))
            ),
            None,
        )
    try:
        identity_sync.ensure_user(keys_db, account, org_id=org_id if isinstance(org_id, str) else None)
    except Exception:  # noqa: BLE001 - 同步失败不阻塞；后续范围校验失败关闭
        pass


def _map_error(raw_error: Any) -> str:
    if isinstance(raw_error, str):
        return _ERROR_CODE_MAP.get(raw_error, ERROR_APPLY_FAILED)
    return ERROR_APPLY_FAILED


async def run_job(
    store: Any,
    change_flow_module: Any = None,
    job: Any = None,
    *,
    job_id: str | None = None,
    runner: Any = None,
    lease_seconds: int = 60,
    main: Any = None,
) -> dict[str, Any]:
    """执行一条开通任务；并发领取只有一个调用会真正执行。"""
    cf_module, runtime_main = _split_runtime(change_flow_module)
    resolved_main = _resolve_main(cf_module, main if main is not None else runtime_main)
    target_id = job_id
    if isinstance(job, str):
        target_id = job
    elif isinstance(job, Mapping) and target_id is None:
        target_id = job.get("id")
    if not isinstance(target_id, str) or not target_id:
        return _job_result("", "not_found", ok=False, error=ERROR_NOT_FOUND)

    try:
        current = store.get_onboarding_job(target_id)
    except AuthError:
        failed = _mark_corrupt_job_failed(store, target_id)
        if failed:
            _audit(
                store, "onboarding_job_failed", result="failed",
                detail={"job_id": target_id, "error": ERROR_PAYLOAD_INVALID},
            )
            _evaluate_alerts(resolved_main)
        state = _raw_job_state(store, target_id)
        status = "failed" if failed or state is None else str(state["status"])
        return _job_result(
            target_id, status, ok=False, error=ERROR_PAYLOAD_INVALID,
            attempts=int(state["attempts"]) if state else 0,
            available_at=state["available_at"] if state else None,
        )
    except Exception:  # noqa: BLE001
        return _job_result(target_id, "failed", ok=False, error=ERROR_INTERNAL)

    if current is None:
        return _job_result(target_id, "not_found", ok=False, error=ERROR_NOT_FOUND)
    if current["status"] in ("applied", "failed"):
        return _result_from_record(current)

    try:
        claimed = store.claim_onboarding_job(target_id, lease_seconds=lease_seconds)
    except AuthError:
        marked = _mark_corrupt_job_failed(store, target_id)
        if marked:
            _evaluate_alerts(resolved_main)
        return _job_result(
            target_id, "failed", ok=False, error=ERROR_PAYLOAD_INVALID,
            attempts=int(current.get("attempts") or 0),
        )
    except Exception:  # noqa: BLE001
        return _job_result(target_id, "failed", ok=False, error=ERROR_INTERNAL)
    if claimed is None:
        try:
            latest = store.get_onboarding_job(target_id)
        except Exception:  # noqa: BLE001
            latest = None
        if latest is not None:
            return _result_from_record(latest)
        return _job_result(target_id, "pending", ok=False)

    payload = claimed.get("payload")
    account_id = payload.get("account_id") if isinstance(payload, Mapping) else None
    try:
        ops = _validate_payload(payload)
    except ValueError:
        now = store.now()
        try:
            store.mark_onboarding_job_failed(
                target_id, ERROR_PAYLOAD_INVALID, available_at=now, retryable=False,
            )
        except Exception:  # noqa: BLE001
            pass
        _audit(
            store, "onboarding_job_failed", account_id=account_id, result="failed",
            detail={
                "job_id": target_id,
                "source_kind": claimed.get("source_kind"),
                "source_id": claimed.get("source_id"),
                "error": ERROR_PAYLOAD_INVALID,
                "attempts": int(claimed.get("attempts") or 1),
                "retryable": False,
            },
        )
        _evaluate_alerts(resolved_main)
        return _job_result(
            target_id, "failed", ok=False, error=ERROR_PAYLOAD_INVALID,
            attempts=int(claimed.get("attempts") or 1), available_at=now,
        )

    _sync_identity_user(store, resolved_main, payload, ops)

    apply_fn = getattr(cf_module, "apply_onboarding_identity_ops", None)
    if not callable(apply_fn):
        return _mark_failed(
            store, target_id, claimed, ERROR_APPLY_FAILED, True,
            account_id=account_id, main=resolved_main,
        )
    kwargs: dict[str, Any] = {
        "source_kind": claimed.get("source_kind") or "",
        "source_id": claimed.get("source_id") or "",
        "operator": OPERATOR,
        "idempotency_key": claimed.get("idempotency_key"),
    }
    if runner is not None:
        kwargs["runner"] = runner
    raw: Any = None
    try:
        raw = apply_fn(ops, **kwargs)
        if inspect.isawaitable(raw):
            raw = await raw
    except Exception:  # noqa: BLE001 - 原始异常不落库不返回
        raw = None

    ok = isinstance(raw, Mapping) and raw.get("ok") is True
    if ok:
        attempts = int(claimed.get("attempts") or 1)
        try:
            marked = store.mark_onboarding_job_applied(target_id)
        except Exception:  # noqa: BLE001
            marked = False
        if marked:
            _audit(
                store, "onboarding_job_applied", account_id=account_id, result="success",
                detail={
                    "job_id": target_id,
                    "source_kind": claimed.get("source_kind"),
                    "source_id": claimed.get("source_id"),
                    "attempts": attempts,
                },
            )
            return _job_result(target_id, "applied", ok=True, attempts=attempts)
        try:
            latest = store.get_onboarding_job(target_id)
        except Exception:  # noqa: BLE001
            latest = None
        if latest is not None:
            return _result_from_record(latest)
        return _job_result(target_id, "applied", ok=True, attempts=attempts)

    error_code = _map_error(raw.get("error") if isinstance(raw, Mapping) else None)
    retryable = True if not isinstance(raw, Mapping) else bool(raw.get("retryable", True))
    return _mark_failed(
        store, target_id, claimed, error_code, retryable,
        account_id=account_id, main=resolved_main,
    )


async def retry_job(
    store: Any,
    job_id: str,
    change_flow_module: Any = None,
    *,
    runner: Any = None,
    main: Any = None,
    lease_seconds: int = 60,
) -> dict[str, Any]:
    """把 failed 任务重置为 pending 并立即尝试执行；已 applied 直接返回成功。"""
    cf_module, runtime_main = _split_runtime(change_flow_module)
    resolved_main = main if main is not None else runtime_main
    if not isinstance(job_id, str) or not job_id:
        return _job_result("", "not_found", ok=False, error=ERROR_NOT_FOUND)
    try:
        current = store.get_onboarding_job(job_id)
    except AuthError:
        now = store.now()
        try:
            with store._tx() as conn:
                conn.execute(
                    "UPDATE admin_onboarding_jobs SET status='pending', lease_until=NULL, "
                    "last_error=NULL, available_at=?, updated_at=? WHERE id=? AND status='failed'",
                    (now, utc_iso(now), job_id),
                )
        except sqlite3.Error:
            pass
        return await run_job(
            store, cf_module, job_id, runner=runner, lease_seconds=lease_seconds,
            main=resolved_main,
        )
    except Exception:  # noqa: BLE001
        return _job_result(job_id, "failed", ok=False, error=ERROR_INTERNAL)

    if current is None:
        return _job_result(job_id, "not_found", ok=False, error=ERROR_NOT_FOUND)
    if current["status"] == "applied":
        return _result_from_record(current)
    if current["status"] == "failed":
        try:
            reset = store.reset_failed_onboarding_job(job_id)
        except Exception:  # noqa: BLE001
            reset = False
        if reset:
            payload = current.get("payload")
            _audit(
                store, "onboarding_job_retried",
                account_id=payload.get("account_id") if isinstance(payload, Mapping) else None,
                result="success",
                detail={
                    "job_id": job_id,
                    "source_kind": current.get("source_kind"),
                    "source_id": current.get("source_id"),
                },
            )
        else:
            try:
                latest = store.get_onboarding_job(job_id)
            except Exception:  # noqa: BLE001
                latest = None
            if latest is not None and latest["status"] == "applied":
                return _result_from_record(latest)
    return await run_job(
        store, cf_module, job_id, runner=runner, lease_seconds=lease_seconds,
        main=resolved_main,
    )
