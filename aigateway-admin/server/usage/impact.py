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
    """这份变更动到哪些组织。没有组织操作就是空列表。"""
    return _changed_ids(report, "org.")


def _subject_ids(report: dict) -> list[str]:
    """这份变更动到哪些主体。没有主体操作就是空列表。"""
    return _changed_ids(report, "subject.")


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
    """组织改动的影响面：这些组织名下有多少主体、多少把密钥、近 N 天调了多少次。

    组织和模型不一样：密钥 → 主体 → 组织在身份库里是实打实挂着的，所以数量是数出来的，不是从用量里估的。
    用量库只用来补「近 N 天调了多少次」，没接或读不了就是 None，不影响能不能确认。
    身份库没接或读不了才算不出来（available=False）。调用方保证 org_ids 不为空。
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
            fragment, expiry_args = main._not_expired(conn, "k", datetime.now(timezone.utc))
            not_expired = " AND " + fragment
            counts = conn.execute(
                f"""SELECT COUNT(DISTINCT s.id) AS subjects,
                           COUNT(DISTINCT k.id) AS keys,
                           COUNT(DISTINCT CASE WHEN k.enabled = 1 AND s.enabled = 1{not_expired} THEN k.id END) AS enabled_keys
                    FROM organizations o
                    LEFT JOIN subjects s ON s.org_id = o.id
                    LEFT JOIN virtual_keys k ON k.subject_id = s.id
                    WHERE o.id IN ({placeholders})""",
                [*expiry_args, *org_ids],
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        impact["reason"] = "keys_store_unreadable"
        return impact

    impact.update(
        {
            "available": True,
            "subjects": counts["subjects"] or 0,
            "keys": counts["keys"] or 0,
            "enabled_keys": counts["enabled_keys"] or 0,
            "calls": _org_recent_calls(org_ids),
        }
    )
    return impact


def _subject_impact(subject_ids: list[str], report: dict, impact: dict) -> dict:
    """主体改动的影响面：这些主体名下有多少把密钥、其中多少把启用中。

    和组织一样，密钥 → 主体在身份库里是实打实挂着的，数量是数出来的，不从用量里估。
    这里的「启用中」只看密钥自己，和列表里的口径不同：停用时它就是会失效的把数，
    恢复时就是会回来的把数——恢复前要给人看的正是这个数。
    顺带记下这些主体所在的组织，应用时随文档落进审计的数据范围。
    身份库没接或读不了才算不出来（available=False）。调用方保证 subject_ids 不为空。
    """
    main = _main()
    if not main.KEYS_DB or not Path(main.KEYS_DB).exists():
        impact["reason"] = "keys_store_not_configured"
        return impact

    placeholders = ",".join("?" for _ in subject_ids)
    try:
        conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            stored = {
                row["id"]: row
                for row in conn.execute(
                    f"""SELECT s.id, s.org_id,
                               COUNT(k.id) AS keys,
                               COUNT(CASE WHEN k.enabled = 1 THEN 1 END) AS enabled_keys
                        FROM subjects s
                        LEFT JOIN virtual_keys k ON k.subject_id = s.id
                        WHERE s.id IN ({placeholders})
                        GROUP BY s.id""",
                    subject_ids,
                ).fetchall()
            }
        finally:
            conn.close()
    except sqlite3.Error:
        impact["reason"] = "keys_store_unreadable"
        return impact

    counts = {subject_id: {"keys": 0, "enabled_keys": 0} for subject_id in subject_ids}
    org_ids: set[str] = set()
    for subject_id, row in stored.items():
        counts[subject_id] = {"keys": row["keys"], "enabled_keys": row["enabled_keys"]}
        if row["org_id"]:
            org_ids.add(row["org_id"])
    # 新建的主体库里还没有行，所在的组织只能从报告里拿
    for change in report.get("changes", []):
        if not str(change.get("op", "")).startswith("subject."):
            continue
        row = change.get("after") or change.get("before") or {}
        if row.get("org_id"):
            org_ids.add(str(row["org_id"]))

    impact.update(
        {
            "available": True,
            "subject_keys": [
                {"subject_id": subject_id, "keys": counts[subject_id]["keys"], "enabled_keys": counts[subject_id]["enabled_keys"]}
                for subject_id in subject_ids
            ],
            "organizations": [{"org_id": org_id} for org_id in sorted(org_ids)],
            "keys": sum(item["keys"] for item in counts.values()),
            "enabled_keys": sum(item["enabled_keys"] for item in counts.values()),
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
    """密钥改动的影响面（M4.1 / M4.3）：动的是哪几把、挂在哪个主体和组织下、近 N 天调了多少次。

    要动的是哪一把已经确定，所以一律算得出来（available=True）；用量只是提醒，没接或读不了就是 None，
    确认框写明「算不出来」但仍允许确认。顺带记下这些密钥所在的组织，应用时随文档落进审计的数据范围。
    """
    main = _main()
    items: list[dict] = []
    for change in report.get("changes", []):
        op = str(change.get("op", ""))
        if not op.startswith("key.") or not change.get("id"):
            continue
        before = change.get("before") or {}
        row = before or change.get("after") or {}
        items.append(
            {
                "op": op,
                "id": str(change["id"]),
                "subject_id": row.get("subject_id"),
                "enabled_before": before.get("enabled"),
                "key_prefix": row.get("key_prefix"),
            }
        )
    # 密钥行里没有组织：去身份库看这些主体各挂在哪个组织下
    org_ids: set[str] = set()
    subject_ids = sorted({str(item["subject_id"]) for item in items if item.get("subject_id")})
    if subject_ids and main.KEYS_DB and Path(main.KEYS_DB).exists():
        placeholders = ",".join("?" for _ in subject_ids)
        try:
            conn = sqlite3.connect(f"file:{main.KEYS_DB}?mode=ro", uri=True, timeout=5)
            try:
                org_ids = {
                    row[0]
                    for row in conn.execute(f"SELECT org_id FROM subjects WHERE id IN ({placeholders})", subject_ids).fetchall()
                    if row[0]
                }
            finally:
                conn.close()
        except sqlite3.Error:
            org_ids = set()
    key_ids = [item["id"] for item in items]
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

    """这份变更会影响哪些模型组、哪些组织或主体、几把密钥。

    动的是主体（身份库）时走 _subject_impact，动的是组织（身份库）时走 _org_impact：
    都不涉及模型组，数量从身份库里数。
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
    if ops and all(op.startswith(("setting.", "dictionary.", "price.", "price_rule.", "provider_fee.", "credit_pack.", "credit_ledger.", "billing_plan.", "billing_plan_holding.", "subscription_binding.", "subscription_cost.", "cost_adjustment.", "cost_period.", "quota.", "model_group.")) for op in ops):
        impact["available"] = True
        return impact
    # 动的是密钥（身份库）：要动的是哪一把已经确定，一律算得出来
    if _key_ids(report):
        return _key_impact(report, impact)
    subject_ids = _subject_ids(report)
    if subject_ids:
        return _subject_impact(subject_ids, report, impact)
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
