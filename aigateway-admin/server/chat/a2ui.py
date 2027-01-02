"""A2UI 1.0 的一小份实现：信封、组件目录与校验、工具结果 → 组件。

为什么只做子集：A2UI v1.0 的 agent → renderer 消息有四种（createSurface / updateComponents /
updateDataModel / deleteSurface），另有双向函数调用。管理面这一版只需要「开一块面板、给组件、给数据」，
所以只实现前三种；renderer → agent 只处理 action（按钮与表单提交）。子集范围写在管理面 README 里，
不宣称完整实现。

为什么组件要过白名单：A2UI 的安全模型是「agent 只能请求宿主应用目录里有的组件」。我们把目录硬编码在这里，
模型给什么组件名都只能命中这七个；属性也逐项白名单，越界的一律丢掉并记一条诊断（不抛给用户）。

自检：python -m server.chat.a2ui --selftest（纯函数，不依赖网络与数据库）。
"""

from __future__ import annotations

import sys

from server.usage.key_query import KEY_TYPE_TEXT, key_type_of

A2UI_VERSION = "1.0"
CATALOG_ID = "aigw.chat"

# 目录里的组件。名字大小写按 A2UI 的习惯用大驼峰。
COMPONENTS = ("Column", "Text", "Table", "BarChart", "Form", "TextField", "Button")

# 每个组件允许的属性。不在表里的一律丢弃——包括模型自创的属性。
ALLOWED_PROPS: dict[str, frozenset[str]] = {
    "Column": frozenset({"children"}),
    "Text": frozenset({"text", "tone"}),
    "Table": frozenset({"title", "columns", "rows", "truncated", "empty"}),
    "BarChart": frozenset({"title", "unit", "series", "truncated"}),
    "Form": frozenset({"title", "description", "fields", "submitLabel", "action", "defaults"}),
    "TextField": frozenset({"label", "value", "placeholder", "required"}),
    "Button": frozenset({"label", "action"}),
}

# 表格行数与条形根数的上限：模型与数据都不该把面板撑爆。
MAX_TABLE_ROWS = 50
MAX_SERIES = 12


def create_surface(surface_id: str, components: list[dict], data_model: dict | None = None) -> dict:
    """开一块面板。catalogId 指向我们自己的目录。"""
    message: dict = {
        "surfaceId": surface_id,
        "catalogId": CATALOG_ID,
        "components": sanitize_components(components)[0],
    }
    if data_model is not None:
        message["dataModel"] = data_model
    return {"version": A2UI_VERSION, "createSurface": message}


def update_components(surface_id: str, components: list[dict]) -> dict:
    """给面板补/改组件。"""
    return {
        "version": A2UI_VERSION,
        "updateComponents": {"surfaceId": surface_id, "components": sanitize_components(components)[0]},
    }


def update_data_model(surface_id: str, value: dict, path: str = "/") -> dict:
    """给面板换数据模型。path 缺省是根。"""
    return {
        "version": A2UI_VERSION,
        "updateDataModel": {"surfaceId": surface_id, "path": path, "value": value},
    }


def _bounded_diagnostic(text: object, limit: int = 300) -> str:
    """诊断只保留单行可读文本：去掉控制字符并限长，避免长名或换行撑爆展示与日志。"""
    cleaned = "".join(ch for ch in str(text) if ch >= " " and ch != "\x7f")
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return cleaned


def _label(value: object, limit: int = 40) -> str:
    """诊断里引用的 id、组件类型名与属性名：去控制字符并截短。"""
    return _bounded_diagnostic(value, limit)


def sanitize_components(components: list[dict]) -> tuple[list[dict], list[str]]:
    """按目录与属性白名单清洗组件；返回（留下的, 诊断）。

    未知组件整条丢掉；已知组件里越界的属性逐个丢掉；rows / series 截到上限并标 truncated。
    诊断只带组件 id、类型名、属性名与计数，不回显属性值或单元格内容。
    """
    kept: list[dict] = []
    diagnostics: list[str] = []
    for raw in components:
        if not isinstance(raw, dict):
            diagnostics.append("组件不是对象，已丢弃")
            continue
        name = raw.get("component")
        component_id = str(raw.get("id") or "")
        if name not in COMPONENTS:
            if component_id:
                diagnostics.append(
                    _bounded_diagnostic(
                        "组件 %s 的类型 %s 不在目录里，已丢弃" % (_label(component_id), _label(name))
                    )
                )
            else:
                diagnostics.append(
                    _bounded_diagnostic("组件（缺 id）的类型 %s 不在目录里，已丢弃" % _label(name))
                )
            continue
        type_label = _label(name)
        if not component_id:
            diagnostics.append(_bounded_diagnostic("组件 %s 缺 id，已丢弃" % type_label))
            continue
        id_label = _label(component_id)
        allowed = ALLOWED_PROPS[name]
        clean: dict = {"id": component_id, "component": name}
        truncated = False
        for key, value in raw.items():
            if key in ("id", "component"):
                continue
            if key not in allowed:
                diagnostics.append(
                    _bounded_diagnostic(
                        "组件 %s（%s）的属性 %s 不在目录属性表里，已丢弃" % (id_label, type_label, _label(key))
                    )
                )
                continue
            if key == "rows" and isinstance(value, list) and len(value) > MAX_TABLE_ROWS:
                diagnostics.append(
                    _bounded_diagnostic(
                        "组件 %s（%s）超过 %d 行（共 %d 行），已截断为 %d 行"
                        % (id_label, type_label, MAX_TABLE_ROWS, len(value), MAX_TABLE_ROWS)
                    )
                )
                value = value[:MAX_TABLE_ROWS]
                truncated = True
            if key == "series" and isinstance(value, list) and len(value) > MAX_SERIES:
                diagnostics.append(
                    _bounded_diagnostic(
                        "组件 %s（%s）超过 %d 根（共 %d 根），已截断为 %d 根"
                        % (id_label, type_label, MAX_SERIES, len(value), MAX_SERIES)
                    )
                )
                value = value[:MAX_SERIES]
                truncated = True
            clean[key] = value
        if truncated:
            clean["truncated"] = True
        if name == "Table" and "rows" in clean and not clean["rows"]:
            clean["empty"] = True
        kept.append(clean)
    return kept, diagnostics


def validate_action_name(name: str) -> bool:
    """renderer → agent 的 action 只认「出变更计划」这一类：plan_<写操作>。写操作本身不在这里。"""
    from server.chat import write as chat_write

    allowed = {"plan_" + kind for kind in chat_write.WRITE_KINDS} | {"plan_endpoint_upsert", "plan_key_create"}
    return name in allowed


# ─── 工具结果 → 组件 ────────────────────────────────────────────────────────


def table_block(component_id: str, title: str, columns: list[str], rows: list[list[str]]) -> dict:
    return {"id": component_id, "component": "Table", "title": title, "columns": columns, "rows": rows}


def _money_text(value, currency: str = "USD") -> str:
    if value is None:
        return "—"
    symbol = "¥" if currency == "CNY" else "$"
    try:
        return symbol + ("%.6f" % (float(value) / 1_000_000)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "—"


def bar_block(component_id: str, title: str, series: list[dict], unit: str = "") -> dict:
    return {"id": component_id, "component": "BarChart", "title": title, "unit": unit, "series": series}


def text_block(component_id: str, text: str, tone: str = "normal") -> dict:
    return {"id": component_id, "component": "Text", "text": text, "tone": tone}


def _balance_text(items) -> str:
    parts = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        currency = str(item.get("currency") or "")
        if item.get("unlimited"):
            parts.append("不限 " + currency)
            continue
        remaining = item.get("remaining")
        total = item.get("total")
        if remaining is None and total is None:
            continue
        if total is None:
            parts.append(str(remaining) + " " + currency)
        else:
            parts.append(str(remaining if remaining is not None else "—") + "/" + str(total) + " " + currency)
    return "；".join(parts) or "—"


def _quota_window_line(window: dict) -> str:
    from server.system import provider_balance

    label = window.get("window_label")
    if not isinstance(label, str) or not label:
        label = provider_balance.pool_window_label(window.get("window"))
    return "%s 已用 %s 剩余 %s %s %s" % (
        label,
        provider_balance.format_percent(window.get("used_percent")),
        provider_balance.format_percent(window.get("remaining_percent")),
        window.get("reset_text") or "重置时间未知",
        window.get("state_text") or "未知",
    )


def _key_type_of(item: dict) -> str:
    """优先用工具结果里的 key_type，旧结果没带时按归属字段兜底分类。"""
    key_type = str(item.get("key_type") or "")
    return key_type or key_type_of(item)


def _key_owner_cell(item: dict) -> str:
    """归属类型与归属对象：服务账号标「服务账号（无持有人）」，其余带出用户/团队/项目/Agent/组织。"""
    key_type = _key_type_of(item)
    if key_type == "service_account":
        parts = ["服务账号（无持有人）"]
    else:
        parts = [KEY_TYPE_TEXT.get(key_type, "其它")]
    if item.get("user_id"):
        parts.append("用户 " + str(item["user_id"]))
    if item.get("team_id"):
        parts.append("团队 " + str(item["team_id"]))
    if item.get("project_id"):
        parts.append("项目 " + str(item["project_id"]))
    if item.get("agent_id"):
        parts.append("Agent " + str(item["agent_id"]))
    org = item.get("organization_id") or item.get("org_id")
    if org:
        parts.append("组织 " + str(org))
    return " · ".join(parts)


def _key_recent_cell(item: dict, usage_available: bool) -> str:
    """近况：算不出来写「算不出来」，有本月用量或最近调用时给摘要。"""
    if not usage_available:
        return "算不出来"
    calls = item.get("month_calls")
    if calls is None:
        if item.get("last_used_at"):
            return "最近 " + str(item["last_used_at"])
        return "算不出来"
    tokens = int(item.get("month_tokens_in") or 0) + int(item.get("month_tokens_out") or 0)
    last = str(item.get("last_used_at")) if item.get("last_used_at") else ""
    if calls or tokens or last:
        text = "本月 %d 次 · %d 令牌" % (int(calls), tokens)
        return text + (" · 最近 " + last if last else "")
    return "本月无调用"


def _org_limit_value_text(value) -> str:
    if value is None:
        return "未设上限"
    if value == -1:
        return "不限"
    if value == 0:
        return "禁止"
    return str(value)


def _org_quota_remaining_text(quota) -> str:
    """组织目录/详情的配额余量文本：与页面同口径，未配置与暂时无法计算分开。"""
    quota = quota if isinstance(quota, dict) else {}
    status = str(quota.get("status") or "")
    if status == "not_configured":
        return "未配置预算"
    policy = quota.get("policy") if isinstance(quota.get("policy"), dict) else None
    if status != "ok" or policy is None:
        return "暂时无法计算：" + str(quota.get("reason_text") or "原因未知")
    remaining = policy.get("remaining") if isinstance(policy.get("remaining"), dict) else {}
    parts: list[str] = []
    positive: list[str] = []
    for limit_key, rem_key, label in (
        ("max_requests", "requests", "请求"),
        ("max_tokens", "tokens", "令牌"),
        ("max_amount_micros", "spent_micros", "金额"),
    ):
        limit = policy.get(limit_key)
        if isinstance(limit, int) and limit > 0:
            positive.append(limit_key)
            value = remaining.get(rem_key)
            if limit_key == "max_amount_micros":
                parts.append(label + "剩 " + _money_text(value, "USD"))
            else:
                parts.append(label + "剩 " + str(value if value is not None else "—"))
    if parts:
        if positive == ["max_amount_micros"] and policy.get("used_percent") is not None:
            parts.append("已用 %s%%" % policy.get("used_percent"))
        return " · ".join(parts)
    return " · ".join(
        label + " " + _org_limit_value_text(policy.get(limit_key))
        for limit_key, label in (
            ("max_requests", "请求"),
            ("max_tokens", "令牌"),
            ("max_amount_micros", "金额"),
        )
    )


def _org_usage_calls_text(usage) -> str:
    usage = usage if isinstance(usage, dict) else {}
    if usage.get("status") == "ok":
        calls = usage.get("calls_30d")
        return "—" if calls is None else str(calls)
    return "暂时无法计算：" + str(usage.get("reason_text") or "原因未知")


def blocks_for_tool(name: str, result: dict, prefix: str) -> tuple[list[dict], list[str]]:
    """把一个只读工具的结果整理成组件。列与数值都在这里定，不交给模型拼 JSON。"""
    if not result.get("ok"):
        return [text_block(prefix + "-err", "这项查不到：" + str(result.get("error") or "原因未知"), "warn")], []
    if name == "list_keys":
        def default_attribution_text(item: dict) -> str:
            pairs = (
                ("项目", item.get("default_project_id")),
                ("应用", item.get("default_application_id")),
                ("工具", item.get("default_tool_id")),
            )
            if not any(value for _, value in pairs):
                return "—"
            return " · ".join("%s %s" % (label, value or "—") for label, value in pairs)

        def key_cell(item: dict) -> str:
            """密钥列（#247）：前缀…（别名）/ 无别名 前缀… / 无前缀回退 id。"""
            prefix = item.get("key_prefix")
            if not prefix:
                return str(item.get("id") or "—")
            alias = item.get("key_alias")
            return "%s…（%s）" % (prefix, alias) if alias else "%s…" % prefix

        usage_available = bool((result.get("usage") or {}).get("available"))
        rows = [
            [
                key_cell(item),
                _key_owner_cell(item),
                item.get("status_text") or "—",
                _key_recent_cell(item, usage_available),
                "库缺创建时间列" if "created_at" not in item else item.get("created_at") or "—",
                "库缺到期列" if "expires_at" not in item else item.get("expires_at") or "永不过期",
                default_attribution_text(item),
                item.get("note") or "—",
            ]
            for item in result.get("keys", [])
        ]
        return [
            table_block(
                prefix + "-keys",
                "虚拟密钥",
                ["密钥", "归属类型与对象", "状态", "近况", "创建时间", "到期", "默认归属", "备注"],
                rows,
            ),
            text_block(
                prefix + "-keys-hint",
                "最多返回 50 条，结果可能不完整，请回虚拟密钥页面核对完整列表。",
                "warn",
            ),
        ], []
    if name == "usage_summary":
        buckets = result.get("buckets", [])
        series = [{"label": str(item.get("label") or ""), "value": int(item.get("calls") or 0)} for item in buckets]
        rows = [
            [
                str(item.get("label") or ""),
                str(item.get("calls") or 0),
                str(int(item.get("tokens_in") or 0) + int(item.get("tokens_out") or 0)),
            ]
            for item in buckets
        ]
        days = result.get("window_days")
        tz_label = result.get("timezone_label") or "UTC"
        if days == 1:
            title = "今日（%s）调用" % (tz_label,)
        elif days:
            title = "近 %s 天（%s）调用" % (days, tz_label)
        else:
            title = "近 %s 小时调用" % (result.get("window_hours", 24),)
        return [
            bar_block(prefix + "-chart", title, series, "次"),
            table_block(prefix + "-table", title + "明细", ["分组", "调用数", "令牌"], rows),
            text_block(prefix + "-usage-local-note", "以上为网关本地用量与估算花费，不是上游接入方账户余额或套餐额度。"),
        ], []
    if name == "usage_events":
        events = [item for item in result.get("events", []) if isinstance(item, dict)]
        source_labels = {"key": "密钥", "request": "请求"}

        def subject_text(item: dict) -> str:
            key_type = item.get("key_type")
            if key_type and key_type in KEY_TYPE_TEXT:
                return KEY_TYPE_TEXT[key_type]
            kind = item.get("subject_kind")
            subject_id = item.get("subject_id")
            if kind or subject_id:
                return " · ".join(str(part) for part in (kind, subject_id) if part)
            return ""

        def org_text(item: dict) -> str:
            org = str(item.get("org_id") or "—")
            subject = subject_text(item)
            return "%s · %s" % (org, subject) if subject else org

        def attribution_text(item: dict) -> str:
            parts = []
            for label, value_key, source_key in (
                ("项目", "project_id", "project_source"),
                ("应用", "application_id", "application_source"),
                ("工具", "tool_id", "tool_source"),
            ):
                text = "%s %s" % (label, item.get(value_key) or "—")
                source = source_labels.get(item.get(source_key))
                if source:
                    text += "（%s）" % source
                parts.append(text)
            key_project = item.get("key_project_id")
            if key_project and key_project != item.get("project_id"):
                parts[0] += " · 密钥项目 %s" % key_project
            return " · ".join(parts)

        rows = [
            [
                str(item.get("ts") or "—"),
                str(item.get("request_id") or "—"),
                org_text(item),
                attribution_text(item),
                str(item.get("model") or "—"),
                "—" if item.get("status_code") is None else str(item.get("status_code")),
                "%s → %s" % (
                    "—" if item.get("tokens_in") is None else item.get("tokens_in"),
                    "—" if item.get("tokens_out") is None else item.get("tokens_out"),
                ),
                "—" if item.get("latency_ms") is None else str(item.get("latency_ms")) + " ms",
                str(item.get("usage_state") or "—"),
            ]
            for item in events[:MAX_TABLE_ROWS]
        ]
        total = int(result.get("total") or 0)
        offset = int(result.get("offset") or 0)
        limit = int(result.get("limit") or MAX_TABLE_ROWS)
        returned = int(result.get("returned") if result.get("returned") is not None else len(rows))
        page_text = (
            "当前没有匹配记录。"
            if total == 0
            else "当前显示第 %d–%d 条，每页 %d 条。" % (
                offset + 1 if returned else 0,
                offset + returned,
                limit,
            )
        )
        summary = "共 %d 条（5xx %s、4xx %s），输入 %s / 输出 %s 令牌；%s" % (
            total,
            result.get("failed", 0),
            result.get("rejected", 0),
            result.get("tokens_in", 0),
            result.get("tokens_out", 0),
            page_text,
        )
        table = table_block(
            prefix + "-usage-events",
            "用量事件",
            ["时间", "请求编号", "组织", "归属（来源）", "模型", "状态码", "令牌 入 → 出", "耗时", "用量状态"],
            rows,
        )
        if len(events) > MAX_TABLE_ROWS:
            table["truncated"] = True
        return [text_block(prefix + "-usage-events-summary", summary, "normal"), table], []
    if name == "usage_unpriced":
        reason_labels = {"missing_price": "缺价格", "missing_tokens": "缺令牌数", "missing_endpoint": "无接入点"}

        def ratio_text(value) -> str:
            if value is None:
                return "—"
            try:
                return ("%.1f" % (float(value) * 100)).rstrip("0").rstrip(".") + "%"
            except (TypeError, ValueError):
                return "—"

        totals = result.get("totals") or {}
        by_reason = totals.get("by_reason") or {}
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("calls") or 0),
                str(item.get("tokens") or 0),
                str(item.get("unpriced_calls") or 0),
                str(item.get("unpriced_tokens") or 0),
                ratio_text(item.get("unpriced_ratio")),
                "、".join(reason_labels.get(str(name), str(name)) for name in item.get("reasons") or []) or "—",
            ]
            for item in result.get("rows", [])
            if isinstance(item, dict)
        ]
        summary = "未计价令牌占比 %s（未计价令牌 %s / 令牌 %s），未计价调用 %s；缺价格 %s 次、缺令牌数 %s 条、无接入点 %s 次" % (
            ratio_text(totals.get("unpriced_ratio")),
            totals.get("unpriced_tokens") or 0,
            totals.get("tokens") or 0,
            totals.get("unpriced_calls") or 0,
            by_reason.get("missing_price") or 0,
            by_reason.get("missing_tokens") or 0,
            by_reason.get("missing_endpoint") or 0,
        )
        return [
            text_block(prefix + "-unpriced-summary", summary, "normal"),
            table_block(
                prefix + "-unpriced",
                "未计价跟踪（按%s）" % (result.get("group_by") or "model"),
                ["对象", "调用", "令牌", "未计价调用", "未计价令牌", "未计价占比", "原因"],
                rows,
            ),
        ], []
    if name == "provider_model_diff":
        remote_count = int(result.get("remote_count") or 0)
        existing_count = int(result.get("existing_count") or 0)
        new_count = int(result.get("new_count") or 0)
        local_only_count = int(result.get("local_only_count") or 0)
        summary = "上游返回 %d 个模型：已登记 %d 个，可新增 %d 个，仅本地有 %d 个。" % (
            remote_count, existing_count, new_count, local_only_count
        )
        if local_only_count:
            summary += "仅本地有的模型不会自动停用或删除。"
        new_rows = []
        for item in result.get("new_models") or []:
            if not isinstance(item, dict):
                continue
            lines = [line for line in (item.get("lines") or []) if isinstance(line, dict)]
            protocols = "、".join(str(line.get("native_format") or "—") for line in lines) or "—"
            if item.get("selectable"):
                status_text = "可新增 %d 条线路" % len(lines)
            else:
                status_text = "有冲突，不能直接新增"
            new_rows.append(
                [
                    str(item.get("id") or "—"),
                    str(item.get("client") or "—") + " / " + str(item.get("upstream") or "—"),
                    protocols,
                    status_text,
                ]
            )
        blocks = [
            text_block(prefix + "-model-sync-summary", summary),
            table_block(prefix + "-model-sync-new", "上游有、本地未登记的模型", ["上游模型", "客户端 / 上游", "协议", "状态"], new_rows),
        ]
        local_rows = [
            [
                str(item.get("model_name") or "—"),
                str(item.get("upstream_model") or "—"),
                "、".join(str(value) for value in (item.get("endpoint_ids") or [])),
            ]
            for item in result.get("local_only_models") or []
            if isinstance(item, dict)
        ]
        if local_rows:
            blocks.append(table_block(prefix + "-model-sync-local", "仅本地有（不自动处理）", ["客户端模型", "上游模型", "线路"], local_rows))
        return blocks, []
    if name == "routes_for_model":
        # 工具按模型组返回（groups），一个组一张表；一个组都没有也给一张空表，让「没有路线」看得见。
        columns = ["顺序", "接入点", "优先级", "协议"]
        blocks: list[dict] = []
        for group in result.get("groups") or []:
            if not isinstance(group, dict):
                continue
            rows = [
                [str(index + 1), item.get("id") or "—", str(item.get("priority") or 0), item.get("native_format") or "—"]
                for index, item in enumerate(group.get("endpoints") or [])
                if isinstance(item, dict)
            ]
            blocks.append(
                table_block("%s-routes-%d" % (prefix, len(blocks)), "%s 的尝试顺序" % (group.get("model") or "模型",), columns, rows)
            )
        if not blocks:
            blocks.append(table_block(prefix + "-routes", "网关已加载的选路表", columns, []))
        return blocks, []
    if name == "preview_route":
        candidates = [item for item in result.get("candidates") or [] if isinstance(item, dict)]
        selected_id = result.get("selected_endpoint_id")
        reason_text = result.get("reason_text") or result.get("reason") or "—"
        summary = "命中接入点：%s（原因：%s）" % (selected_id or "无", reason_text)
        snapshot = result.get("snapshot")
        if isinstance(snapshot, dict) and snapshot.get("needs_reload"):
            summary += "\n以网关当前已加载快照为准，数据库有改动待重载"
        rows = []
        for item in candidates[:MAX_TABLE_ROWS]:
            hit = bool(item.get("selected")) and bool(selected_id) and item.get("endpoint_id") == selected_id
            if hit:
                status_text = "会命中"
            else:
                status_text = item.get("blocked_reason_text") or "备选"
            rows.append(
                [
                    str(item.get("endpoint_id") or "—"),
                    str(item.get("provider") or "—"),
                    str(item.get("native_format") or "—"),
                    str(item.get("priority") if item.get("priority") is not None else "—"),
                    str(item.get("circuit_state") or "—"),
                    str(status_text),
                ]
            )
        table = table_block(
            prefix + "-preview",
            "选路预演候选",
            ["接入点", "服务商", "协议", "优先级", "熔断", "结果/排除原因"],
            rows,
        )
        if len(candidates) > MAX_TABLE_ROWS:
            table["truncated"] = True
        return [text_block(prefix + "-preview-summary", summary), table], []
    if name == "list_circuits":
        state_labels = {"closed": "正常", "open": "熔断", "half_open": "半开"}
        rows = [
            [
                str(item.get("key") or "—"),
                state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                str(item.get("consecutive_failures") or 0),
                str(item.get("cooldown_remaining_ms") or 0),
                str(item.get("last_failure_at") or "—"),
                "是" if item.get("loaded") else "否",
            ]
            for item in result.get("circuits", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-circuits", "熔断器快照", ["线路", "状态", "连续失败", "剩余冷却(ms)", "最近失败", "已加载"], rows)], []
    if name == "list_backups":
        rows = [
            [
                str(item.get("name") or "—"),
                str(item.get("created_at") or "—"),
                str(item.get("total_bytes") or 0),
                "通过" if item.get("valid") else (str(item.get("error") or "不通过")),
                str(item.get("locations") or 0),
            ]
            for item in result.get("bundles", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-backups", "最近备份", ["备份", "时间", "总字节", "校验", "位置数"], rows)], []
    if name == "usage_timezone_status":
        rows = [
            [
                str(result.get("value") or "UTC"),
                str(result.get("label") or "UTC"),
                str(result.get("stored_label") or "UTC"),
                "是" if result.get("rebuild_required") else "否",
                "是" if result.get("rebuilding") else "否",
            ]
        ]
        blocks = [
            table_block(
                prefix + "-tz",
                "统计时区",
                ["当前偏移", "标签", "已生成偏移", "待重算", "正在重建"],
                rows,
            )
        ]
        note = str(result.get("note") or "")
        if note:
            blocks.append(text_block(prefix + "-tz-note", note))
        return blocks, []
    if name == "usage_health":
        gateway = result.get("gateway") if isinstance(result.get("gateway"), dict) else {}
        queue = gateway.get("queue") if isinstance(gateway.get("queue"), dict) else {}
        write = gateway.get("write") if isinstance(gateway.get("write"), dict) else None
        usage_db = result.get("usage_db") if isinstance(result.get("usage_db"), dict) else {}
        if gateway.get("ok"):
            sink = str(gateway.get("sink") or "—")
            queue_row = [
                "事件队列",
                "容量 %s · 排队 %s" % (queue.get("capacity", 0), queue.get("queued", 0)),
                "写入端：%s" % sink,
            ]
            drop_row = [
                "丢弃 / 缺失",
                "丢弃 %s · 关闭丢弃 %s" % (queue.get("dropped", 0), queue.get("dropped_closed", 0)),
                "缺失模型 %s · 归属丢弃 %s" % (queue.get("missing_model", 0), queue.get("attribution_discards", 0)),
            ]
            if write is not None:
                write_row = [
                    "写库",
                    "%s 次 · 失败 %s" % (write.get("count", 0), write.get("failed", 0)),
                    "最近 %s ms · 最大 %s ms" % (write.get("last_ms", 0), write.get("max_ms", 0)),
                ]
            else:
                write_row = ["写库", "日志模式（不写库）", "—"]
        else:
            detail = str(gateway.get("detail") or "网关不可达")
            queue_row = ["事件队列", "不可用", detail]
            drop_row = ["丢弃 / 缺失", "不可用", detail]
            write_row = ["写库", "不可用", detail]
        size = usage_db.get("size_bytes")
        size_text = "%s 字节" % size if isinstance(size, int) else "—"
        rebuilt = str(usage_db.get("last_rebuilt_at") or "—")
        offset_label = str(usage_db.get("stored_label") or "UTC")
        rows = [
            queue_row,
            drop_row,
            write_row,
            ["用量库", size_text, "最近重建 %s · 统计时区 %s" % (rebuilt, offset_label)],
        ]
        return [table_block(prefix + "-usage-health", "用量通道健康与容量", ["指标", "当前值", "说明"], rows)], []
    if name == "list_accounts":
        from server.auth.permissions import ROLES_ZH

        kind_labels = {"internal": "内部", "external": "外部"}
        status_labels = {"active": "启用中", "invited": "待激活", "disabled": "已停用"}
        rows = [
            [
                str(item.get("login_name") or "—"),
                str(item.get("display_name") or "—"),
                kind_labels.get(str(item.get("kind") or ""), str(item.get("kind") or "—")),
                ROLES_ZH.get(str(item.get("role") or ""), str(item.get("role") or "—")),
                status_labels.get(str(item.get("status") or ""), str(item.get("status") or "—")),
                str(item.get("last_login_at") or "—"),
            ]
            for item in result.get("accounts", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-accounts", "账号清单", ["登录名", "展示名", "类型", "角色", "状态", "最近登录"], rows)], []
    if name == "list_permission_matrix":
        roles = ["platform_admin", "ops", "cost_admin", "internal_readonly"]
        shown = [label for rid, label in (("platform_admin", "平台超管"), ("ops", "运维"), ("cost_admin", "成本管理员"), ("internal_readonly", "内部只读"))]
        rows = []
        for action in result.get("actions", []):
            if not isinstance(action, dict):
                continue
            rules = action.get("rules") if isinstance(action.get("rules"), dict) else {}
            rows.append(
                [str(action.get("label") or action.get("id") or "—"), str(action.get("category") or "")]
                + [str(rules.get(role) or "—") for role in roles]
            )
        return [
            table_block(prefix + "-matrix", "权限矩阵（V1.0 可分配角色）", ["动作", "类别"] + shown, rows),
            text_block(prefix + "-matrix-note", "其余角色（组织管理员 / 组织成员 / 机器账号）规则见权限对照页；完整矩阵以工具返回的 rules 为准。", "normal"),
        ], []
    if name == "list_auth_events":
        event_labels = {
            "login_success": "登录成功",
            "login_failed": "登录失败",
            "logout": "退出登录",
            "password_changed": "修改密码",
            "password_reset": "重置密码",
            "account_created": "创建账号",
            "account_enabled": "启用账号",
            "account_disabled": "停用账号",
            "account_status": "账号状态",
            "role_changed": "改角色",
            "reauth_success": "二次验证成功",
            "reauth_failed": "二次验证失败",
            "invite_issued": "发出邀请",
            "invite_accepted": "接受邀请",
            "session_revoked": "撤销会话",
        }
        rows = [
            [
                str(item.get("ts") or "—"),
                event_labels.get(str(item.get("event") or ""), str(item.get("event") or "—")),
                str(item.get("login_name") or item.get("actor_id") or "—"),
                str(item.get("source_ip") or "—"),
                str(item.get("result") or "—"),
            ]
            for item in result.get("events", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-events", "账号与认证审计", ["时间", "事件", "账号", "来源", "结果"], rows)], []
    if name == "list_prices":
        state_labels = {"active": "生效中", "scheduled": "待生效", "expired": "已过期"}
        format_labels = {
            "": "不限",
            "anthropic_messages": "Anthropic Messages",
            "openai_chat": "OpenAI Chat",
            "openai_responses": "OpenAI Responses",
        }

        def money(value, currency):
            if value is None:
                return "—"
            symbol = "¥" if currency == "CNY" else "$"
            return symbol + ("%.6f" % (float(value) / 1_000_000)).rstrip("0").rstrip(".")

        rows = []
        for item in result.get("prices", []):
            if not isinstance(item, dict):
                continue
            currency = str(item.get("currency") or "USD")
            provider = (item.get("provider_name") or item.get("provider_id") or "通用")
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            rows.append(
                [
                    str(item.get("id") or "—"),
                    "v" + str(item.get("version") or "—"),
                    str(item.get("model") or "—"),
                    str(provider),
                    format_labels.get(str(item.get("native_format") or ""), str(item.get("native_format") or "不限")),
                    currency,
                    money(item.get("input_price_micros"), currency),
                    money(item.get("output_price_micros"), currency),
                    money(item.get("cache_read_price_micros"), currency),
                    money(item.get("cache_write_price_micros"), currency),
                    period,
                    state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                ]
            )
        return [
            table_block(
                prefix + "-prices",
                "价格表（原币 / 百万 token）",
                ["编号", "版本", "模型", "服务商", "协议面", "币种", "输入", "输出", "缓存读", "缓存写", "生效期", "状态"],
                rows,
            )
        ], []
    if name == "list_model_aliases":
        rows = []
        for item in result.get("aliases", []):
            if not isinstance(item, dict):
                continue
            enabled = bool(item.get("enabled"))
            rows.append([
                str(item.get("alias") or "—"),
                str(item.get("actual_model") or "—"),
                str(item.get("price_model") or "同实际模型"),
                "启用" if enabled else "停用",
                str(item.get("note") or "—"),
                str(item.get("updated_at") or "—"),
            ])
        return [
            table_block(
                prefix + "-model-aliases",
                "模型别名（请求名 → 实际模型 → 计价模型）",
                ["别名", "实际模型", "计价模型", "状态", "备注", "更新时间"],
                rows,
            )
        ], []
    if name == "list_endpoint_price_bindings":
        format_labels = {
            "": "不限",
            "anthropic_messages": "Anthropic Messages",
            "openai_chat": "OpenAI Chat",
            "openai_responses": "OpenAI Responses",
        }
        rows = []
        for item in result.get("bindings", []):
            if not isinstance(item, dict):
                continue
            endpoint = item.get("endpoint") if isinstance(item.get("endpoint"), dict) else {}
            price = item.get("price") if isinstance(item.get("price"), dict) else {}
            endpoint_text = str(endpoint.get("id") or item.get("endpoint_id") or "—")
            if item.get("stale"):
                endpoint_text += "（接入点已不存在）"
            elif not endpoint:
                endpoint_text += "（登记库未补全）"
            rows.append([
                endpoint_text,
                str(endpoint.get("provider_name") or endpoint.get("provider_id") or "—"),
                str(endpoint.get("model_name") or "—"),
                format_labels.get(str(endpoint.get("native_format") or ""), str(endpoint.get("native_format") or "不限")),
                str(item.get("price_id") or "—"),
                str(price.get("model") or "—"),
                str(price.get("currency") or "—"),
                "v" + str(price.get("latest_version")) if price.get("latest_version") else "—",
                str(item.get("note") or "—"),
            ])
        return [
            table_block(
                prefix + "-endpoint-bindings",
                "接入点价格绑定",
                ["接入点", "服务商", "模型", "协议面", "价格条目", "价格模型", "币种", "最新版本", "备注"],
                rows,
            )
        ], []
    if name == "list_price_rules":
        state_labels = {"active": "生效中", "scheduled": "待生效", "expired": "已过期"}
        format_labels = {
            "": "不限",
            "anthropic_messages": "Anthropic Messages",
            "openai_chat": "OpenAI Chat",
            "openai_responses": "OpenAI Responses",
        }
        type_labels = {"rule_set": "组合规则集"}
        rows = []
        for item in result.get("rules", []):
            if not isinstance(item, dict):
                continue
            provider = item.get("provider_name") or item.get("provider_id") or "通用"
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            rows.append(
                [
                    str(item.get("id") or "—"),
                    "v" + str(item.get("version") or "—"),
                    str(item.get("model") or "—"),
                    str(provider),
                    format_labels.get(str(item.get("native_format") or ""), str(item.get("native_format") or "不限")),
                    str(item.get("currency") or "—"),
                    type_labels.get(str(item.get("pricing_model_type") or ""), str(item.get("pricing_model_type") or "—")),
                    str(item.get("base_price_id") or "—"),
                    period,
                    state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                ]
            )
        return [
            table_block(
                prefix + "-price-rules",
                "计价规则集",
                ["编号", "版本", "模型", "服务商", "协议面", "币种", "规则类型", "基础价", "生效期", "状态"],
                rows,
            )
        ], []
    if name == "list_change_proposals":
        status_labels = {
            "pending": "待处理", "applying": "确认中", "applied": "已生效",
            "rejected": "已驳回", "ignored": "已忽略", "stale": "已过期",
        }
        type_labels = {
            "price": "价格", "rule": "规则", "billing_plan": "订阅套餐",
            "credit_pack": "积分包", "provider_fee": "平台费", "model": "模型", "other": "其它",
        }
        rows = []
        for item in result.get("proposals", []):
            if not isinstance(item, dict):
                continue
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            urls = item.get("evidence_urls") if isinstance(item.get("evidence_urls"), list) else []
            rows.append(
                [
                    str(item.get("id") or "—"),
                    str(item.get("provider_id") or "—"),
                    type_labels.get(str(item.get("change_type") or ""), str(item.get("change_type") or "—")),
                    str(item.get("title") or "—"),
                    status_labels.get(str(item.get("status") or ""), str(item.get("status") or "—")),
                    str(item.get("target_op") or "仅提醒"),
                    period,
                    str(item.get("merge_count") or 1),
                    " ".join(str(url) for url in urls[:3]) or "—",
                    str(item.get("summary") or "—"),
                ]
            )
        return [
            table_block(
                prefix + "-tracking-proposals",
                "上游跟踪提案",
                ["编号", "接入方", "类型", "标题", "状态", "目标操作", "生效期", "合并次数", "证据链接", "摘要"],
                rows,
            )
        ], []
    if name == "tracking_status":
        type_labels = {
            "price": "价格", "rule": "规则", "billing_plan": "订阅套餐",
            "credit_pack": "积分包", "provider_fee": "平台费", "model": "模型", "other": "其它",
        }
        run_status_labels = {"completed": "已完成", "failed": "失败", "running": "运行中"}
        pending = result.get("pending") if isinstance(result.get("pending"), dict) else {}
        last_run = result.get("last_run") if isinstance(result.get("last_run"), dict) else None
        summary = "待处理提案 %s 条" % pending.get("total", 0)
        if last_run:
            summary += "；最近一次运行 %s（%s），变化 %s、失败 %s" % (
                run_status_labels.get(str(last_run.get("status") or ""), str(last_run.get("status") or "—")),
                last_run.get("run_id") or "—",
                last_run.get("changed_count") or 0,
                last_run.get("failed_count") or 0,
            )
        else:
            summary += "；还没有运行记录"
        proposal_rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("provider_id") or "—"),
                type_labels.get(str(item.get("change_type") or ""), str(item.get("change_type") or "—")),
                str(item.get("title") or "—"),
                str(item.get("effective_from") or "未设定"),
                str(item.get("source_url") or item.get("source_id") or "—"),
            ]
            for item in result.get("latest_proposals", [])
            if isinstance(item, dict)
        ]
        blocks = [
            text_block(prefix + "-tracking-summary", summary, "normal"),
            table_block(
                prefix + "-tracking-proposals",
                "待处理跟踪提案",
                ["编号", "接入方", "类型", "标题", "生效期", "来源"],
                proposal_rows,
            ),
        ]
        failed_rows = [
            [
                str(item.get("provider_id") or "—"),
                str(item.get("source_id") or "—"),
                str(item.get("last_error") or item.get("error") or "—"),
                str(item.get("last_checked_at") or item.get("started_at") or "—"),
            ]
            for item in result.get("failed_sources", [])
            if isinstance(item, dict)
        ]
        if not failed_rows:
            failed_rows = [
                [
                    str(item.get("provider_id") or "—"),
                    str(item.get("source_id") or "—"),
                    str(item.get("error") or "—"),
                    str(item.get("started_at") or "—"),
                ]
                for item in result.get("recent_failures", [])
                if isinstance(item, dict)
            ]
        if failed_rows:
            blocks.append(
                table_block(
                    prefix + "-tracking-failures",
                    "最近失败来源",
                    ["接入方", "数据源", "错误", "时间"],
                    failed_rows,
                )
            )
        return blocks, []
    if name == "list_billing_plans":
        state_labels = {"active": "生效中", "scheduled": "待生效", "expired": "已过期"}
        holding_state_labels = {"active": "生效中", "scheduled": "未开始", "expired": "已过期", "cancelled": "已取消", "invalid": "已失效"}
        cycle_labels = {"month": "月", "quarter": "季", "year": "年", "one_time": "一次性"}
        window_labels = {"5h": "5 小时", "week": "周", "month": "月", "billing_cycle": "购买周期"}
        charge_labels = {"api_price": "按接口价", "per_call": "按次", "coefficient": "系数"}
        overage_labels = {"wait": "等待刷新", "api_pricing": "按量计费", "credit_pack": "积分包", "exempt": "豁免"}

        def money(value, currency):
            if value is None:
                return "—"
            symbol = "¥" if currency == "CNY" else "$"
            return symbol + ("%.6f" % (float(value) / 1_000_000)).rstrip("0").rstrip(".")

        rows = []
        for item in result.get("plans", []):
            if not isinstance(item, dict):
                continue
            currency = str(item.get("currency") or "USD")
            price_cfg = item.get("price_json") if isinstance(item.get("price_json"), dict) else {}
            cycle = cycle_labels.get(str(price_cfg.get("cycle") or "month"), str(price_cfg.get("cycle") or "月"))
            price_text = money(price_cfg.get("price_micros"), currency) + " / " + cycle
            bg = price_cfg.get("buy_get") if isinstance(price_cfg.get("buy_get"), dict) else None
            if bg:
                price_text += "（买" + str(bg.get("buy_months")) + "送" + str(bg.get("get_months")) + "）"
            quotas_cfg = item.get("quotas_json") if isinstance(item.get("quotas_json"), dict) else {}
            pools = quotas_cfg.get("pools") if isinstance(quotas_cfg.get("pools"), list) else []
            pool_parts = [
                str(pool.get("id") or "?") + " " + str(pool.get("credits") or 0) + "（" + window_labels.get(str(pool.get("window") or ""), str(pool.get("window") or "—")) + "）"
                for pool in pools if isinstance(pool, dict)
            ]
            pools_text = "，".join(pool_parts) or "—"
            charge_cfg = item.get("credit_charge_json") if isinstance(item.get("credit_charge_json"), dict) else {}
            charge_text = charge_labels.get(str(charge_cfg.get("mode") or "api_price"), str(charge_cfg.get("mode") or "—"))
            if charge_cfg.get("mode") == "coefficient" and (charge_cfg.get("coefficient_cel") or charge_cfg.get("coefficient") is not None):
                charge_text += " · CEL" if charge_cfg.get("coefficient_cel") else " ×" + str(charge_cfg.get("coefficient"))
            if charge_cfg.get("off_peak_percent") is not None:
                charge_text += " · 非高峰 " + str(charge_cfg.get("off_peak_percent")) + "%"
            if charge_cfg.get("unconfirmed") is True:
                charge_text += " · 待确认"
            overage_cfg = item.get("overage_json") if isinstance(item.get("overage_json"), dict) else {}
            overage_text = overage_labels.get(str(overage_cfg.get("mode") or "wait"), str(overage_cfg.get("mode") or "—"))
            if overage_cfg.get("mode") == "api_pricing" and overage_cfg.get("discount_percent") is not None:
                overage_text += " " + str(overage_cfg.get("discount_percent")) + "%"
            if overage_cfg.get("mode") == "wait" and overage_cfg.get("wait_for"):
                overage_text += "（等待 " + str(overage_cfg.get("wait_for")) + "）"
            provider = item.get("provider_name") or item.get("provider_id") or "通用"
            line_text = str(item.get("product_line") or "—")
            if item.get("tier"):
                line_text += " / " + str(item.get("tier"))
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            rows.append(
                [
                    str(item.get("id") or "—"),
                    "v" + str(item.get("version") or "—"),
                    str(item.get("name") or "—"),
                    line_text,
                    str(provider),
                    currency,
                    price_text,
                    pools_text,
                    charge_text,
                    overage_text,
                    period,
                    state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                ]
            )
        blocks = [
            table_block(
                prefix + "-billing-plans",
                "订阅套餐目录",
                ["编号", "版本", "名称", "产品线 / 档位", "服务商", "币种", "价格 / 周期", "额度池", "抵扣", "超限", "生效期", "状态"],
                rows,
            )
        ]
        if isinstance(result.get("holdings"), list):
            holding_rows = []
            for item in result.get("holdings"):
                if not isinstance(item, dict):
                    continue
                plan_text = str(item.get("plan_id") or "—") + " v" + str(item.get("plan_version") or "—")
                if item.get("plan_name"):
                    plan_text += " · " + str(item.get("plan_name"))
                account = "acct " + str(item.get("provider_account_ref")) if item.get("provider_account_ref") else "acct —"
                account += " · " + str(item.get("note") or "无备注")
                paid = money(item.get("paid_amount_micros"), str(item.get("currency") or "USD"))
                holding_rows.append(
                    [
                        str(item.get("id") or "—"),
                        plan_text,
                        str(item.get("provider_id") or "—") + " · " + account,
                        holding_state_labels.get(str(item.get("effective_state") or ""), str(item.get("effective_state") or "—")) + "（" + str(item.get("status") or "—") + "）",
                        str(item.get("starts_at") or "—") + " ~ " + str(item.get("ends_at") or "长期"),
                        paid,
                        "自动续费" if item.get("auto_renew") else "不自动续费",
                    ]
                )
            blocks.append(
                table_block(
                    prefix + "-billing-plan-holdings",
                    "套餐持有实例",
                    ["持有编号", "套餐 / 版本", "服务商 / 账号", "生效状态", "起止", "支付金额", "续费"],
                    holding_rows,
                )
            )
        return blocks, []
    if name == "list_subscription_templates":
        cycle_labels = {"month": "连续包月", "quarter": "连续包季", "year": "连续包年"}
        rows = []
        for item in result.get("templates", []):
            if not isinstance(item, dict):
                continue
            currency = str(item.get("currency") or "USD")
            term_parts = []
            for option in item.get("terms") or []:
                if not isinstance(option, dict):
                    continue
                label = str(option.get("label") or cycle_labels.get(str(option.get("term") or ""), option.get("term") or "—"))
                text = label + " " + _money_text(option.get("price_micros"), currency)
                if option.get("discount_label"):
                    text += "（" + str(option.get("discount_label")) + "）"
                term_parts.append(text)
            tier = str(item.get("tier") or "")
            rows.append(
                [
                    str(item.get("template_id") or "—"),
                    str(item.get("provider_name") or item.get("preset_id") or "—"),
                    str(item.get("product_line") or "—") + (" / " + tier if tier else ""),
                    str(item.get("name") or "—"),
                    currency,
                    "；".join(term_parts) or "—",
                    "、".join(str(model) for model in (item.get("models") or [])[:6]) or "—",
                ]
            )
        return [
            table_block(
                prefix + "-subscription-templates",
                "订阅方案模板",
                ["模板", "厂商", "产品线 / 档位", "名称", "币种", "周期价", "模型"],
                rows,
            )
        ], []
    if name == "list_subscriptions":
        state_labels = {"active": "生效中", "scheduled": "未开始", "expired": "已过期", "cancelled": "已取消", "invalid": "已失效"}

        def _subscription_rows(items):
            out_rows = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                bindings = item.get("bindings") if isinstance(item.get("bindings"), list) else []
                binding_parts = [
                    str(binding.get("scope_kind") or "?") + ":" + str(binding.get("scope_value") or "?")
                    for binding in bindings
                    if isinstance(binding, dict)
                ]
                plan_text = str(item.get("plan_id") or "—") + " v" + str(item.get("plan_version") or "—")
                if item.get("plan_name"):
                    plan_text += " · " + str(item.get("plan_name"))
                currency = str(item.get("currency") or "USD")
                out_rows.append(
                    [
                        str(item.get("id") or "—"),
                        str(item.get("provider_name") or item.get("provider_id") or "—"),
                        plan_text,
                        state_labels.get(str(item.get("effective_state") or ""), str(item.get("effective_state") or "—")),
                        str(item.get("starts_at") or "—") + " ~ " + str(item.get("ends_at") or "长期"),
                        _money_text(item.get("paid_amount_micros"), currency),
                        "，".join(binding_parts) or "未绑定",
                    ]
                )
            return out_rows

        if isinstance(result.get("subscription"), dict):
            rows = _subscription_rows([result["subscription"]])
            title = "订阅详情"
        else:
            rows = _subscription_rows(result.get("subscriptions") or [])
            title = "订阅清单"
        return [
            table_block(
                prefix + "-subscriptions",
                title,
                ["订阅", "厂商", "套餐 / 版本", "状态", "起止", "支付金额", "绑定"],
                rows,
            )
        ], []
    if name == "list_subscription_costs":
        state_labels = {"open": "进行中", "draft": "草稿"}
        reason_labels = {
            "no_subscription_binding": "未绑定订阅",
            "ambiguous_subscription": "多个订阅归属不唯一",
            "no_active_subscription": "订阅不在有效期",
            "missing_plan_version": "缺少套餐版本",
            "model_not_covered": "模型不在套餐白名单",
            "missing_tokens": "缺少令牌数",
            "billing_conflict": "按量与订阅冲突",
        }
        blocks: list[dict] = []
        periods = result.get("periods")
        if isinstance(periods, list):
            period_rows = [
                [
                    str(item.get("period") or "—"),
                    state_labels.get(str(item.get("status") or ""), str(item.get("status") or "—")),
                    str(item.get("day_offset_minutes") or 0),
                    str(item.get("explicit_bills") or 0),
                ]
                for item in periods
                if isinstance(item, dict)
            ]
            blocks.append(
                table_block(
                    prefix + "-cost-periods",
                    "成本账期",
                    ["账期", "状态", "统计偏移(分钟)", "手工账单数"],
                    period_rows,
                )
            )
        bills_payload = result.get("bills")
        if isinstance(bills_payload, list):
            bills_payload = {"period": result.get("period"), "bills": bills_payload}
        if not isinstance(bills_payload, dict):
            bills_payload = None
        if bills_payload is not None:
            bill_rows = []
            for item in bills_payload.get("bills") or []:
                if not isinstance(item, dict):
                    continue
                currency = str(item.get("currency") or "USD")
                bill_rows.append(
                    [
                        str(item.get("id") or "—"),
                        str(item.get("holding_id") or "—"),
                        currency,
                        _money_text(item.get("amount_micros"), currency),
                        "手工确认" if item.get("source") == "manual" else "自动摊销",
                        str(item.get("invoice_ref") or item.get("note") or "—"),
                        "是" if item.get("confirmed") else "否",
                    ]
                )
            blocks.append(
                table_block(
                    prefix + "-cost-bills",
                    "订阅账单 " + str(bills_payload.get("period") or ""),
                    ["账单", "订阅", "币种", "金额", "来源", "凭证 / 备注", "已确认"],
                    bill_rows,
                )
            )
        allocation = result.get("allocation")
        if not isinstance(allocation, dict) and (
            isinstance(result.get("lines"), list) or isinstance(result.get("summary"), dict)
        ):
            allocation = result
        if not isinstance(allocation, dict):
            allocation = None
        if allocation is not None:
            summary = allocation.get("summary") if isinstance(allocation.get("summary"), dict) else {}
            totals = summary.get("currency_totals") if isinstance(summary.get("currency_totals"), list) else []
            total_rows = []
            for item in totals:
                if not isinstance(item, dict):
                    continue
                currency = str(item.get("currency") or "USD")
                total_rows.append(
                    [
                        currency,
                        _money_text(item.get("bill_micros"), currency),
                        _money_text(item.get("allocated_micros"), currency),
                        _money_text(item.get("unallocated_micros"), currency),
                        str(item.get("tokens_total") or 0),
                        _money_text(item.get("reference_unit_price_micros"), currency),
                    ]
                )
            blocks.append(
                table_block(
                    prefix + "-cost-totals",
                    "分摊汇总 " + str(allocation.get("period") or "") + "（" + str(allocation.get("status") or "—") + "）",
                    ["币种", "账单金额", "已分摊", "未分摊", "令牌", "参考单价 / 百万 token"],
                    total_rows,
                )
            )
            group_by = str(result.get("group_by") or "")
            group_label = {"org": "组织", "project": "项目", "model": "模型", "key": "密钥"}.get(group_by, "归属")
            line_rows = []
            for item in allocation.get("lines") or []:
                if not isinstance(item, dict):
                    continue
                currency = str(item.get("currency") or "USD")
                if item.get("unallocated"):
                    label = "未分摊"
                else:
                    label = str(
                        item.get(group_by)
                        or item.get("org_id")
                        or item.get("project_id")
                        or item.get("model")
                        or item.get("virtual_key_id")
                        or "（未分配）"
                    )
                line_rows.append(
                    [
                        label,
                        currency,
                        _money_text(item.get("amount_micros"), currency),
                        str(item.get("tokens_total") or 0),
                        str(item.get("weight_value") or 0),
                        str(item.get("event_count") or 0),
                        reason_labels.get(str(item.get("unallocated_reason") or ""), str(item.get("unallocated_reason") or "—")),
                        _money_text(item.get("reference_unit_price_micros"), currency),
                    ]
                )
            blocks.append(
                table_block(
                    prefix + "-cost-lines",
                    "分摊明细（按" + group_label + "）",
                    ["分组", "币种", "分摊金额", "令牌", "权重", "事件数", "未分摊原因", "参考单价 / 百万 token"],
                    line_rows,
                )
            )
            unrated = summary.get("unrated") if isinstance(summary.get("unrated"), list) else []
            if unrated:
                unrated_rows = [
                    [
                        reason_labels.get(str(item.get("reason") or ""), str(item.get("reason") or "—")),
                        str(item.get("event_count") or 0),
                        str(item.get("tokens_in") or 0),
                        str(item.get("tokens_out") or 0),
                    ]
                    for item in unrated
                    if isinstance(item, dict)
                ]
                blocks.append(
                    table_block(
                        prefix + "-cost-unrated",
                        "未评级用量",
                        ["原因", "事件数", "输入令牌", "输出令牌"],
                        unrated_rows,
                    )
                )
        if not blocks:
            blocks.append(text_block(prefix + "-cost-empty", "没有查到成本分摊数据（管理库可能还没有账期记录）。"))
        return blocks, []
    if name == "list_credit_packs":
        state_labels = {"active": "生效中", "scheduled": "待生效", "expired": "已过期"}
        kind_labels = {"pack": "固定积分包", "balance_topup": "充值余额", "extra_usage": "额外用量"}
        rows = []
        for item in result.get("packs", []):
            if not isinstance(item, dict):
                continue
            credits_cfg = item.get("credits_json") if isinstance(item.get("credits_json"), dict) else {}
            validity = item.get("validity_json") if isinstance(item.get("validity_json"), dict) else {}
            if credits_cfg.get("mode", "fixed") == "api_price":
                credits_text = "按接口价折算"
            else:
                credits_text = str(credits_cfg.get("credits") or 0) + " 积分"
            if validity.get("never_expires") is True:
                validity_text = "永不过期"
            elif validity.get("months"):
                validity_text = str(validity.get("months")) + " 个月"
            elif validity.get("days"):
                validity_text = str(validity.get("days")) + " 天"
            else:
                validity_text = "—"
            limits = item.get("limits_json") if isinstance(item.get("limits_json"), dict) else {}
            limit_parts = []
            if limits.get("min_amount_micros") is not None:
                limit_parts.append("单次最低 " + str(limits.get("min_amount_micros")))
            if limits.get("daily_amount_limit_micros") is not None:
                limit_parts.append("每日上限 " + str(limits.get("daily_amount_limit_micros")))
            if limits.get("balance_cap_micros") is not None:
                limit_parts.append("余额上限 " + str(limits.get("balance_cap_micros")))
            if limits.get("max_purchases_per_day") is not None:
                limit_parts.append("每日 " + str(limits.get("max_purchases_per_day")) + " 次")
            if limits.get("max_purchases_per_month") is not None:
                limit_parts.append("每月 " + str(limits.get("max_purchases_per_month")) + " 个")
            refund = item.get("refund_json") if isinstance(item.get("refund_json"), dict) else {}
            refund_text = "可退款" if refund.get("refundable") is True else "不可退款"
            provider = item.get("provider_name") or item.get("provider_id") or "通用"
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            rows.append(
                [
                    str(item.get("id") or "—"),
                    "v" + str(item.get("version") or "—"),
                    str(item.get("name") or "—"),
                    kind_labels.get(str(item.get("kind") or ""), str(item.get("kind") or "—")),
                    str(provider),
                    credits_text + " / " + str(item.get("currency") or "—"),
                    validity_text,
                    "，".join(limit_parts) + " " + refund_text if limit_parts else refund_text,
                    period,
                    state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                ]
            )
        return [
            table_block(
                prefix + "-credit-packs",
                "积分包与充值目录",
                ["编号", "版本", "名称", "类型", "服务商", "面额 / 币种", "有效期", "限制 / 退款", "生效期", "状态"],
                rows,
            ),
            text_block(prefix + "-credit-packs-local-note", "以上为平台积分账本与积分包目录，不是上游接入方账户余额或套餐额度。"),
        ], []
    if name == "list_provider_fees":
        state_labels = {"active": "生效中", "scheduled": "待生效", "expired": "已过期"}
        type_labels = {"platform_fee": "平台费", "byok_fee": "BYOK 费"}
        basis_labels = {
            "topup_amount": "充值金额",
            "list_cost": "推理刊例成本",
            "byok_cost": "BYOK 推理成本",
            "monthly_subtotal": "月小计",
        }
        charge_labels = {"on_top": "加在所购之上", "credit_balance": "从余额扣除"}
        period_labels = {"one_time": "一次性", "day": "按日", "month": "按月", "year": "按年"}
        rows = []
        for item in result.get("fees", []):
            if not isinstance(item, dict):
                continue
            effect = item.get("effect_json") if isinstance(item.get("effect_json"), dict) else {}
            fee_parts = []
            if effect.get("percentage") is not None:
                fee_parts.append(str(effect.get("percentage")) + "%")
            if effect.get("fixed_micros"):
                fee_parts.append("固定 " + str(effect.get("fixed_micros")))
            if effect.get("minimum_micros"):
                fee_parts.append("最低 " + str(effect.get("minimum_micros")))
            if effect.get("maximum_micros") is not None:
                fee_parts.append("上限 " + str(effect.get("maximum_micros")))
            if effect.get("waiver_micros"):
                fee_parts.append("免额 " + str(effect.get("waiver_micros")))
            fee_parts.append(period_labels.get(str(effect.get("period") or "one_time"), str(effect.get("period") or "一次性")))
            provider = item.get("provider_name") or item.get("provider_id") or "通用"
            period = str(item.get("effective_from") or "—") + " ~ " + str(item.get("effective_to") or "长期")
            rows.append(
                [
                    str(item.get("id") or "—"),
                    "v" + str(item.get("version") or "—"),
                    str(item.get("name") or "—") + " / " + type_labels.get(str(item.get("fee_type") or ""), str(item.get("fee_type") or "—")),
                    str(provider),
                    basis_labels.get(str(item.get("basis") or ""), str(item.get("basis") or "—")) + " / " + str(item.get("currency") or "—"),
                    "，".join(fee_parts) + " · " + charge_labels.get(str(item.get("charge_to") or ""), str(item.get("charge_to") or "—")),
                    period,
                    state_labels.get(str(item.get("state") or ""), str(item.get("state") or "—")),
                ]
            )
        return [
            table_block(
                prefix + "-provider-fees",
                "平台费与 BYOK 费",
                ["编号", "版本", "名称 / 类型", "服务商", "基数 / 币种", "费用 / 收费方式", "生效期", "状态"],
                rows,
            )
        ], []
    if name == "list_official_price_drafts":
        mode_labels = {"new": "新建", "next_version": "新版本"}
        rows = []
        for item in result.get("drafts") or []:
            if not isinstance(item, dict):
                continue
            price = item.get("base_price") if isinstance(item.get("base_price"), dict) else None
            rule = item.get("rule") if isinstance(item.get("rule"), dict) else None

            def label_for(draft_part: dict | None) -> str:
                if not draft_part:
                    return "—"
                mode = mode_labels.get(str(draft_part.get("mode") or ""), str(draft_part.get("mode") or "—"))
                return "%s %s" % (mode, draft_part.get("entry_id") or "—")

            reasons = [str(reason) for reason in (item.get("review_reasons") or [])]
            terms = list(item.get("unmodeled_terms") or [])
            if reasons or terms:
                review_parts = list(reasons)
                if terms:
                    review_parts.append("未建模条款 %d 条" % len(terms))
                review_text = "需核对：" + "、".join(review_parts)
            else:
                review_text = "无"
            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            rows.append(
                [
                    str(item.get("draft_id") or "—"),
                    label_for(price),
                    label_for(rule),
                    review_text,
                    str(source.get("label") or "—"),
                ]
            )
        return [table_block(prefix + "-official-drafts", "官方计价草案", ["草案", "基础价", "规则", "待核对", "来源"], rows)], []
    if name == "list_organizations":
        kind_labels = {"internal": "内部", "external": "外部"}
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                kind_labels.get(str(item.get("kind") or ""), str(item.get("kind") or "—")),
                "启用" if item.get("enabled") else "停用",
                str(item.get("subjects") or 0),
                "%s / %s" % (item.get("keys_enabled") or 0, item.get("keys") or 0),
                str(item.get("team_count") or 0),
                str(item.get("project_count") or 0),
                _org_usage_calls_text(item.get("usage")),
                _org_quota_remaining_text(item.get("quota")),
            ]
            for item in result.get("organizations", [])
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-orgs",
                "组织目录",
                ["组织", "名称", "类型", "状态", "成员", "密钥（启用中 / 合计）", "团队", "项目", "近 30 天调用", "配额余量"],
                rows,
            )
        ], []
    if name == "organization_detail":
        org = result.get("organization") if isinstance(result.get("organization"), dict) else {}
        summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        if "models" in org:
            models = org.get("models")
            models_text = (
                "、".join(str(model) for model in models)
                if isinstance(models, list) and models
                else "未设置（不限）"
            )
        else:
            models_text = str(org.get("models_status") or "未迁移")
        kind_labels = {"internal": "内部", "external": "外部"}
        blocks = [
            table_block(
                prefix + "-org-overview",
                "组织概览",
                ["项目", "值"],
                [
                    ["组织", str(org.get("id") or "—")],
                    ["名称", str(org.get("name") or "—")],
                    ["类型", kind_labels.get(str(org.get("kind") or ""), str(org.get("kind") or "—"))],
                    ["状态", "启用" if org.get("enabled") else "停用"],
                    ["模型上限", models_text],
                    ["成员", str(summary.get("subject_count", 0))],
                    ["团队", str(summary.get("team_count", 0))],
                    ["项目", str(summary.get("project_count", 0))],
                    [
                        "组织归属密钥",
                        "%s / %s（启用中 / 合计）" % (
                            summary.get("enabled_key_count", 0), summary.get("key_count", 0)
                        ),
                    ],
                    ["近 30 天调用", _org_usage_calls_text(usage)],
                    ["配额余量", _org_quota_remaining_text(result.get("quota"))],
                ],
            ),
            table_block(
                prefix + "-org-members",
                "组织成员",
                ["用户", "角色", "状态"],
                [
                    [
                        str(member.get("user_id") or "—"),
                        str(member.get("user_role") or "—"),
                        "启用" if member.get("enabled") else "停用",
                    ]
                    for member in result.get("members", [])
                    if isinstance(member, dict)
                ],
            ),
            table_block(
                prefix + "-org-teams",
                "组织团队",
                ["团队", "名称", "状态", "成员", "项目", "密钥"],
                [
                    [
                        str(team.get("id") or "—"),
                        str(team.get("name") or team.get("team_alias") or "—"),
                        "启用" if team.get("enabled") else "停用",
                        str(team.get("member_count") or 0),
                        str(team.get("project_count") or 0),
                        str(team.get("key_count") or 0),
                    ]
                    for team in result.get("teams", [])
                    if isinstance(team, dict)
                ],
            ),
            table_block(
                prefix + "-org-projects",
                "组织项目",
                ["项目", "名称", "团队", "状态", "密钥"],
                [
                    [
                        str(project.get("id") or "—"),
                        str(project.get("name") or project.get("project_alias") or "—"),
                        str(project.get("team_name") or project.get("team_id") or "—"),
                        "启用" if project.get("enabled") else "停用",
                        str(project.get("key_count") or 0),
                    ]
                    for project in result.get("projects", [])
                    if isinstance(project, dict)
                ],
            ),
            table_block(
                prefix + "-org-keys",
                "组织归属密钥",
                ["密钥", "用户", "团队 / 项目", "状态"],
                [
                    [
                        str(key.get("id") or "—"),
                        str(key.get("user_id") or ("服务账号" if key.get("is_service_account") else "—")),
                        "%s / %s" % (key.get("team_id") or "—", key.get("project_id") or "—"),
                        str(key.get("status_text") or key.get("status") or "—"),
                    ]
                    for key in result.get("keys", [])
                    if isinstance(key, dict)
                ],
            ),
        ]
        trend = usage.get("trend_7d") if isinstance(usage.get("trend_7d"), list) else []
        if usage.get("status") == "ok" and trend:
            blocks.append(
                bar_block(
                    prefix + "-org-trend",
                    "近 7 天调用趋势",
                    [
                        {"label": str(point.get("day") or ""), "value": int(point.get("calls") or 0)}
                        for point in trend
                        if isinstance(point, dict)
                    ],
                    "次",
                )
            )
        elif usage.get("status") != "ok":
            blocks.append(
                text_block(
                    prefix + "-org-trend-unavailable",
                    "用量暂时无法计算：" + str(usage.get("reason_text") or "原因未知"),
                    "warn",
                )
            )
        return blocks, []
    if name == "list_users":
        status_labels = {"invited": "待激活", "active": "启用中", "disabled": "已停用"}
        kind_labels = {"internal": "内部", "external": "外部"}
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("login_name") or "—"),
                str(item.get("display_name") or "—"),
                kind_labels.get(str(item.get("kind") or ""), str(item.get("kind") or "—")),
                status_labels.get(str(item.get("status") or ""), "启用" if item.get("enabled") else "停用"),
                "、".join(str(v) for v in item.get("org_ids") or []) or "—",
                "、".join(str(v) for v in item.get("team_ids") or []) or "—",
                str(item.get("key_count") or 0),
            ]
            for item in result.get("users", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-users", "内部用户", ["用户", "登录名", "展示名", "类型", "状态", "组织", "团队", "密钥数"], rows)], []
    if name == "list_teams":
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                str(item.get("team_alias") or "—"),
                str(item.get("organization_name") or item.get("organization_id") or "独立团队"),
                "启用" if item.get("enabled") else "停用",
                str(item.get("member_count") or 0),
                str(item.get("project_count") or 0),
                str(item.get("key_count") or 0),
                "、".join(str(v) for v in item.get("models") or []) or "不限",
            ]
            for item in result.get("teams", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-teams", "团队", ["团队", "名称", "别名", "组织", "状态", "成员", "项目", "密钥", "模型限制"], rows)], []
    if name == "team_detail":
        def _org_display(item: dict) -> str:
            return str(item.get("organization_name") or item.get("organization_id") or "独立团队")

        def _limit_text(value, money: bool = False) -> str:
            if value is None:
                return "继承"
            if value == -1:
                return "不限"
            if value == 0:
                return "禁止"
            return _money_text(value) if money else str(value)

        def _member_spend_text(member: dict) -> str:
            if member.get("spend_state") == "unavailable":
                return "花费暂时无法计算"
            period = str(member.get("spend_period") or "month")
            return _money_text(member.get("spend_micros")) + "（周期 " + period + "）"

        def _member_budget_text(member: dict) -> str:
            state = str(member.get("budget_state") or "")
            if state == "unconfigured":
                return "未配置预算"
            if state == "unavailable":
                return "预算暂时无法读取"
            budget = member.get("budget")
            if not isinstance(budget, dict):
                return "—"
            limits = "上限 请求 %s / 令牌 %s / 金额 %s" % (
                _limit_text(budget.get("max_requests")),
                _limit_text(budget.get("max_tokens")),
                _limit_text(budget.get("max_amount_micros"), money=True),
            )
            if member.get("spend_state") == "unavailable":
                return limits + "；已用与余量暂时无法计算"
            usage = budget.get("usage") or {}
            remaining = budget.get("remaining") or {}
            over_by = budget.get("over_by") or {}
            used = "已用 请求 %s / 令牌 %s / 金额 %s" % (
                usage.get("requests", 0),
                usage.get("tokens", 0),
                _money_text(usage.get("spent_micros", 0)),
            )
            rem = "余量 请求 %s / 令牌 %s / 金额 %s" % (
                remaining.get("requests") if remaining.get("requests") is not None else "—",
                remaining.get("tokens") if remaining.get("tokens") is not None else "—",
                _money_text(remaining.get("spent_micros")),
            )
            over_values = (
                int(over_by.get("requests") or 0),
                int(over_by.get("tokens") or 0),
                int(over_by.get("spent_micros") or 0),
            )
            over = ""
            if any(value > 0 for value in over_values):
                over = "；超出 请求 %s / 令牌 %s / 金额 %s" % (
                    over_values[0], over_values[1], _money_text(over_values[2]),
                )
            percent = budget.get("used_percent")
            pct = "；已用 %s%%" % percent if percent is not None else ""
            return limits + "；" + used + "；" + rem + over + pct

        team = result.get("team") if isinstance(result.get("team"), dict) else {}
        members = [item for item in result.get("members", []) if isinstance(item, dict)]
        projects = [item for item in result.get("projects", []) if isinstance(item, dict)]
        keys = [item for item in result.get("keys", []) if isinstance(item, dict)]
        role_labels = {"admin": "团队管理员", "user": "团队成员"}
        overview_rows = [[
            str(team.get("id") or "—"),
            str(team.get("name") or "—"),
            str(team.get("team_alias") or "—"),
            _org_display(team),
            "启用" if team.get("enabled") else "停用",
            str(result.get("member_count", len(members))),
            str(result.get("project_count", len(projects))),
            str(result.get("key_count", len(keys))),
            "、".join(str(v) for v in team.get("models") or []) or "不限",
        ]]
        member_rows = [
            [
                "%s（%s）" % (
                    str(member.get("user_id") or "—"),
                    str(member.get("display_name") or member.get("login_name") or member.get("user_id") or "—"),
                ),
                role_labels.get(str(member.get("role") or ""), str(member.get("role") or "—")),
                "启用" if member.get("enabled") else "停用",
                _member_spend_text(member),
                str(member.get("unpriced_tokens") or 0)
                + ("（未计入估算）" if member.get("unpriced_tokens") else ""),
                _member_budget_text(member),
            ]
            for member in members
        ]
        project_rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                str(item.get("project_alias") or "—"),
                "启用" if item.get("enabled") else "停用",
            ]
            for item in projects
        ]
        key_rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("user_id") or ("服务账号" if item.get("is_service_account") else "—")),
                str(item.get("project_id") or "—"),
                str(item.get("status_text") or item.get("status") or "—"),
            ]
            for item in keys
        ]
        return [
            table_block(
                prefix + "-team-overview",
                "团队概览",
                ["团队", "名称", "别名", "组织", "状态", "成员数", "项目数", "密钥数", "模型限制"],
                overview_rows,
            ),
            table_block(
                prefix + "-team-members",
                "团队成员",
                ["成员", "角色", "状态", "花费", "未计价令牌", "预算"],
                member_rows,
            ),
            table_block(prefix + "-team-projects", "团队项目", ["项目", "名称", "别名", "状态"], project_rows),
            table_block(prefix + "-team-keys", "团队密钥", ["密钥", "归属用户", "项目", "状态"], key_rows),
        ], []

    if name == "list_projects":
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                str(item.get("project_alias") or "—"),
                str(item.get("team_name") or item.get("team_id") or "未归属团队"),
                str(item.get("organization_id") or "—"),
                "启用" if item.get("enabled") else "停用",
                str(item.get("key_count") or 0),
                "、".join(str(v) for v in item.get("models") or []) or "不限",
            ]
            for item in result.get("projects", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-projects", "项目", ["项目", "名称", "别名", "团队", "组织", "状态", "密钥数", "模型限制"], rows)], []
    if name == "list_agents":
        def available_key_count(item: dict) -> int:
            # 可用密钥数：Agent 停用或隔离时名下密钥全部失败关闭，否则沿用 enabled_key_count
            if not item.get("enabled") or item.get("kill_switch"):
                return 0
            return int(item.get("enabled_key_count") or 0)

        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                "启用" if item.get("enabled") else "停用",
                "隔离中" if item.get("kill_switch") else "正常",
                str(item.get("key_count") or 0),
                str(available_key_count(item)),
            ]
            for item in result.get("agents", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-agents", "Agent 清单", ["Agent", "名称", "状态", "隔离开关", "密钥数", "可用密钥数"], rows)], []
    if name == "list_dictionary":
        kind_labels = {"application": "应用", "tool": "工具"}
        rows = [
            [
                kind_labels.get(str(item.get("kind") or ""), str(item.get("kind") or "—")),
                str(item.get("id") or "—"),
                str(item.get("name") or "—"),
                "启用" if item.get("enabled") else "停用",
                str(item.get("default_key_count") or 0),
            ]
            for item in result.get("entries", [])
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-dictionary", "归属字典", ["类型", "编号", "名称", "状态", "默认密钥数"], rows)], []
    if name == "list_quotas":
        def _limit(value):
            return "继承" if value is None else str(value)

        def _usd_amount(value):
            if value is None:
                return "—"
            try:
                micros = int(value)
            except (TypeError, ValueError):
                return str(value)
            sign = "-" if micros < 0 else ""
            whole, frac = divmod(abs(micros), 1_000_000)
            frac_text = ("%06d" % frac).rstrip("0")
            return sign + "$" + format(whole, ",") + ("." + frac_text if frac_text else "")

        def _usd_text(value):
            if value is None:
                return "继承"
            try:
                micros = int(value)
            except (TypeError, ValueError):
                return str(value)
            if micros == -1:
                return "不限"
            if micros == 0:
                return "禁止"
            return _usd_amount(micros)

        def _used(item):
            usage = item.get("usage")
            if not isinstance(usage, dict):
                return "—"
            return "请求 %s · 令牌 %s · %s" % (
                usage.get("requests", 0),
                usage.get("tokens", 0),
                _usd_amount(usage.get("spent_micros", 0)),
            )

        rows = [
            [
                str(item.get("scope_kind") or "—"),
                str(item.get("scope_id") or "—"),
                str(item.get("period") or "month"),
                _limit(item.get("max_requests")),
                _limit(item.get("max_tokens")),
                _usd_text(item.get("max_amount_micros")),
                _used(item),
                "—" if item.get("used_percent") is None else "%s%%" % item.get("used_percent"),
                ("硬限" if item.get("limit_mode") == "hard" else "软限")
                + " · "
                + str(item.get("overage_action") or "—"),
            ]
            for item in result.get("policies", [])
            if isinstance(item, dict)
        ]
        blocks = [
            table_block(
                prefix + "-quotas",
                "配额策略",
                ["范围", "编号", "周期", "请求上限", "令牌上限", "金额上限", "已用", "百分比", "模式"],
                rows,
            ),
            text_block(prefix + "-quotas-local-note", "以上为网关本地配额与限流策略，不是上游接入方账户余额或套餐额度。"),
        ]
        note = str(result.get("note") or "")
        if "admin migrate --keys" in note:
            blocks.append(text_block(prefix + "-quotas-identity-note", note))
        return blocks, []
    if name == "list_alerts":
        kind_labels = {
            "quota_threshold": "配额阈值", "cost_anomaly": "成本异常",
            "upstream_failure": "上游故障", "credential_expiry": "凭证到期",
            "security": "安全通知", "onboarding_failure": "入驻任务失败",
            "tracking_failure": "上游跟踪失败",
        }
        rules = [
            [
                str(rule.get("id") or "—"),
                kind_labels.get(str(rule.get("kind") or ""), str(rule.get("kind") or "—")),
                str(rule.get("name") or "—"),
                "启用" if rule.get("enabled") else "停用",
                str(rule.get("config_summary") or "—"),
                str(len(rule.get("channel_ids") or [])),
                "、".join(str(item) for item in (rule.get("recipients") or [])) or "—",
                "、".join(str(item) for item in (rule.get("subscriber_roles") or [])) or "—",
            ]
            for rule in result.get("rules", [])
            if isinstance(rule, dict)
        ]
        events = [
            [
                str(event.get("ts") or "—"),
                kind_labels.get(str(event.get("kind") or ""), str(event.get("kind") or "—")),
                str(event.get("severity") or "—"),
                str(event.get("title") or "—"),
                str(event.get("status") or "—"),
                str(event.get("detail_summary") or "—"),
            ]
            for event in result.get("events", [])
            if isinstance(event, dict)
        ]
        blocks = [
            table_block(
                prefix + "-alert-rules",
                "告警规则",
                ["规则", "类型", "名称", "状态", "阈值/条件", "渠道数", "收件人", "订阅角色"],
                rules,
            ),
            table_block(
                prefix + "-alert-events",
                "最近告警事件",
                ["时间", "类型", "级别", "标题", "状态", "详情"],
                events,
            ),
        ]
        channels = [
            [
                str(channel.get("id") or "—"),
                str(channel.get("kind") or "—"),
                str(channel.get("name") or "—"),
                "启用" if channel.get("enabled") else "停用",
            ]
            for channel in result.get("channels", [])
            if isinstance(channel, dict)
        ]
        if channels:
            blocks.append(
                table_block(prefix + "-alert-channels", "通知渠道", ["渠道", "类型", "名称", "状态"], channels)
            )
        silences = [
            [
                str(silence.get("id") or "—"),
                str(silence.get("reason") or "—"),
                str(silence.get("starts_at") or "—"),
                str(silence.get("ends_at") or "—"),
                "、".join(
                    kind_labels.get(str(kind), str(kind)) for kind in (silence.get("kinds") or [])
                ) or "全部",
            ]
            for silence in result.get("silences", [])
            if isinstance(silence, dict)
        ]
        if silences:
            blocks.append(
                table_block(
                    prefix + "-alert-silences",
                    "静默窗口",
                    ["编号", "理由", "开始", "结束", "类型"],
                    silences,
                )
            )
        return blocks, []
    if name == "list_tracking_sources":
        rows = [
            [
                str(item.get("provider_id") or "—"),
                str(item.get("source_id") or "—"),
                str(item.get("kind") or "—"),
                "启用" if item.get("enabled") else "停用",
                str(item.get("last_checked_at") or "—"),
                "—" if item.get("last_http_status") is None else str(item.get("last_http_status")),
                str(item.get("last_error") or "—"),
            ]
            for item in result.get("sources", [])
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-tracking-sources",
                "跟踪来源",
                ["接入方", "来源", "类型", "状态", "最近检查", "HTTP", "最近错误"],
                rows,
            )
        ], []
    if name == "list_tracking_runs":
        rows = [
            [
                str(item.get("run_id") or "—"),
                str(item.get("started_at") or "—"),
                str(item.get("trigger") or "—"),
                str(item.get("status") or "—"),
                str(item.get("source_count") or 0),
                str(item.get("failed_count") or 0),
                str(item.get("error_summary") or "—"),
            ]
            for item in result.get("runs", [])
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-tracking-runs",
                "跟踪运行",
                ["运行", "开始", "触发", "状态", "来源数", "失败", "错误摘要"],
                rows,
            )
        ], []
    if name == "list_provider_balances":
        def balance_text(items):
            parts = []
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                currency = str(item.get("currency") or "")
                if item.get("unlimited"):
                    parts.append("不限 " + currency)
                    continue
                remaining = item.get("remaining")
                total = item.get("total")
                if remaining is None and total is None:
                    continue
                if total is None:
                    parts.append(str(remaining) + " " + currency)
                else:
                    parts.append(str(remaining if remaining is not None else "—") + "/" + str(total) + " " + currency)
            return "；".join(parts) or "—"

        from server.system import provider_balance

        def support_text(item):
            label = item.get("support_label")
            if not isinstance(label, str) or not label:
                label = provider_balance.support_label(item.get("support"))
            reason = item.get("unsupported_reason_text")
            if not isinstance(reason, str) or not reason:
                raw_reason = item.get("unsupported_reason")
                if isinstance(raw_reason, str) and raw_reason:
                    reason = provider_balance.unsupported_reason_text(raw_reason)
                elif item.get("support") == "unknown":
                    reason = provider_balance.unsupported_reason_text("presets_unavailable")
                else:
                    reason = None
            return label + "：" + reason if reason else label

        def status_text(item):
            status = item.get("latest_status")
            if status is None:
                return "未查询"
            label = item.get("status_text")
            if not isinstance(label, str) or not label:
                label = "查询失败" if status == "error" else "已查询"
            if status != "error":
                return label
            reason = item.get("error_text")
            if not isinstance(reason, str) or not reason:
                code = item.get("error_code")
                reason = (
                    provider_balance.error_text(code)
                    if isinstance(code, str) and code
                    else provider_balance.error_text(None)
                )
            return label + "：" + reason

        def quota_text(item):
            windows = item.get("quota_windows")
            if not isinstance(windows, list):
                windows = provider_balance.derive_quota_windows(item.get("quota_pools"))
            lines = [_quota_window_line(window) for window in windows if isinstance(window, dict)]
            if lines:
                return "；".join(lines)
            return "无套餐额度" if item.get("latest_status") == "ok" else "—"

        rows = [
            [
                str(item.get("provider_name") or item.get("provider_id") or "—"),
                support_text(item),
                status_text(item),
                balance_text(item.get("balances")),
                quota_text(item),
                str(item.get("fetched_at") or "—"),
            ]
            for item in result.get("providers", [])
            if isinstance(item, dict)
        ]
        refresh = result.get("refresh") if isinstance(result.get("refresh"), dict) else {}
        title = "上游余额与额度"
        if refresh.get("attempted"):
            stale_ids = refresh.get("stale_provider_ids")
            count = len(stale_ids) if isinstance(stale_ids, list) else 0
            if refresh.get("ok"):
                title += "（已自动刷新 %d 个接入方）" % count
            else:
                reason = str(refresh.get("error") or "自动刷新失败")
                title += "（自动刷新失败：%s）" % reason
        blocks: list[dict] = []
        overview = result.get("overview") if isinstance(result.get("overview"), dict) else None
        if overview is not None:
            if overview.get("empty"):
                blocks.append(text_block(
                    prefix + "-provider-balances-overview",
                    "还没有接入方，先到接入方页登记后再查看上游余额摘要。",
                ))
            elif overview.get("no_queries"):
                blocks.append(text_block(
                    prefix + "-provider-balances-overview",
                    "还没有查询过上游余额；查询时会对缺失或超过 5 分钟的支持类接入方自动刷新。",
                ))
            else:
                counts_text = str(overview.get("counts_text") or "")
                if counts_text:
                    blocks.append(text_block(prefix + "-provider-balances-overview", counts_text))
                attention = overview.get("attention") if isinstance(overview.get("attention"), list) else []
                attention_total = overview.get("attention_total")
                if not isinstance(attention_total, int):
                    attention_total = len(attention)
                if attention:
                    shown = attention[:5]
                    reason_labels = provider_balance.ATTENTION_REASON_TEXT
                    attention_rows = [
                        [
                            str(item.get("provider_name") or item.get("provider_id") or "—"),
                            str(reason_labels.get(item.get("reason"), item.get("reason") or "—")),
                            str(item.get("text") or "—"),
                            str(item.get("fetched_at") or "—"),
                        ]
                        for item in shown
                        if isinstance(item, dict)
                    ]
                    blocks.append(table_block(
                        prefix + "-provider-balances-attentions",
                        "需关注（%d 项）" % attention_total,
                        ["接入方", "原因", "说明", "最近时间"],
                        attention_rows,
                    ))
                    hidden = attention_total - len(shown)
                    if hidden > 0:
                        blocks.append(text_block(
                            prefix + "-provider-balances-attention-more",
                            "另有 %d 项需关注" % hidden,
                        ))
                else:
                    blocks.append(text_block(prefix + "-provider-balances-no-attention", "暂无需关注"))
        blocks.append(table_block(
            prefix + "-provider-balances",
            title,
            ["接入方", "支持", "快照状态", "余额", "套餐额度", "查询时间"],
            rows,
        ))
        blocks.append(text_block(
            prefix + "-provider-balances-local-note",
            "以上为上游接入方账户余额与套餐额度，不是网关本地配额、平台积分账本或估算花费",
        ))
        return blocks, []
    if name == "query_provider_balances":
        from server.system import provider_balance

        def batch_result_text(item):
            status = item.get("status")
            if status == "ok":
                parts = []
                raw_balance = item.get("balance") if isinstance(item.get("balance"), dict) else {}
                balance_text = _balance_text(raw_balance.get("items"))
                if balance_text != "—":
                    parts.append(balance_text)
                raw_quota = item.get("quota") if isinstance(item.get("quota"), dict) else {}
                windows = item.get("quota_windows")
                if not isinstance(windows, list):
                    windows = provider_balance.derive_quota_windows(raw_quota.get("pools"))
                quota_lines = [_quota_window_line(window) for window in windows if isinstance(window, dict)]
                if quota_lines:
                    parts.append("；".join(quota_lines))
                if item.get("experimental"):
                    parts.append("实验性支持")
                return "；".join(parts) or "—"
            if status == "unsupported":
                reason = item.get("reason_text")
                if not isinstance(reason, str) or not reason:
                    reason = provider_balance.unsupported_reason_text(item.get("reason"))
                return str(reason) + "（没有调用上游）"
            text = item.get("error_text")
            if not isinstance(text, str) or not text:
                upstream_status = item.get("upstream_status")
                if upstream_status is None:
                    upstream_status = item.get("gateway_status")
                text = provider_balance.error_text(item.get("error"), upstream_status)
            return str(text)

        items = [item for item in result.get("results", []) if isinstance(item, dict)]
        queried_at = result.get("queried_at")
        rows = []
        for item in items[:MAX_TABLE_ROWS]:
            status = item.get("status")
            status_text = "成功" if status == "ok" else "不支持" if status == "unsupported" else "失败"
            fetched_at = item.get("fetched_at")
            row_time = fetched_at if isinstance(fetched_at, str) and fetched_at else queried_at
            rows.append(
                [
                    str(item.get("provider_name") or item.get("name") or item.get("provider_id") or "—"),
                    status_text,
                    batch_result_text(item),
                    str(row_time or "—"),
                ]
            )
        counts = result.get("summary") if isinstance(result.get("summary"), dict) else None
        if counts is None:
            counts = {"total": len(items), "ok": 0, "unsupported": 0, "error": 0}
            for item in items:
                key = "ok" if item.get("status") == "ok" else "unsupported" if item.get("status") == "unsupported" else "error"
                counts[key] += 1
        summary = "共 %d 项 · 成功 %d · 不支持 %d · 失败 %d" % (
            int(counts.get("total") or 0),
            int(counts.get("ok") or 0),
            int(counts.get("unsupported") or 0),
            int(counts.get("error") or 0),
        )
        title = "批量余额查询结果"
        if result.get("refresh") is True:
            title += "（强制刷新）"
        table = table_block(
            prefix + "-provider-balances",
            title,
            ["接入方", "状态", "结果或原因", "最近查询时间"],
            rows,
        )
        if len(items) > MAX_TABLE_ROWS:
            table["truncated"] = True
        return [text_block(prefix + "-provider-balances-summary", summary), table], []
    if name == "query_provider_balance":
        from server.system import provider_balance

        summary = [
            str(result.get("provider_name") or "—") + "（" + str(result.get("provider_id") or "—") + "）",
            "支持状态：" + provider_balance.support_label(result.get("support")),
        ]
        if result.get("experimental"):
            summary.append("实验性")
        summary.append("缓存结果" if result.get("cached") else "实时结果")
        if result.get("fetched_at"):
            summary.append("查询时间：" + str(result.get("fetched_at")))
        summary.append("已写入快照" if result.get("history_recorded") else "未写快照")
        blocks = [text_block(prefix + "-provider-balance", "；".join(summary))]
        if result.get("status") == "unsupported":
            reason = result.get("reason_text")
            if not isinstance(reason, str) or not reason:
                reason = provider_balance.unsupported_reason_text(result.get("unsupported_reason"))
            blocks.append(text_block(prefix + "-provider-balance-reason", "不支持：" + str(reason)))
            return blocks, []
        raw_balance = result.get("balance") if isinstance(result.get("balance"), dict) else {}
        balance_items = raw_balance.get("items") if isinstance(raw_balance.get("items"), list) else []
        balance_rows = []
        for item in balance_items:
            if not isinstance(item, dict):
                continue
            used = item.get("used")
            balance_rows.append(
                [
                    str(item.get("type") or "—"),
                    str(item.get("currency") or "—"),
                    _balance_text([item]),
                    "—" if used is None else str(used),
                ]
            )
        blocks.append(
            table_block(
                prefix + "-provider-balance-items",
                "余额项",
                ["类型", "币种", "剩余/总额", "已用"],
                balance_rows,
            )
        )
        raw_quota = result.get("quota") if isinstance(result.get("quota"), dict) else {}
        windows = result.get("quota_windows")
        if not isinstance(windows, list):
            windows = provider_balance.derive_quota_windows(raw_quota.get("pools"))
        windows = [window for window in windows if isinstance(window, dict)]
        if windows:
            quota_rows = []
            for window in windows:
                label = window.get("window_label")
                if not isinstance(label, str) or not label:
                    label = provider_balance.pool_window_label(window.get("window"))
                if window.get("unlimited"):
                    window_cell = label + " 不限"
                else:
                    remaining = window.get("remaining")
                    limit = window.get("limit")
                    if remaining is None and limit is None:
                        window_cell = label
                    else:
                        window_cell = (
                            label + " "
                            + str(remaining if remaining is not None else "—")
                            + "/"
                            + str(limit if limit is not None else "—")
                        )
                quota_rows.append(
                    [
                        window_cell,
                        str(window.get("state_text") or "未知"),
                        "已用 " + provider_balance.format_percent(window.get("used_percent")),
                        "剩余 " + provider_balance.format_percent(window.get("remaining_percent")),
                        str(window.get("reset_text") or "重置时间未知"),
                    ]
                )
            blocks.append(
                table_block(
                    prefix + "-provider-balance-quota",
                    "套餐额度窗口",
                    ["窗口", "状态", "已用", "剩余", "重置时间"],
                    quota_rows,
                )
            )
        else:
            blocks.append(text_block(prefix + "-provider-balance-quota-empty", "无套餐额度"))
        return blocks, []
    if name == "list_provider_balance_history":
        def history_balance_text(items):
            parts = []
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                currency = str(item.get("currency") or "")
                if item.get("unlimited"):
                    parts.append("不限 " + currency)
                    continue
                remaining = item.get("remaining")
                total = item.get("total")
                if remaining is None and total is None:
                    continue
                if total is None:
                    parts.append(str(remaining) + " " + currency)
                else:
                    parts.append(str(remaining if remaining is not None else "—") + "/" + str(total) + " " + currency)
            return "；".join(parts) or "—"

        def history_quota_text(pools):
            parts = []
            for pool in pools if isinstance(pools, list) else []:
                if not isinstance(pool, dict):
                    continue
                label = str(pool.get("id") or pool.get("window") or "额度")
                window = pool.get("window")
                if window and str(window) != label:
                    label += "(" + str(window) + ")"
                if pool.get("unlimited"):
                    parts.append(label + " 不限")
                    continue
                pieces = []
                if pool.get("used") is not None:
                    pieces.append("已用" + str(pool.get("used")))
                if pool.get("remaining") is not None:
                    pieces.append("剩余" + str(pool.get("remaining")))
                if pool.get("limit") is not None:
                    pieces.append("上限" + str(pool.get("limit")))
                if not pieces:
                    continue
                parts.append(label + " " + "/".join(pieces) + str(pool.get("unit") or ""))
            return "；".join(parts) or "—"

        snapshots = [item for item in result.get("snapshots") or [] if isinstance(item, dict)]
        ok_count = sum(1 for item in snapshots if item.get("status") == "ok")
        error_count = len(snapshots) - ok_count
        retention = result.get("retention") if isinstance(result.get("retention"), dict) else {}
        summary = (
            "接入方 %s 最近 %s 余额历史（%s ~ %s）：成功 %d 条，失败 %d 条；保留 %s 天，每接入方最多 %s 条。"
            % (
                result.get("provider_id") or "—",
                result.get("range") or "—",
                result.get("from") or "—",
                result.get("to") or "—",
                ok_count,
                error_count,
                retention.get("days", "—"),
                retention.get("max_per_provider", "—"),
            )
        )
        if result.get("truncated"):
            summary += "结果已截断，仅包含最近的部分快照。"
        snapshot_rows = []
        for item in snapshots:
            fetched_at = str(item.get("fetched_at") or "—")
            if item.get("status") == "ok":
                balance = item.get("balance") if isinstance(item.get("balance"), dict) else {}
                quota = item.get("quota") if isinstance(item.get("quota"), dict) else {}
                snapshot_rows.append(
                    [
                        fetched_at,
                        "成功",
                        history_balance_text(balance.get("items")),
                        history_quota_text(quota.get("pools")),
                        "—",
                    ]
                )
            else:
                snapshot_rows.append(
                    [fetched_at, "失败", "—", "—", str(item.get("error_code") or "—")]
                )
        blocks = [
            text_block(prefix + "-provider-balance-history-summary", summary),
            table_block(
                prefix + "-provider-balance-history-snapshots",
                "余额历史快照",
                ["抓取时间", "状态", "余额", "套餐额度", "错误"],
                snapshot_rows,
            ),
        ]
        trend = result.get("trend") if isinstance(result.get("trend"), dict) else {}
        balance_rows = []
        for series in trend.get("balance_series") or []:
            if not isinstance(series, dict):
                continue
            label = "%s %s" % (series.get("currency") or "—", series.get("type") or "—")
            for point in series.get("points") or []:
                if not isinstance(point, dict):
                    continue
                balance_rows.append(
                    [
                        label,
                        str(point.get("fetched_at") or "—"),
                        str(point.get("remaining") if point.get("remaining") is not None else "—"),
                        str(point.get("total") if point.get("total") is not None else "—"),
                    ]
                )
        quota_rows = []
        for series in trend.get("quota_series") or []:
            if not isinstance(series, dict):
                continue
            label = str(series.get("pool_id") or "—")
            window = series.get("window")
            if window:
                label += "(" + str(window) + ")"
            unit = str(series.get("unit") or "")
            for point in series.get("points") or []:
                if not isinstance(point, dict):
                    continue
                quota_rows.append(
                    [
                        label,
                        str(point.get("fetched_at") or "—"),
                        str(point.get("used") if point.get("used") is not None else "—"),
                        str(point.get("remaining") if point.get("remaining") is not None else "—"),
                        str(point.get("limit") if point.get("limit") is not None else "—") + unit,
                    ]
                )
        if balance_rows:
            blocks.append(
                table_block(
                    prefix + "-provider-balance-history-balance-trend",
                    "余额趋势",
                    ["序列", "时间", "剩余", "总额"],
                    balance_rows,
                )
            )
        if quota_rows:
            blocks.append(
                table_block(
                    prefix + "-provider-balance-history-quota-trend",
                    "套餐额度趋势",
                    ["序列", "时间", "已用", "剩余", "上限"],
                    quota_rows,
                )
            )
        return blocks, []
    if name == "list_model_groups":
        rows = []
        for item in result.get("model_groups", []):
            if not isinstance(item, dict):
                continue
            visible = "全部" if item.get("visibility_mode") != "selected" else (
                "指定组织：" + "、".join(str(org) for org in (item.get("visible_orgs") or [])) or "指定组织：—"
            )
            rows.append(
                [
                    str(item.get("id") or "—"),
                    str(item.get("display_name") or "—"),
                    "已发布" if item.get("published") else "未发布",
                    visible,
                    str(item.get("sort_strategy") or "priority"),
                    str(item.get("endpoint_count") or 0),
                ]
            )
        return [
            table_block(
                prefix + "-model-groups",
                "模型组",
                ["模型组", "展示名", "发布", "可见范围", "排序策略", "接入点数"],
                rows,
            )
        ], []
    if name == "onboarding_mail_settings":
        rows = [
            ["启用系统邮件", "是" if result.get("enabled") else "否"],
            ["SMTP 主机", str(result.get("host") or "—")],
            ["端口", str(result.get("port") if result.get("port") is not None else "—")],
            ["加密方式", str(result.get("security") or "—")],
            ["账号名", str(result.get("username") or "—")],
            [
                "发件人",
                (str(result.get("from_name") or "") + (" <" + str(result.get("from_address")) + ">" if result.get("from_address") else "")).strip()
                or "—",
            ],
            ["回复邮箱", str(result.get("reply_to") or "—")],
            ["支持邮箱", str(result.get("support_email") or "—")],
            ["站点名称", str(result.get("site_name") or "—")],
            ["访问地址", str(result.get("public_base_url") or "—")],
            ["授权码已配置", "是" if result.get("password_configured") else "否"],
            ["授权码设置时间", str(result.get("password_set_at") or "—")],
            ["系统邮件密钥可用", "是" if result.get("secret_key_available") else "否"],
            ["更新人", str(result.get("updated_by") or "—")],
            ["更新时间", str(result.get("updated_at") or "—")],
        ]
        return [table_block(prefix + "-mail-settings", "入驻系统邮件配置", ["配置项", "值"], rows)], []
    if name == "list_onboarding_templates":
        if isinstance(result.get("templates"), list):
            rows = [
                [
                    str(item.get("template_key") or "—"),
                    str(item.get("subject") or "—"),
                    "v" + str(item.get("version") if item.get("version") is not None else "—"),
                    str(item.get("updated_by") or "—"),
                    str(item.get("updated_at") or "—"),
                    str(item.get("html_length") if item.get("html_length") is not None else "—"),
                    str(item.get("text_length") if item.get("text_length") is not None else "—"),
                ]
                for item in result.get("templates", [])[:MAX_TABLE_ROWS]
                if isinstance(item, dict)
            ]
            return [
                table_block(
                    prefix + "-onboarding-templates",
                    "入驻邮件模板",
                    ["模板键", "主题", "版本", "更新人", "更新时间", "HTML 字数", "纯文字数"],
                    rows,
                )
            ], []
        rows = [
            [
                str(result.get("template_key") or "—"),
                str(result.get("subject") or "—"),
                "v" + str(result.get("version") if result.get("version") is not None else "—"),
                str(len(result.get("html_body") or "")),
                str(len(result.get("text_body") or "")),
                str(result.get("updated_by") or "—"),
                str(result.get("updated_at") or "—"),
            ]
        ]
        return [
            table_block(
                prefix + "-onboarding-template",
                "入驻邮件模板内容",
                ["模板键", "主题", "版本", "HTML 字数", "纯文字数", "更新人", "更新时间"],
                rows,
            )
        ], []
    if name == "onboarding_policy":
        validation = result.get("validation") if isinstance(result.get("validation"), dict) else {}
        warnings = result.get("public_domain_warnings") if isinstance(result.get("public_domain_warnings"), list) else []
        field_keys = validation.get("fields") if isinstance(validation.get("fields"), dict) else {}
        rows = [
            ["自助注册", "开启" if result.get("self_registration_enabled") else "关闭"],
            ["允许邮箱域名", "、".join(str(item) for item in (result.get("allowed_email_domains") or [])) or "—"],
            ["默认账号类型", str(result.get("default_account_kind") or "—")],
            ["默认全局角色", str(result.get("default_role") or "—")],
            ["默认组织", str(result.get("default_organization_id") or "—")],
            ["默认组织角色", str(result.get("default_org_role") or "—")],
            ["默认团队", str(result.get("default_team_id") or "—")],
            ["默认团队角色", str(result.get("default_team_role") or "—")],
            ["默认项目", str(result.get("default_project_id") or "—")],
            ["默认模型", "、".join(str(item) for item in (result.get("default_models") or [])) or "—"],
            [
                "校验结果",
                "通过" if validation.get("valid") else ("未通过：" + ("、".join(str(key) for key in field_keys) or "见校验字段")),
            ],
            ["公共域名提醒", "；".join(str(item) for item in warnings) or "—"],
            ["更新人", str(result.get("updated_by") or "—")],
            ["更新时间", str(result.get("updated_at") or "—")],
        ]
        return [table_block(prefix + "-onboarding-policy", "入驻默认开通策略", ["配置项", "值"], rows)], []
    if name == "list_onboarding_deliveries":
        rows = [
            [
                str(item.get("created_at") or "—"),
                str(item.get("mail_type") or "—"),
                str(item.get("recipient_email") or "—"),
                (str(item.get("template_key") or "—") + (" v" + str(item.get("template_version")) if item.get("template_version") else "")),
                (str(item.get("related_kind") or "—") + (" / " + str(item.get("related_id")) if item.get("related_id") else "")),
                str(item.get("status") or "—"),
                str(item.get("attempts") if item.get("attempts") is not None else 0),
                str(item.get("next_attempt_at") if item.get("next_attempt_at") is not None else "—"),
                str(item.get("last_error") or "—"),
            ]
            for item in (result.get("deliveries") or [])[:MAX_TABLE_ROWS]
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-onboarding-deliveries",
                "入驻邮件投递记录",
                ["创建时间", "类型", "收件人", "模板/版本", "关联", "状态", "尝试", "下次重试", "最近错误"],
                rows,
            )
        ], []
    if name == "list_sso_providers":
        rows = [
            [
                str(item.get("provider_id") or "—"),
                str(item.get("display_name") or "—"),
                str(item.get("icon") or "—"),
            ]
            for item in (result.get("providers") or [])[:MAX_TABLE_ROWS]
            if isinstance(item, dict)
        ]
        return [table_block(prefix + "-sso-providers", "单点登录提供商", ["提供商", "显示名", "图标"], rows)], []
    if name == "list_sso_identities":
        rows = [
            [
                str(item.get("provider") or "—"),
                str(item.get("external_subject") or "—"),
                str(item.get("email_at_provider") or "—"),
                str(item.get("verified_at") or "—"),
                str(item.get("last_login_at") or "—"),
                str(item.get("created_at") or "—"),
            ]
            for item in (result.get("identities") or [])[:MAX_TABLE_ROWS]
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-sso-identities",
                "外部身份绑定",
                ["提供商", "外部主体", "提供商侧邮箱", "验证时间", "最近登录", "绑定时间"],
                rows,
            )
        ], []
    if name == "list_catalog_models":
        rows = [
            [
                str(item.get("id") or "—"),
                str(item.get("display_name") or "—"),
                str(item.get("status") or "—"),
                str(item.get("default_context_window") if item.get("default_context_window") is not None else "—"),
                str(item.get("default_max_output_tokens") if item.get("default_max_output_tokens") is not None else "—"),
                "—" if item.get("public_price") is None else str(item.get("public_price")),
                str(item.get("description") or "—"),
            ]
            for item in (result.get("models") or [])[:MAX_TABLE_ROWS]
            if isinstance(item, dict)
        ]
        blocks = [
            table_block(
                prefix + "-catalog-models",
                "对外模型目录",
                ["模型", "显示名", "状态", "上下文", "输出上限", "对外单价", "说明"],
                rows,
            )
        ]
        note = str(result.get("pricing_note") or "").strip()
        if note:
            blocks.append(text_block(prefix + "-catalog-note", note, "normal"))
        return blocks, []
    if name == "list_denied_requests":
        rows = [
            [
                str(item.get("ts") or "—"),
                str(item.get("request_id") or "—"),
                str(item.get("path") or "—"),
                str(item.get("status_code") if item.get("status_code") is not None else "—"),
                str(item.get("reason") or "—"),
                str(item.get("key_prefix") or "—"),
                str(item.get("source_ip") or "—"),
                str(item.get("client_id") or "—"),
                str(item.get("detail") or "—"),
                str(item.get("organization_id") or "—"),
            ]
            for item in (result.get("rejected") or [])[:MAX_TABLE_ROWS]
            if isinstance(item, dict)
        ]
        return [
            table_block(
                prefix + "-denied-requests",
                "被拒请求",
                ["时间", "请求编号", "路径", "状态码", "原因", "密钥前缀", "来源地址", "客户端", "明细", "组织"],
                rows,
            )
        ], []
    if name.startswith("propose_") and isinstance(result.get("form"), dict):
        return [form_block_from_spec(result, prefix + "-form")], []
    if name == "propose_change":
        return blocks_for_propose_change(result, prefix)
    if name == "schema_status":
        rows = [
            [
                store.get("store") or "",
                "齐" if store.get("compatible") else "不齐",
                store.get("last_migration_at") or "无记录",
                "、".join(store.get("missing") or []) or "—",
            ]
            for store in result.get("stores", [])
        ]
        return [table_block(prefix + "-schema", "库结构", ["库", "结构", "最近迁移", "缺的列"], rows)], []
    return [], [_bounded_diagnostic("没有为工具 %s 定义组件" % _label(name, 80))]


# ─── 自检 ────────────────────────────────────────────────────────────────────


def _selftest() -> int:
    failures: list[str] = []

    def check(label: str, condition: bool) -> None:
        if not condition:
            failures.append(label)

    kept, diagnostics = sanitize_components(
        [
            {"id": "a", "component": "Text", "text": "你好"},
            {"id": "b", "component": "Script", "src": "evil()"},
            {"id": "c", "component": "Table", "columns": ["x"], "rows": [["1"]], "onClick": "x"},
        ]
    )
    check("未知组件被丢弃", [item["component"] for item in kept] == ["Text", "Table"])
    check("越界属性被丢弃", "onClick" not in kept[1])
    check("诊断记下了两次拦截", len(diagnostics) == 2)

    many_rows = [[str(i)] for i in range(MAX_TABLE_ROWS + 5)]
    kept, _ = sanitize_components([{"id": "t", "component": "Table", "columns": ["x"], "rows": many_rows}])
    check("表格行数被截断", len(kept[0]["rows"]) == MAX_TABLE_ROWS and kept[0].get("truncated") is True)

    many_series = [{"label": str(i), "value": i} for i in range(MAX_SERIES + 3)]
    kept, _ = sanitize_components([{"id": "b", "component": "BarChart", "series": many_series}])
    check("条形根数被截断", len(kept[0]["series"]) == MAX_SERIES)

    check("动作只认计划两类", validate_action_name("plan_endpoint_upsert") and not validate_action_name("apply_now"))

    blocks, _ = blocks_for_tool(
        "list_keys",
        {"ok": True, "keys": [{"key_prefix": "agw-t1-abc", "subject_id": "s", "org_id": "o", "status_text": "启用中"}]},
        "p",
    )
    check("密钥表格不含哈希", "hash" not in str(blocks).lower())
    blocks, _ = blocks_for_tool(
        "usage_summary",
        {"ok": True, "window_hours": 24, "buckets": [{"label": "org-a", "calls": 3, "tokens_in": 1, "tokens_out": 2}]},
        "p",
    )
    check(
        "用量给图表加表格",
        [item["component"] for item in blocks] == ["BarChart", "Table", "Text"]
        and "本地" in str(blocks[-1].get("text") or ""),
    )
    blocks, _ = blocks_for_tool("propose_change", {"ok": True, "kind": "endpoint", "prefill": {"provider_id": "deepseek"}}, "p")
    check("表单带动作与预填", blocks[0]["component"] == "Form" and blocks[0]["action"] == "plan_endpoint_upsert" and any(f.get("value") == "deepseek" for f in blocks[0]["fields"]))
    blocks, _ = blocks_for_tool("schema_status", {"ok": False, "error": "网关不可达"}, "p")
    check("工具失败给一段话", blocks[0]["component"] == "Text" and blocks[0]["tone"] == "warn")
    blocks, _ = blocks_for_tool(
        "provider_model_diff",
        {
            "ok": True,
            "remote_count": 2,
            "existing_count": 1,
            "new_count": 1,
            "local_only_count": 1,
            "new_models": [
                {
                    "id": "m-new",
                    "client": "m-new",
                    "upstream": "m-new",
                    "selectable": True,
                    "lines": [{"native_format": "openai_chat"}],
                }
            ],
            "local_only_models": [{"model_name": "old", "upstream_model": "old-up", "endpoint_ids": ["ep-old"]}],
        },
        "p",
    )
    check(
        "模型同步差异给摘要、新增表与仅本地表",
        [item["component"] for item in blocks] == ["Text", "Table", "Table"]
        and blocks[0]["text"].startswith("上游返回 2 个模型：已登记 1 个，可新增 1 个，仅本地有 1 个")
        and blocks[1]["rows"][0][0] == "m-new"
        and blocks[2]["rows"][0][0] == "old",
    )
    blocks, _ = blocks_for_tool(
        "routes_for_model",
        {
            "ok": True,
            "groups": [
                {
                    "model": "deepseek-v4-pro",
                    "endpoints": [
                        {"id": "ds-a", "priority": 40, "native_format": "anthropic_messages"},
                        {"id": "ds-b", "priority": 30, "native_format": "openai_chat"},
                    ],
                },
                {"model": "deepseek-flash", "endpoints": []},
            ],
        },
        "p",
    )
    check(
        "选路表按模型组出表、协议列有值",
        [item["title"] for item in blocks] == ["deepseek-v4-pro 的尝试顺序", "deepseek-flash 的尝试顺序"]
        and blocks[0]["rows"][0] == ["1", "ds-a", "40", "anthropic_messages"]
        and blocks[1]["rows"] == [],
    )
    blocks, _ = blocks_for_tool("routes_for_model", {"ok": True, "groups": []}, "p")
    check("没有模型组也给一张空表", len(blocks) == 1 and blocks[0]["rows"] == [])
    blocks, _ = blocks_for_tool(
        "list_official_price_drafts",
        {
            "ok": True,
            "drafts": [
                {
                    "draft_id": "deepseek-deepseek-flash",
                    "base_price": {"mode": "new", "entry_id": "deepseek-deepseek-flash"},
                    "rule": {"mode": "next_version", "entry_id": "deepseek-deepseek-flash-rule"},
                    "review_reasons": ["effective_from_missing"],
                    "unmodeled_terms": ["峰谷时段", "缓存写入"],
                    "source": {"label": "DeepSeek 官方定价页"},
                }
            ],
        },
        "p",
    )
    check(
        "官方草案给表格并标待核对项",
        len(blocks) == 1
        and blocks[0]["component"] == "Table"
        and blocks[0]["title"] == "官方计价草案"
        and blocks[0]["rows"][0][0] == "deepseek-deepseek-flash"
        and "effective_from_missing" in blocks[0]["rows"][0][3]
        and "未建模条款 2 条" in blocks[0]["rows"][0][3],
    )

    blocks, diag = blocks_for_tool(
        "list_quotas",
        {"ok": True, "policies": [{"scope_kind": "org", "scope_id": "org-a", "period": "month", "max_requests": 100, "limit_mode": "hard", "overage_action": "reject", "used_percent": 25}]},
        "p",
    )
    check(
        "配额工具给策略表",
        len(blocks) == 2
        and blocks[0]["title"] == "配额策略"
        and blocks[0]["rows"][0][1] == "org-a"
        and blocks[1]["component"] == "Text"
        and "本地配额" in str(blocks[1].get("text") or "")
        and not diag,
    )
    blocks, diag = blocks_for_tool(
        "list_alerts",
        {"ok": True, "rules": [{"id": "r1", "kind": "quota", "name": "配额", "enabled": True, "channel_ids": ["c1"]}], "events": [{"ts": "2026-12-24T00:00:00Z", "kind": "quota", "severity": "warn", "title": "接近上限", "status": "open"}]},
        "p",
    )
    check("告警工具给规则与事件表", len(blocks) == 2 and blocks[0]["title"] == "告警规则" and blocks[1]["rows"][0][3] == "接近上限" and not diag)
    blocks, diag = blocks_for_tool(
        "list_model_groups",
        {"ok": True, "model_groups": [{"id": "m-alpha", "display_name": "Alpha", "published": True, "visibility_mode": "selected", "visible_orgs": ["org-a"], "sort_strategy": "priority", "endpoint_count": 2}]},
        "p",
    )
    check("模型组工具给发布矩阵表", len(blocks) == 1 and blocks[0]["title"] == "模型组" and "org-a" in blocks[0]["rows"][0][3] and blocks[0]["rows"][0][5] == "2" and not diag)
    blocks, diag = blocks_for_tool(
        "tracking_status",
        {
            "ok": True,
            "pending": {"total": 2, "by_type": {"price": 2}},
            "latest_proposals": [
                {
                    "id": "tp_1", "provider_id": "deepseek", "change_type": "price",
                    "title": "DeepSeek 调价", "effective_from": "2027-01-01T00:00:00+08:00",
                    "source_url": "https://docs.example.com/pricing",
                }
            ],
            "last_run": {"run_id": "tr_1", "status": "completed", "changed_count": 1, "failed_count": 0},
            "failed_sources": [
                {"provider_id": "deepseek", "source_id": "pricing", "last_error": "timeout", "last_checked_at": "2026-12-20T00:00:00Z"}
            ],
        },
        "p",
    )
    check(
        "跟踪状态工具给摘要、待处理表与失败来源表",
        [item["component"] for item in blocks] == ["Text", "Table", "Table"]
        and "待处理提案 2 条" in blocks[0]["text"]
        and blocks[1]["rows"][0][0] == "tp_1"
        and blocks[2]["rows"][0][1] == "pricing"
        and not diag,
    )

    envelope = create_surface("s1", [{"id": "root", "component": "Column", "children": []}])
    check("信封带版本与目录", envelope["version"] == "1.0" and envelope["createSurface"]["catalogId"] == CATALOG_ID)

    if failures:
        print("A2UI 自检未通过：" + "；".join(failures))
        return 1
    print("A2UI 自检通过")
    return 0




# ─── 表单（propose_change）：只出规格，不写库 ─────────────────────────────────

FORM_FIELDS = {
    "endpoint": [
        {"name": "id", "label": "接入点编号", "placeholder": "ds-backup-1", "required": True},
        {"name": "provider_id", "label": "接入方编号", "placeholder": "deepseek", "required": True},
        {"name": "model_name", "label": "客户端模型名", "placeholder": "deepseek-v4-pro", "required": True},
        {"name": "native_format", "label": "协议面", "placeholder": "anthropic_messages", "required": True},
        {"name": "upstream_model", "label": "上游模型名", "placeholder": "deepseek-v4-pro", "required": True},
        {"name": "base_url", "label": "基础地址", "placeholder": "https://api.deepseek.com/anthropic", "required": True},
        {"name": "model_kind", "label": "模型类型（只支持 chat）", "placeholder": "chat", "value": "chat", "required": True},
        {"name": "priority", "label": "优先级（越大越先试）", "placeholder": "40", "required": True},
    ],
    "key": [
        {"name": "user_id", "label": "用户编号（个人 / 团队成员）", "placeholder": "u-1001", "required": False},
        {"name": "team_id", "label": "团队编号（团队成员 / 服务账号）", "placeholder": "tm-1001", "required": False},
        {"name": "organization_id", "label": "组织编号（个人 / Agent）", "placeholder": "org-int", "required": False},
        {"name": "agent_id", "label": "Agent 编号", "placeholder": "agent-1", "required": False},
        {"name": "project_id", "label": "所属项目（可选，须同团队）", "placeholder": "payment-gateway", "required": False},
        {"name": "application_id", "label": "默认应用（可选）", "placeholder": "payment-ui", "required": False},
        {"name": "tool_id", "label": "默认工具（可选）", "placeholder": "billing-bot", "required": False},
        {"name": "note", "label": "备注（可选）", "placeholder": "谁在用、干什么", "required": False},
        {"name": "expires_at", "label": "到期时间（可选）", "type": "datetime", "placeholder": "留空 = 永不过期", "required": False},
    ],
}


def form_block(component_id: str, kind: str, title: str, description: str, action: str, prefill: dict) -> dict:
    fields = [dict(field) for field in FORM_FIELDS.get(kind, [])]
    for field in fields:
        if field["name"] in prefill and prefill[field["name"]] is not None:
            field["value"] = str(prefill[field["name"]])
    return {
        "id": component_id,
        "component": "Form",
        "title": title,
        "description": description,
        "fields": fields,
        "submitLabel": "出变更计划",
        "action": action,
    }


def form_block_from_spec(result: dict, component_id: str) -> dict:
    """写操作工具返回的 form 规格 → 一张表单组件。字段的 type / options 交给渲染器。"""
    form = result.get("form") or {}
    return {
        "id": component_id,
        "component": "Form",
        "title": form.get("title") or "",
        "description": form.get("description") or "",
        "fields": form.get("fields") or [],
        "submitLabel": form.get("submitLabel") or "出变更计划",
        "action": form.get("action") or "",
        # 不显示在表单里、拼 ops 时必须带上的字段（单租户的租户就从这里来）
        "defaults": result.get("defaults") or {},
    }


def blocks_for_propose_change(result: dict, prefix: str) -> tuple[list[dict], list[str]]:
    """propose_change 的结果 → 一张表单。动作名与前端约定的两个一一对应。"""
    kind = str(result.get("kind") or "")
    prefill = result.get("prefill") or {}
    if kind == "endpoint":
        return [
            form_block(
                prefix + "-form",
                "endpoint",
                "新增 / 修改接入点",
                "填完点「出变更计划」：会打开预览确认框，看清 diff 与影响面再决定；这里不会直接写库。",
                "plan_endpoint_upsert",
                prefill,
            )
        ], []
    if kind == "key":
        return [
            form_block(
                prefix + "-form",
                "key",
                "签发虚拟密钥",
                "填完点「出变更计划」：先预览，确认后才签发；明文只在签发成功时显示一次。",
                "plan_key_create",
                prefill,
            )
        ], []
    return [], ["propose_change 的 kind 不认识：%r" % kind]


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法：python -m server.chat.a2ui --selftest")
