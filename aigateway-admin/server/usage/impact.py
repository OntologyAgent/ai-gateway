"""变更影响面估算（M2.8 / M8.2；从 main.py 迁出的只读估算）。

密钥和模型在配置上没有绑定关系：任何密钥都能调任何模型。所以「哪些组织、几把密钥会受影响」
只能从用量里得出——近 N 天实际调过这些模型的组织和密钥。全部只读，筛选条件参数化绑定。
配置与助手（USAGE_DB / KEYS_DB / REGISTRY_DB / IMPACT_WINDOW_DAYS / usage_summary）
每次调用经 server.main 解析，保持测试对 main 属性的 patch 生效。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from server.usage.key_query import (
    attach_key_status,
    status_optional_select,
)



def _main():
    from server import main

    return main



def _affected_models(report: dict) -> tuple[list[str], bool]:
    """这份变更会动到哪些客户端模型（即模型组），以及登记库有没有读成。

    接入点的改动：改模型名时旧组和新组都算。接入方的改动：落在它名下每一个接入点上
    （换凭证、改名、启停都算），所以要去登记库把它名下的模型补全；新接入方名下还没有接入点，不影响任何模型。
    登记库读不了时返回 False——少报模型组就是少报影响面，调用方要按「算不出来」处理，不能放行。
    """
    main = _main()
    models: set[str] = set()
    provider_ids: set[str] = set()
    for change in report.get("changes", []):
        op = change.get("op")
        before, after = change.get("before") or {}, change.get("after") or {}
        if op in ("endpoint.upsert", "endpoint.disable"):
            for row in (before, after):
                if row.get("model_name"):
                    models.add(row["model_name"])
        elif op in ("provider.upsert", "provider.disable") and before.get("id"):
            provider_ids.add(before["id"])
        elif op == "provider.set_secret" and change.get("id"):
            # 换密钥只带 id（差值是掩码/指纹），影响面按这个接入方名下所有模型补全
            provider_ids.add(change["id"])

    registry_ok = True
    if provider_ids:
        if not main.REGISTRY_DB or not Path(main.REGISTRY_DB).exists():
            registry_ok = False
        else:
            try:
                conn = sqlite3.connect(f"file:{main.REGISTRY_DB}?mode=ro", uri=True, timeout=5)
                try:
                    for provider_id in sorted(provider_ids):
                        models.update(
                            row[0]
                            for row in conn.execute(
                                "SELECT DISTINCT model_name FROM endpoints WHERE provider_id = ?",
                                (provider_id,),
                            ).fetchall()
                        )
                finally:
                    conn.close()
            except sqlite3.Error:
                registry_ok = False
    return sorted(models), registry_ok


def _changed_ids(report: dict, prefix: str) -> list[str]:
    """这份变更里 op 以 prefix 开头的操作动到哪些编号：去重、按编号排序。没有就是空列表。"""
    ids: set[str] = set()
    for change in report.get("changes", []):
        if str(change.get("op", "")).startswith(prefix) and change.get("id"):
            ids.add(str(change["id"]))
    return sorted(ids)


def _org_ids(report: dict) -> list[str]:
    """这份变更动到哪些组织。org.member.* 的 id 是 user_id@organization_id，取 @ 后的组织编号。"""
    ids: set[str] = set()
    for change in report.get("changes", []):
        op = str(change.get("op", ""))
        if not op.startswith("org."):
            continue
        if op.startswith("org.member."):
            row = change.get("before") or change.get("after") or {}
            org_id = row.get("organization_id")
            if not org_id:
                raw = str(change.get("id") or "")
                org_id = raw.rsplit("@", 1)[1] if "@" in raw else ""
            if org_id:
                ids.add(str(org_id))
        elif change.get("id"):
            ids.add(str(change["id"]))
    return sorted(ids)


TEAM_MEMBER_OPS = ("team.member.upsert", "team.member.remove")
TEAM_LIFECYCLE_OPS = ("team.upsert", "team.disable", "team.enable", "team.delete")


def _team_orgs_by_ids(team_ids: set[str]) -> list[str]:
    """只读身份库解析团队所属组织；独立团队、身份库没接或读不了返回空列表（失败关闭）。"""
    main = _main()
    if not team_ids or not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        return []
    placeholders = ",".join("?" for _ in team_ids)
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                f"SELECT DISTINCT organization_id FROM teams WHERE id IN ({placeholders})",
                sorted(team_ids),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return sorted({str(row[0]) for row in rows if row and row[0]})


def team_member_affected_orgs(report: dict) -> list[str]:
    """团队成员变更涉及哪些组织：按改前/改后的团队编号只读身份库 teams.organization_id。

    只对 team.member.upsert / team.member.remove 生效；独立团队、身份库没接或读不了返回空列表（失败关闭）。
    """
    team_ids: set[str] = set()
    for change in report.get("changes", []):
        if str(change.get("op", "")) not in TEAM_MEMBER_OPS:
            continue
        row = change.get("before") or change.get("after") or {}
        team_id = row.get("team_id")
        if not team_id:
            raw = str(change.get("id") or "")
            team_id = raw.rsplit("@", 1)[1] if "@" in raw else ""
        if team_id:
            team_ids.add(str(team_id))
    return _team_orgs_by_ids(team_ids)


def team_lifecycle_affected_orgs(report: dict) -> list[str]:
    """团队生命周期变更涉及哪些组织：从报告改前/改后的团队行取 organization_id。

    仅对 team.upsert / team.disable / team.enable / team.delete 生效；迁移取前后两组织并集，
    独立团队或报告未解析到组织的不计。
    """
    ids: set[str] = set()
    for change in report.get("changes", []):
        if str(change.get("op", "")) not in TEAM_LIFECYCLE_OPS:
            continue
        for side in ("before", "after"):
            row = change.get(side)
            if isinstance(row, dict) and row.get("organization_id"):
                ids.add(str(row["organization_id"]))
    return sorted(ids)


def team_preview_affected_orgs(ops: list) -> list[str] | None:
    """预览文档发送前预填的 affected_orgs：仅当 ops 含团队成员写操作或团队生命周期写操作时返回列表，否则 None。

    团队所属组织按 ops 里的团队编号只读身份库解析（新建与迁移的目标组织待预览报告出来后由
    报告改前/改后行补齐）；同批其他组织类操作按既有 org.* 规则并入。
    """
    relevant = [
        op
        for op in ops
        if isinstance(op, dict) and str(op.get("op") or "") in (*TEAM_MEMBER_OPS, *TEAM_LIFECYCLE_OPS)
    ]
    if not relevant:
        return None
    report = {
        "changes": [
            {"op": op.get("op"), "id": op.get("id"), "before": None, "after": op}
            for op in ops
            if isinstance(op, dict)
        ]
    }
    lifecycle_team_ids = {
        str(op.get("id"))
        for op in relevant
        if str(op.get("op") or "") in TEAM_LIFECYCLE_OPS and op.get("id")
    }
    return sorted(
        set(_org_ids(report))
        | set(team_member_affected_orgs(report))
        | set(_team_orgs_by_ids(lifecycle_team_ids))
    )


def _org_recent_calls(org_ids: list[str]) -> int | None:
    """近 N 天这些组织的调用次数（日汇总）。用量库没接或读不了返回 None——只是少一个参考数，不挡确认。"""
    main = _main()
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        return None
    try:
        return main.impact_org_calls_daily(
            main.USAGE_DB,
            org_ids,
            window_days=main.IMPACT_WINDOW_DAYS,
            offset_minutes=main._usage_offset_minutes(),
        )
    except main.UsageSummaryError:
        return None


def _org_impact(org_ids: list[str], impact: dict) -> dict:
    """组织改动的影响面：组织成员数、名下密钥数与近 N 天调用次数。

    启用中密钥数 = 可见密钥中 status == "active" 的行数（#250 统一口径，与目录/详情/对话一致）。
    """
    main = _main()
    impact["organizations"] = [{"org_id": org_id} for org_id in org_ids]
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        impact["reason"] = "keys_store_not_configured"
        return impact

    placeholders = ",".join("?" for _ in org_ids)
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            status_maps = main._load_key_status_maps(conn)
            if status_maps is None:
                impact["reason"] = "keys_store_unreadable"
                return impact
            subjects = conn.execute(
                f"SELECT COUNT(DISTINCT user_id) AS n FROM organization_memberships WHERE organization_id IN ({placeholders})",
                org_ids,
            ).fetchone()["n"]
            optional = status_optional_select(main, conn)
            now_unix = int(datetime.now(timezone.utc).timestamp())
            key_ids: set[str] = set()
            active_ids: set[str] = set()
            for row in conn.execute(
                "SELECT k.id, k.enabled, k.user_id, k.organization_id, k.team_id, k.project_id, k.agent_id, "
                "k.is_service_account, k.tenant_id AS _tenant_id"
                f"{optional} FROM virtual_keys k LEFT JOIN teams t ON t.id = k.team_id "
                "JOIN organizations o ON o.id = COALESCE(k.organization_id, t.organization_id) "
                f"WHERE o.id IN ({placeholders})",
                org_ids,
            ).fetchall():
                key_row = dict(row)
                attach_key_status(main, key_row, status_maps, now_unix)
                key_ids.add(str(key_row["id"]))
                if key_row["status"] == "active":
                    active_ids.add(str(key_row["id"]))
        finally:
            conn.close()
    except sqlite3.Error:
        impact["reason"] = "keys_store_unreadable"
        return impact

    impact.update(
        {
            "available": True,
            "subjects": int(subjects or 0),
            "keys": len(key_ids),
            "enabled_keys": len(active_ids),
            "calls": _org_recent_calls(org_ids),
        }
    )
    return impact


def _key_ids(report: dict) -> list[str]:
    """这份变更动到哪些密钥。没有密钥操作就是空列表。"""
    return _changed_ids(report, "key.")


def _key_recent_calls(key_ids: list[str]) -> int | None:
    """近 N 天这些密钥的调用次数（日汇总）。用量库没接或读不了返回 None——只是少一个参考数，不挡确认。"""
    main = _main()
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        return None
    try:
        return main.impact_key_calls_daily(
            main.USAGE_DB,
            key_ids,
            window_days=main.IMPACT_WINDOW_DAYS,
            offset_minutes=main._usage_offset_minutes(),
        )
    except main.UsageSummaryError:
        return None


def _key_impact(report: dict, impact: dict) -> dict:
    """密钥改动的影响面：动的是哪几把、挂在哪个组织下、近 N 天调了多少次。"""
    main = _main()
    items: list[dict] = []
    key_ids: list[str] = []
    for change in report.get("changes", []):
        op = str(change.get("op", ""))
        if not op.startswith("key.") or not change.get("id"):
            continue
        before = change.get("before") or {}
        row = before or change.get("after") or {}
        key_id = str(change["id"])
        key_ids.append(key_id)
        items.append(
            {
                "op": op,
                "id": key_id,
                "subject_id": row.get("user_id") or row.get("agent_id") or row.get("team_id"),
                "enabled_before": before.get("enabled"),
                "key_prefix": row.get("key_prefix"),
            }
        )
    org_ids: set[str] = set()
    for item in items:
        row = next(
            (change.get("before") or change.get("after") or {} for change in report.get("changes", []) if str(change.get("id")) == item["id"]),
            {},
        )
        if row.get("organization_id"):
            org_ids.add(str(row["organization_id"]))
        if row.get("team_id") and main.KEYS_DB and Path(main.KEYS_DB).exists():
            try:
                conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
                try:
                    found = conn.execute("SELECT organization_id FROM teams WHERE id = ?", (row["team_id"],)).fetchone()
                    if found and found[0]:
                        org_ids.add(str(found[0]))
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
    impact.update(
        {
            "available": True,
            "key_ops": items,
            "keys": len(key_ids),
            "organizations": [{"org_id": org_id} for org_id in sorted(org_ids)],
            "calls": _key_recent_calls(key_ids) if key_ids else 0,
        }
    )
    return impact


def _estimate_impact(report: dict) -> dict:

    """这份变更会影响哪些模型组、哪些组织、几把密钥。

    动的是组织（含组织成员）时走 _org_impact：不涉及模型组，数量从身份库里数。
    动的是用户 / 团队 / 项目 / Agent 时只改身份库，不涉及模型组、组织与密钥，直接可确认。
    其余走模型这条线，三种状态：
    - 用量库没接或读不了：available=False。算不出谁会受影响，按规矩不给确认（M8.2）。
    - 接了但没有匹配：available=True，组织 0、密钥 0，允许确认，界面上写明「近 N 天没有调用记录」。
    - 有匹配：逐个组织列出（含内外、密钥数、调用数），再给密钥总数。
    """
    main = _main()
    offset = main._usage_offset_minutes()
    impact: dict = {
        "model_groups": [],
        "window_days": main.IMPACT_WINDOW_DAYS,
        "available": False,
        "reason": None,
        "organizations": [],
        "keys": 0,
        "calls": 0,
        **main.timezone_fields(offset),
    }
    # 改设置（如统计时区）不针对任何模型、组织或密钥：一律算得出来
    ops = [str(change.get("op") or "") for change in report.get("changes", [])]
    if ops and all(op.startswith(("setting.", "dictionary.", "price.", "price_rule.", "provider_fee.", "credit_pack.", "credit_ledger.", "billing_plan.", "billing_plan_holding.", "subscription_binding.", "subscription_cost.", "quota.", "model_group.", "model_alias.", "endpoint_price_binding.", "user.", "team.", "project.", "agent.")) for op in ops):
        impact["available"] = True
        return impact
    # 动的是密钥（身份库）：要动的是哪一把已经确定，一律算得出来
    if _key_ids(report):
        return _key_impact(report, impact)
    org_ids = _org_ids(report)
    if org_ids:
        return _org_impact(org_ids, impact)

    models, registry_ok = _affected_models(report)
    impact["model_groups"] = models
    if not registry_ok:
        # 接入方的改动要靠登记库补全它名下的模型；读不了就会少报，按「算不出来」处理
        impact["reason"] = "registry_unreadable"
        return impact
    if not main.USAGE_DB or not Path(main.USAGE_DB).exists():
        impact["reason"] = "usage_db_not_configured"
        return impact
    if not models:
        # 没有任何模型受影响，也就谈不上谁在用
        impact["available"] = True
        return impact
    try:
        found = main.impact_models_daily(
            main.USAGE_DB,
            models,
            window_days=main.IMPACT_WINDOW_DAYS,
            offset_minutes=offset,
        )
    except main.UsageSummaryError as exc:
        impact["reason"] = exc.code
        return impact
    impact.update(
        {
            "available": True,
            "organizations": found["organizations"],
            "keys": found["keys"],
            "calls": found["calls"],
        }
    )
    return impact
