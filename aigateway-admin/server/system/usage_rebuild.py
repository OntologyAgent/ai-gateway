"""统计时区修改后的自动重载、用量日汇总重建与进程内互斥（#124）。

固定顺序：保存时区 → 重载网关 → 调用网关二进制 admin rebuild-usage-daily 重建日汇总。
重建只交给网关二进制完成（管理面不直接写用量库），审计经网关 admin apply 写入登记库。
进程内锁保护「统计时区保存 + 重载 + 重建」整段与重试入口；重建运行期间 rebuilding 为真。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid

REBUILD_TIMEOUT_SECONDS = 300
RETRY_HINT = "统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建"

_change_lock = asyncio.Lock()
_rebuilding = False


def _main():
    from server import main

    return main


def is_usage_timezone_ops(ops: object) -> bool:
    """判断变更文档是否含统计时区设置（setting.upsert usage.day_offset）。"""
    if not isinstance(ops, list):
        return False
    return any(
        isinstance(op, dict)
        and op.get("op") == "setting.upsert"
        and op.get("key") == "usage.day_offset"
        for op in ops
    )


def is_rebuilding() -> bool:
    return _rebuilding


async def try_acquire_change() -> bool:
    """非阻塞取锁：有统计时区保存或重建在跑时立即返回 False，不排队。"""
    if _change_lock.locked():
        return False
    await _change_lock.acquire()
    return True


def release_change() -> None:
    if _change_lock.locked():
        _change_lock.release()


def _empty_rebuild(*, required: bool, attempted: bool, detail: str) -> dict:
    return {
        "required": required,
        "attempted": attempted,
        "ok": False,
        "detail": detail,
        "offset_minutes": None,
        "timezone_label": None,
        "events": None,
    }


async def _record_usage_rebuild(
    actor: str, ip: str, reason: str, detail: str, outcome: str
) -> None:
    """记一行重建审计（config 分类、空 ops）；审计写失败只记日志，不影响重建结果。"""
    main = _main()
    if not main.GATEWAY_BIN or not main.REGISTRY_DB:
        return
    doc = {
        "change_id": "rb_" + uuid.uuid4().hex[:20],
        "actor": str(actor or "admin"),
        "reason": reason,
        "source_ip": ip,
        "ops": [],
        "kind": "config",
        "detail": str(detail or "")[:300],
        "outcome": outcome,
    }
    try:
        code, _, stderr, _ = await main._run_admin(doc, plan_only=False)
        if code != 0:
            main.logger.warning("usage rebuild audit not written: exit=%s %s", code, str(stderr)[:200])
    except Exception as exc:  # noqa: BLE001 - 审计失败不能拖垮重建
        main.logger.warning("usage rebuild audit failed: %s", type(exc).__name__)


def _audit_reason(change_id: str | None, retry: bool) -> str:
    if retry:
        return "重试重建用量日汇总"
    return "统计时区变更后自动重建用量日汇总（%s）" % (change_id or "")


async def _rebuild_daily(actor: str, ip: str, reason: str) -> dict:
    main = _main()
    global _rebuilding
    args = [
        main.GATEWAY_BIN,
        "admin",
        "rebuild-usage-daily",
        "--registry",
        main.REGISTRY_DB,
        "--usage",
        main.USAGE_DB,
    ]

    def run() -> subprocess.CompletedProcess:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=REBUILD_TIMEOUT_SECONDS,
        )

    result = _empty_rebuild(required=True, attempted=True, detail="重建未完成")
    _rebuilding = True
    try:
        try:
            proc = await asyncio.to_thread(run)
        except subprocess.TimeoutExpired:
            detail = "重建超时（%d 秒），事务已回滚，可重试" % REBUILD_TIMEOUT_SECONDS
            result["detail"] = detail
            main.logger.warning("usage.rebuild timeout actor=%s", actor)
            await _record_usage_rebuild(actor, ip, reason, detail, "failed")
            return result
        except (OSError, subprocess.SubprocessError) as exc:
            detail = "重建失败：%s" % type(exc).__name__
            result["detail"] = detail
            main.logger.warning("usage.rebuild spawn failed: %s", type(exc).__name__)
            await _record_usage_rebuild(actor, ip, reason, detail, "failed")
            return result

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        report = None
        if stdout:
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    report = parsed
            except ValueError:
                report = None
        if proc.returncode == 0 and isinstance(report, dict) and report.get("ok") is True:
            offset = report.get("day_offset_minutes")
            label = report.get("timezone_label")
            events = report.get("events")
            detail = "已按 %s 全量重建日汇总，共 %s 条" % (
                label or main.offset_label(offset if isinstance(offset, int) else 0),
                events if events is not None else 0,
            )
            result.update(
                ok=True,
                detail=detail,
                offset_minutes=offset,
                timezone_label=label,
                events=events,
            )
            main.logger.info(
                "usage.rebuild ok offset=%s events=%s actor=%s", offset, events, actor
            )
            await _record_usage_rebuild(actor, ip, reason, detail, "ok")
            return result

        error = None
        if isinstance(report, dict):
            error = report.get("error")
        detail = str(error or stderr[:400] or ("重建失败（退出码 %s）" % proc.returncode))
        result["detail"] = detail
        main.logger.warning("usage.rebuild failed exit=%s detail=%s", proc.returncode, detail[:200])
        await _record_usage_rebuild(actor, ip, reason, detail, "failed")
        return result
    finally:
        _rebuilding = False


async def run_timezone_followup(
    actor: str,
    ip: str,
    change_id: str | None,
    *,
    retry: bool = False,
) -> dict:
    """先重载网关并记重载审计，成功且已配置用量库时再重建日汇总并记重建审计。

    返回 {"reload": reload_info, "rebuild": rebuild_info}。重载失败时跳过重建（attempted=False）。
    """
    main = _main()
    reload_info = await main._gateway_reload()
    recorded = (
        reload_info
        if reload_info.get("called")
        else {"ok": False, "detail": "没有调用重载：" + str(reload_info.get("detail"))}
    )
    await main._record_reload(
        ip,
        recorded,
        None if retry else change_id,
        actor=actor,
    )
    reason = _audit_reason(change_id, retry)
    if reload_info.get("ok") is not True:
        raw_detail = reload_info.get("detail")
        try:
            detail_text = main._reload_failure_text(raw_detail)
        except Exception:  # noqa: BLE001
            detail_text = raw_detail
        detail = "网关未重载（重载失败：%s），已跳过重建以免新旧口径混合" % (
            detail_text or "原因未知"
        )
        rebuild = _empty_rebuild(required=True, attempted=False, detail=detail)
        await _record_usage_rebuild(actor, ip, reason, detail, "failed")
        return {"reload": reload_info, "rebuild": rebuild}

    usage_ready = bool(main.USAGE_DB and str(main.USAGE_DB).strip())
    if not usage_ready:
        rebuild = _empty_rebuild(
            required=False,
            attempted=False,
            detail="未配置用量库，跳过自动重建",
        )
        return {"reload": reload_info, "rebuild": rebuild}

    rebuild = await _rebuild_daily(actor, ip, reason)
    return {"reload": reload_info, "rebuild": rebuild}
