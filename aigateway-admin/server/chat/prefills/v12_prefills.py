"""V1.2 配置治理与对话写操作预填：配额、模型组、密钥可用模型。"""

from __future__ import annotations


def prefill_quota_upsert(args: dict) -> tuple[dict, str | None]:
    values = {
        "scope_kind": str(args.get("scope_kind") or "org"),
        "scope_id": str(args.get("scope_id") or ""),
        "period": str(args.get("period") or "month"),
        "max_amount_micros": str(args.get("max_amount_micros") or ""),
        "max_tokens": str(args.get("max_tokens") or ""),
        "max_requests": str(args.get("max_requests") or ""),
        "rpm": str(args.get("rpm") or ""),
        "tpm": str(args.get("tpm") or ""),
        "concurrency": str(args.get("concurrency") or ""),
        "limit_mode": str(args.get("limit_mode") or "soft"),
        "overage_action": str(args.get("overage_action") or "alert"),
        "reason": str(args.get("reason") or ""),
    }
    return values, None


def prefill_quota_remove(args: dict) -> tuple[dict, str | None]:
    values = {
        "scope_kind": str(args.get("scope_kind") or "org"),
        "scope_id": str(args.get("scope_id") or ""),
    }
    return values, None


def prefill_model_group_upsert(args: dict) -> tuple[dict, str | None]:
    values = {
        "id": str(args.get("id") or ""),
        "display_name": str(args.get("display_name") or ""),
        "description": str(args.get("description") or ""),
        "published": "1" if args.get("published", True) not in (False, "0", "false", 0) else "0",
        "sort_strategy": str(args.get("sort_strategy") or "priority"),
        "visibility_mode": str(args.get("visibility_mode") or "all"),
        "visible_orgs": ", ".join(args.get("visible_orgs") or []) if isinstance(args.get("visible_orgs"), (list, tuple)) else str(args.get("visible_orgs") or ""),
    }
    return values, None


def prefill_key_set_allowed_models(args: dict) -> tuple[dict, str | None]:
    raw = args.get("allowed_models")
    if isinstance(raw, (list, tuple)):
        allowed = ", ".join(str(item) for item in raw)
    else:
        allowed = str(raw or "")
    return {"id": str(args.get("id") or ""), "allowed_models": allowed}, None


def _tracking_proposal_row(proposal_id: str) -> tuple[dict | None, str | None]:
    from server.chat.prefills.common import _admin
    from server.tracking import store as tracking_store

    main = _admin()
    try:
        detail = tracking_store.get_proposal(main.ADMIN_DB, proposal_id)
    except tracking_store.TrackingNotReady as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, "跟踪数据读不了（%s）" % type(exc).__name__
    if detail is None:
        return None, "找不到跟踪提案：" + proposal_id
    return detail["proposal"], None


def prefill_tracking_proposal_decision(args: dict) -> tuple[dict | None, str | None]:
    proposal_id = str(args.get("proposal_id") or "").strip()
    values = {
        "proposal_id": proposal_id,
        "title": "",
        "status": "",
        "reason": str(args.get("reason") or "").strip(),
    }
    if not proposal_id:
        return values, None
    row, err = _tracking_proposal_row(proposal_id)
    if err:
        return None, err
    values["title"] = str(row.get("title") or "")
    values["status"] = str(row.get("status") or "")
    if values["status"] != "pending":
        return None, "提案当前状态为 " + values["status"] + "，只有待处理提案可以忽略或驳回。"
    return values, None
