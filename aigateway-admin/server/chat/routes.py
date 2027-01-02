"""对话通道（规划 M12.1）：SSE 通道 + 模型调用 + 只读工具 + 会话。

四条边界（改之前先读）：
- **只读**：这一版的 agent 只能查，不能改。写路径仍然只有「人在界面上点确认」那一条。
- **模型调用默认非流式**（CHAT_LLM_STREAM=1 才流式）：官方文档里工具调用的样例全是非流式；真上游 2026-12-14
  换上 V4.1-Flash-1214 后，流式下每次只解析出一个工具调用、还会把调用标记漏进正文，非流式是并行调用、零泄漏。
- **标记不进面板**（保险）：上游把工具调用写成 DSML 标记漏进正文时（见 chat_dsml），服务端过闸拦下——能解析的代为执行，
  解析不出来要求模型用工具调用重发一次；面板上只看得见执行过的工具和一句人话。
- **不依赖网关**：模型的地址与密钥来自管理面自己的环境变量；网关停了对话照常能用，
  只有查网关状态那两个工具会如实报「不可达」。
- **密钥零暴露**：只在服务端用；不进日志、不进错误、不进 SSE。

线上协议：
- POST /api/chat {message, conversation_id?} -> text/event-stream
- GET  /api/chat/info -> 模型名、是否已配置、可用工具
- GET  /api/chat/conversation/{id} -> 取回历史

SSE 事件：text.delta / a2ui / tool.call / tool.result / error / done。
a2ui 事件的 data 是 A2UI 1.0 信封原文（见 chat_a2ui.py），前端原样交给渲染器。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from server.chat import a2ui as chat_a2ui
from server.chat import dsml as chat_dsml
from server.chat import logs as chat_logs
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.core.timeutil import normalize_rfc3339_utc, utc_now_iso

logger = logging.getLogger("agw.chat")
router = APIRouter()

# M12.10：配置类请求先出表单，不用文字逐项追问；明文密钥不进对话。
SYSTEM_PROMPT = (
    "你是 AiGateway 管理面的助手。只能通过提供的工具读取信息或生成待用户确认的表单；"
    "配置类请求（新建或修改接入方、接入点、组织、主体、归属字典、密钥、更换上游密钥、密钥轮换、价格与计价规则、订阅模板与订阅、订阅绑定、订阅账单、重载网关、统计时区设置、重试重建用量日汇总等）"
    "必须先调用对应的 propose_* 工具出一张可填写表单，不要用文字逐项追问。"
    "查花费、主要模型、账单金额与订阅分摊时优先调用 usage_summary / usage_events / list_subscription_costs，回答数字以工具返回为准。"
    "看已有接入方的上游模型清单有什么新增或仅本地有时用 provider_model_diff；它只读，不改线路。"
    "查上游接入方余额/套餐额度最新快照与摘要（含概览计数与关注项）用 list_provider_balances（查询最新快照并按规则刷新缺失或超过 5 分钟的支持类接入方），"
    "主动查询或刷新单个接入方余额用 query_provider_balance（单个查询/刷新），刷新时传 refresh=true；"
    "批量查询或刷新用 query_provider_balances（批量查询/刷新，支持 provider_ids 与 refresh=true）；"
    "查 7 / 30 / 90 天余额与额度历史趋势用 list_provider_balance_history（历史趋势）；回答余额、额度窗口、概览计数与关注项以工具返回为准。"
    "查网关本地配额用 list_quotas，查本地用量与估算花费用 usage_summary；平台积分账本余额到「积分包」页查看，不要用上游余额顶替，"
    "也不要把本地配额、估算花费或积分账本当作上游余额或套餐额度。"
    "list_quotas 的金额上限 max_amount_micros 是微美元整数，向用户展示时换算为美元文本（1 美元 = 1,000,000 微美元，最多 6 位小数；null 继承、0 禁止、-1 不限）。"
    "不要输出或索要密钥、密码、令牌明文；写操作只在人点确认后由网关执行。"
    "入驻邮件、邀请模板、自助注册与默认开通策略，组织邀请与团队邀请，以及 SSO 绑定与解绑不在对话中提供："
    "遇到这类写操作或配置变更请求时，不要调用工具、不尝试落库、不索要凭据，直接告诉用户到对应页面操作并给出入口——"
    "入驻配置到「账号入驻」页（/onboarding）；组织邀请到组织详情页「邀请成员」；团队邀请到团队详情页「邀请成员」；"
    "SSO 绑定或解绑到「安全设置」页（/security）的外部身份区，管理员也可在用户详情页查看或解绑。"
    "查询入驻状态、邀请记录或已有 SSO 绑定等只读问题按当前可用的只读工具处理。"
    "按归属类型与用户、团队、组织、项目、Agent、服务账号筛选密钥用 list_keys，回答以工具返回的归属类型、归属对象、状态与近况为准，可按返回的别名、备注与创建时间说明。"
    "遇到修改已签发密钥归属（用户/团队/组织/项目/Agent）的请求，不要调用任何写表单或工具，"
    "直接说明「密钥归属不可原地修改，要换归属需轮换重签」，并引导到密钥详情页「轮换」或先吊销再按新归属签发。"
)

# 会话与并发：键是服务端签发的编号；同一会话同时只允许一条流。
_conversations: dict[str, dict] = {}
_inflight: set[str] = set()
MAX_HISTORY = 20
MAX_TOOL_ROUNDS = 6
# 上游把工具调用写成了正文标记、又解析不出来时，带着这句话再问一轮（每轮对话最多提醒一次）。
NUDGE = "刚才的工具调用没有被识别成工具调用，没有执行。请直接用工具调用来完成，不要把调用写成文本。"
# 提醒过一次还漏，就不再耗轮次：给一句人话收尾，标记本身不往前端流。
LEAK_NOTE = "\n\n（模型把工具调用写成了文本，没能执行；请换个说法再试）"
# 工具结果都给了、模型却回了个空正文：要它直接给结论，每轮对话只催一次。
REASK = "请根据已经查到的结果，直接给出结论，不要再调用工具。"
# 收尾提示（随 text.delta 进入回答、历史与对话日志）：轮次到顶、空正文。
ROUND_LIMIT_NOTE = "（工具轮次已到上限，先给到这里）"
EMPTY_NOTE = "（模型没有返回内容，请换个说法再试）"
# 非 2xx 中文说明：状态码与错误码不变，只补 message。
ERROR_TEXT = {
    "conversation_busy": "上一条消息还在处理中，请稍候再试",
    "message_too_long": "消息太长了（最多 4000 字），请缩短后再发送",
    "empty_message": "请输入内容后再发送",
    "invalid_json": "请求格式不正确，请刷新页面后重试",
}


def _error_body(code: str) -> dict:
    return {"error": code, "message": ERROR_TEXT[code]}


def _env(name: str, default: str | None = None) -> str:
    return os.environ.get(name) or (default or "")


def _model() -> str:
    return _env("CHAT_LLM_MODEL", "deepseek-flash")


def _base_url() -> str:
    return _env("CHAT_LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")


def _api_key() -> str:
    return os.environ.get("CHAT_LLM_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or ""


def _trust_env() -> bool:
    """回环地址不走环境代理（开发机带 HTTP_PROXY 时回环会被送去代理），其它地址照常走。"""
    host = _base_url().split("//")[-1].split("/")[0]
    return not (host.startswith("127.0.0.1") or host.startswith("localhost") or host.startswith("[::1]"))


def _stream_enabled() -> bool:
    """默认非流式。官方文档里工具调用的样例全是非流式（stream 默认 false），真上游 2026-12-14 换上
    V4.1-Flash-1214 后流式下每次只解析出一个工具调用、还会把标记漏进正文；非流式是并行调用、
    实测 14 次全程零泄漏。要流式设 CHAT_LLM_STREAM=1。"""
    return os.environ.get("CHAT_LLM_STREAM", "").strip().lower() in ("1", "true", "yes", "on")


def _ttl() -> int:
    try:
        return max(60, int(_env("CHAT_CONVERSATION_TTL_SECONDS", "7200")))
    except ValueError:
        return 7200


def _session(request: Request) -> dict | None:
    # 与 main.py 同一套会话 cookie；这里单独取，避免循环导入。
    from server import main as admin_main

    return admin_main._session(request)


def _unauthorized() -> JSONResponse:
    from server import main as admin_main

    return admin_main._unauthorized()


def _role_of(ctx: dict | None) -> str | None:
    from server import main as admin_main

    return admin_main._role_of(ctx.get("account_id") if ctx else None)


def _allowed(role: str | None, action: str) -> bool:
    from server.auth.permissions import evaluate

    return evaluate(role, action).allowed


PROPOSAL_DECISION_TOOLS = ("propose_tracking_proposal_ignore", "propose_tracking_proposal_reject")


def _proposal_tool_action(args: dict | None) -> str:
    """跟踪提案忽略 / 驳回按提案类型动态判权：价格类 price.write，其余 config.write。"""
    proposal_id = str((args or {}).get("proposal_id") or "").strip()
    if not proposal_id:
        return "config.write"
    from server import main as admin_main
    from server.tracking import store as tracking_store
    from server.tracking import workflow as tracking_workflow

    try:
        detail = tracking_store.get_proposal(admin_main.ADMIN_DB, proposal_id)
    except Exception:  # noqa: BLE001
        detail = None
    if detail is None:
        return "config.write"
    return tracking_workflow.proposal_action(detail["proposal"])


def _tool_actions_for(name: str, args: dict | None = None) -> list[str]:
    from server.auth.permissions import WRITE_KIND_EXTRA_ACTIONS, tool_action

    if name == "list_sso_identities":
        account_id = str((args or {}).get("account_id") or "").strip() if isinstance(args, dict) else ""
        extra = ("account.read",) if account_id else ()
    elif name.startswith("propose_"):
        kind = name[len("propose_"):]
        extra = WRITE_KIND_EXTRA_ACTIONS.get(kind) or ()
    else:
        extra = ()
    primary = _tool_action_for(name, args)
    actions = [primary] if primary else []
    for action in extra:
        if action not in actions:
            actions.append(action)
    return actions


def _tool_action_for(name: str, args: dict | None = None) -> str | None:
    from server.auth.permissions import tool_action

    if name == "propose_change":
        kind = str((args or {}).get("kind") or "")
        return {"endpoint": "config.write", "key": "key.write"}.get(kind)
    if name in PROPOSAL_DECISION_TOOLS:
        return _proposal_tool_action(args)
    return tool_action(name)


def _tool_allowed(role: str | None, name: str, args: dict | None = None) -> bool:
    actions = _tool_actions_for(name, args)
    return bool(actions) and all(_allowed(role, action) for action in actions)


def _forbid(action: str) -> JSONResponse:
    return JSONResponse(
        {"error": "forbidden", "action": action, "message": "当前账号没有该操作权限。"},
        status_code=403,
    )


def _admin_db() -> str:
    from server import main as admin_main

    return getattr(admin_main, "ADMIN_DB", "") or ""


def _is_platform_admin(role: str | None) -> bool:
    return role == "platform_admin"


# ─── 会话 ────────────────────────────────────────────────────────────────────


def _expired(updated_at: float) -> bool:
    return time.time() - updated_at >= _ttl()


def _parse_log_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def _log_expired(last_ts: str | None) -> bool:
    """日志时间缺失或不可解析时按未过期处理，不阻塞续聊。"""
    last = _parse_log_ts(last_ts)
    return last is not None and _expired(last)


def _prune() -> None:
    for cid in [cid for cid, item in _conversations.items() if _expired(item["updated_at"])]:
        _conversations.pop(cid, None)


def _resolve_conversation(cid: str | None, account_id: str | None = None) -> tuple[str, dict, bool, bool]:
    """取会话，并回传本次是否因过期重置。

    account_id 为会话归属账号；None 表示不限制归属（平台超管查看 / 续聊）。
    内存会话与日志还原都校验归属，别的账号拿到会话编号也只能得到新会话。
    过期（内存会话按 updated_at，内存没有时按日志最后轮次 ts）不还原旧消息，
    按新会话编号与空上下文创建并标记本次为过期重置；日志时间缺失或不可解析按未过期还原。
    """
    _prune()
    if cid and cid in _conversations:
        item = _conversations[cid]
        if account_id is None or item.get("account_id") == account_id:
            return cid, item, False, False
    reset = False
    if cid:
        restored = chat_logs.conversation_history(
            _admin_db(), cid, max_messages=MAX_HISTORY, account_id=account_id
        )
        if restored["messages"]:
            if not _log_expired(restored["last_ts"]):
                item = {
                    "messages": restored["messages"],
                    "updated_at": time.time(),
                    "account_id": account_id,
                    "truncated": restored["truncated"],
                }
                _conversations[cid] = item
                return cid, item, False, False
            reset = True
    new_id = "conv_" + uuid.uuid4().hex[:16]
    item = {"messages": [], "updated_at": time.time(), "account_id": account_id, "truncated": False}
    _conversations[new_id] = item
    return new_id, item, bool(cid), reset


def _conversation(cid: str | None, account_id: str | None = None) -> tuple[str, dict, bool]:
    """取会话；内存没有时尝试从对话日志还原（重启后续聊）。没有就新建。"""
    cid, item, fresh, _reset = _resolve_conversation(cid, account_id)
    return cid, item, fresh


def _history_for_model(messages: list[dict]) -> list[dict]:
    return messages[-MAX_HISTORY:]


def _remember_turn(conversation: dict, message: str, answer: str) -> None:
    """把本轮写进会话内存历史（规则同正常轮次）：取消收尾补写时不能让刷新丢掉半截回答。"""
    updated = conversation["messages"] + [{"role": "user", "content": message}]
    if answer:
        updated.append({"role": "assistant", "content": answer})
    if len(updated) > MAX_HISTORY:
        conversation["truncated"] = True
    conversation["messages"] = updated[-MAX_HISTORY:]
    conversation["updated_at"] = time.time()


def tool_propose_change(args: dict) -> dict:
    """只出一张预填表单的规格；不写库、不预览——预览由人在界面上点开。"""
    kind = str(args.get("kind") or "").strip()
    if kind not in ("endpoint", "key"):
        return {"ok": False, "error": "kind 只能是 endpoint 或 key"}
    allowed = (
        "id",
        "provider_id",
        "model_name",
        "native_format",
        "upstream_model",
        "base_url",
        "priority",
        "user_id",
        "team_id",
        "organization_id",
        "agent_id",
        "service_account",
        "project_id",
        "application_id",
        "tool_id",
        "note",
    )
    prefill = {key: args[key] for key in allowed if args.get(key)}
    return {"ok": True, "kind": kind, "prefill": prefill}


# ─── 工具（M12.2：声明表在 chat_tools） ────────────────────────────────────


def _tool_schemas(role: str | None = None) -> list:
    """模型侧工具清单：按当前身份动作过滤；写类仍是「只出表单」。"""
    from server.auth.permissions import (
        READ_TOOL_ACTIONS,
        WRITE_KIND_ACTIONS,
        audit_filter_for,
    )

    full_audit = audit_filter_for(role) is None
    read_schemas = []
    for item in chat_tools.tool_schemas():
        name = item["function"]["name"]
        if not _allowed(role, READ_TOOL_ACTIONS.get(name, "")):
            continue
        # 完整账号审计事件只对完整审计角色开放（运维 / 成本管理员是部分审计）
        if name == "list_auth_events" and not full_audit:
            continue
        read_schemas.append(item)
    write_schemas = []
    for item in chat_write.tool_schemas():
        name = item["function"]["name"]
        kind = name[len("propose_"):] if name.startswith("propose_") else ""
        if "propose_" + kind in PROPOSAL_DECISION_TOOLS:
            if _allowed(role, "config.write") or _allowed(role, "price.write"):
                write_schemas.append(item)
            continue
        action = WRITE_KIND_ACTIONS.get(kind)
        if action and _allowed(role, action):
            from server.auth.permissions import WRITE_KIND_EXTRA_ACTIONS

            if all(_allowed(role, extra) for extra in WRITE_KIND_EXTRA_ACTIONS.get(kind, ())):
                write_schemas.append(item)
    propose_change = {
        "type": "function",
        "function": {
            "name": "propose_change",
            "description": "需要用户填写或修改配置时，出一张预填表单（新增接入点、签发密钥）。只出表单，不会写库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["endpoint", "key"], "description": "endpoint = 接入点；key = 签发密钥"},
                    "id": {"type": "string", "description": "接入点编号（kind=endpoint 时可预填）"},
                    "provider_id": {"type": "string"},
                    "model_name": {"type": "string"},
                    "native_format": {"type": "string"},
                    "upstream_model": {"type": "string"},
                    "base_url": {"type": "string"},
                    "priority": {"type": "integer"},
                    "user_id": {"type": "string", "description": "用户编号（kind=key 时个人 / 团队成员）"},
                    "team_id": {"type": "string", "description": "团队编号（团队成员 / 服务账号）"},
                    "organization_id": {"type": "string", "description": "组织编号（个人 / Agent）"},
                    "agent_id": {"type": "string", "description": "Agent 编号"},
                    "service_account": {"type": "boolean", "description": "团队服务账号"},
                    "project_id": {"type": "string"},
                    "application_id": {"type": "string", "description": "默认应用（可选，字典表齐全时校验存在且启用）"},
                    "tool_id": {"type": "string", "description": "默认工具（可选，字典表齐全时校验存在且启用）"},
                    "note": {"type": "string"},
                },
                "required": ["kind"],
            },
        },
    }
    if _allowed(role, "config.write") or _allowed(role, "key.write"):
        return read_schemas + write_schemas + [propose_change]
    return read_schemas + write_schemas


TOOLS = dict(chat_tools.handlers())
TOOLS.update(chat_write.handlers())
TOOLS["propose_change"] = tool_propose_change


def run_tool(
    name: str,
    args: dict,
    role: str | None = None,
    account_id: str | None = None,
    ctx: dict | None = None,
) -> dict:
    if name not in TOOLS:
        return {"ok": False, "error": "没有这个工具：" + str(name)}
    if role is not None and not _tool_allowed(role, name, args or {}):
        return {"ok": False, "error": "当前账号没有该工具权限"}
    if name == "propose_change":
        return tool_propose_change(args or {})
    writer = chat_write.handlers().get(name)
    if writer is not None:
        return writer(args or {})
    if ctx is None and (account_id is not None or role is not None):
        ctx = {"account_id": account_id, "role": role}
    return chat_tools.dispatch(name, args or {}, role, ctx=ctx)


# ─── SSE ────────────────────────────────────────────────────────────────────


def _sse(event: str, data: dict) -> str:
    return "event: " + event + "\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def _emit_text(turn: dict, text: str) -> str:
    """发一段 text.delta 前先累计到本轮回答：面板显示什么，取消/中断后日志和会话就存什么。"""
    if text:
        turn["answer"] = (turn.get("answer") or "") + text
    return _sse("text.delta", {"text": text})


def _error_message(status: int) -> tuple[str, str]:
    if status in (401, 403):
        return "model_unauthorized", "模型拒绝了访问（检查模型密钥配置），请稍后再试"
    if status == 429:
        return "model_rate_limited", "模型那边限流了，稍后再试"
    if status >= 500:
        return "model_failed", "模型服务出错了（HTTP %d），稍后再试" % status
    return "model_failed", "模型请求未被接受（HTTP %d），请稍后再试" % status


async def _ask_model(messages: list[dict], allow_tools: bool = True, role: str | None = None):
    """向上游要一次回答（默认非流式，CHAT_LLM_STREAM=1 才流式）；产出 (kind, payload)。

    kind = "text" -> 文本（流式是增量）；kind = "reasoning" -> 思考内容（思考模式才有，不展示）；
    kind = "tool_calls" -> 累计好的工具调用；kind = "leak" -> 漏进正文的 DSML 标记（见 chat_dsml，不进 text）；
    kind = "finish" -> 不正常的结束原因（长度到顶、内容审查等）；
    kind = "done" -> 上游结束；kind = "error" -> (code, message)。
    """
    key = _api_key()
    if not key:
        yield "error", ("model_not_configured", "对话通道未配置模型密钥（请管理员配置后重启）")
        return
    stream = _stream_enabled()
    body = {"model": _model(), "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages}
    if stream:
        body["stream"] = True
    if allow_tools:
        body["tools"] = _tool_schemas(role)
        body["tool_choice"] = "auto"
    url = _base_url() + "/chat/completions"
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    timeout = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)
    calls: dict[int, dict] = {}
    gate = chat_dsml.TextGate()
    finish: str | None = None
    saw_data = False
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=_trust_env()) as client:
            if not stream:
                resp = await client.post(url, json=body, headers=headers)
                if resp.status_code >= 400:
                    code, message = _error_message(resp.status_code)
                    yield "error", (code, message)
                    return
                try:
                    payload = resp.json()
                except ValueError:
                    yield "error", ("model_failed", "模型返回的内容无法解析，稍后再试")
                    return
                for choice in payload.get("choices") or []:
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
                    message = choice.get("message") or {}
                    reasoning = message.get("reasoning_content")
                    if reasoning:
                        yield "reasoning", reasoning
                    text = message.get("content")
                    if text:
                        released = gate.feed(text)
                        if released:
                            yield "text", released
                    for index, call in enumerate(message.get("tool_calls") or []):
                        function = call.get("function") or {}
                        calls[index] = {
                            "id": call.get("id") or "",
                            "name": function.get("name") or "",
                            "arguments": function.get("arguments") or "",
                        }
            else:
                async with client.stream("POST", url, json=body, headers=headers) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        code, message = _error_message(resp.status_code)
                        yield "error", (code, message)
                        return
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        saw_data = True
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload)
                        except ValueError:
                            continue
                        for choice in chunk.get("choices") or []:
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
                            delta = choice.get("delta") or {}
                            reasoning = delta.get("reasoning_content")
                            if reasoning:
                                yield "reasoning", reasoning
                            text = delta.get("content")
                            if text:
                                # 正文过闸：可能是 DSML 标记开头的那一截先扣着，关闸后的文字不进正文
                                released = gate.feed(text)
                                if released:
                                    yield "text", released
                            for index, call in enumerate(delta.get("tool_calls") or []):
                                slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                                if call.get("id"):
                                    slot["id"] = call["id"]
                                function = call.get("function") or {}
                                if function.get("name"):
                                    slot["name"] = function["name"]
                                if function.get("arguments"):
                                    slot["arguments"] += function["arguments"]
        if stream and not saw_data:
            # 流式下上游返回的不是 SSE（例如整页 HTML 或普通 JSON），按无法解析收尾
            yield "error", ("model_failed", "模型返回的内容无法解析，稍后再试")
            return
        # 回答结束：扣着的尾巴放行；闸下来的那段单独交出去，由 _reply 决定是代为解析还是要求重发
        tail = gate.close()
        if tail:
            yield "text", tail
        if gate.shut:
            yield "leak", gate.leaked
        # 结束原因不是正常收尾（长度到顶、内容审查等）就记下来，别让空回答、半截回答悄无声息
        if finish and finish not in ("stop", "tool_calls"):
            yield "finish", finish
        if calls:
            yield "tool_calls", [calls[index] for index in sorted(calls)]
        yield "done", None
    except httpx.TimeoutException:
        yield "error", ("model_timeout", "模型超时了（60 秒没回完），可以重发")
    except httpx.HTTPError:
        yield "error", ("model_unreachable", "模型不可达（检查模型地址配置与网络）")


def _parse_args(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    # 上游把 DSML 的 <parameter name="arguments"> 原样包了一层：{"arguments": "{…}"}（2026-12-14 实测），
    # 不拆开的话工具按参数名取值全是空、过滤条件形同虚设。只有这一个键、且值能解析成对象时才拆。
    inner = value.get("arguments")
    if len(value) == 1 and isinstance(inner, str):
        try:
            unwrapped = json.loads(inner)
        except ValueError:
            return value
        if isinstance(unwrapped, dict):
            return unwrapped
    return value


async def _reply(
    message: str,
    conversation: dict,
    role: str | None = None,
    turn: dict | None = None,
    reset: bool = False,
    account_id: str | None = None,
):
    """一轮对话：模型 → 工具 → 模型……最多 MAX_TOOL_ROUNDS 轮。产出 SSE 文本。"""
    history = _history_for_model(conversation["messages"])
    working = history + [{"role": "user", "content": message}]
    surface_id = "s_" + uuid.uuid4().hex[:10]
    surface_started = False
    if turn is None:
        turn = {"tool_calls": [], "diagnostics": [], "answer": "", "status": "ok", "error": None}
    diagnostics: list[str] = turn["diagnostics"]
    final_text: list[str] = []
    nudged = False
    reasked = False

    for round_index in range(MAX_TOOL_ROUNDS + 1):
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[dict] = []
        leaked = ""
        # 最后一轮不给工具：逼它把已经查到的东西答出来，而不是又调一轮撞上限
        async for kind, payload in _ask_model(working, allow_tools=round_index < MAX_TOOL_ROUNDS, role=role):
            if kind == "text":
                text_parts.append(payload)
                final_text.append(payload)
                yield _emit_text(turn, payload)
            elif kind == "reasoning":
                # 思考内容不展示、不落历史，但要原样带回下一轮（见下面的 assistant 消息）。
                reasoning_parts.append(payload)
            elif kind == "tool_calls":
                tool_calls = payload
            elif kind == "leak":
                leaked = payload
            elif kind == "finish":
                diagnostics.append("上游结束原因：%s" % payload)
            elif kind == "error":
                code, text = payload
                turn["status"] = "error"
                turn["error"] = code + ": " + text
                yield _sse("error", {"code": code, "message": text})
                yield _done_event(conversation, reset)
                return
        if not tool_calls and leaked:
            parsed = chat_dsml.parse_dsml_calls(leaked)
            if parsed:
                # 上游没把标记解析成 tool_calls，这里代劳：对模型来说这一轮就是一次正常的工具调用
                diagnostics.append("上游把 %d 个工具调用写成了正文标记，已代为解析" % len(parsed))
                tool_calls = parsed
        if not tool_calls:
            if leaked and not nudged and round_index + 1 < MAX_TOOL_ROUNDS:
                # 解析不出来：去掉标记后的开场白记成它的回复，要求它用工具调用重发一次；下一轮还能带工具
                nudged = True
                diagnostics.append("上游把工具调用写成了正文标记且解析失败，已要求重发")
                working.append({"role": "assistant", "content": "".join(text_parts).strip() or "（这一轮没有正文）"})
                working.append({"role": "user", "content": NUDGE})
                continue
            if leaked:
                final_text.append(LEAK_NOTE)
                yield _emit_text(turn, LEAK_NOTE)
                diagnostics.append("上游把工具调用写成了正文标记，已拦下")
                break
            if not "".join(text_parts).strip():
                if (
                    not reasked
                    and working
                    and working[-1].get("role") == "tool"
                    and round_index + 1 <= MAX_TOOL_ROUNDS
                ):
                    # 工具结果都给了却回了个空正文：直接接在工具结果后面要它给结论（不塞空的 assistant 消息）
                    reasked = True
                    diagnostics.append("上游回了空正文，已要求直接给结论")
                    working.append({"role": "user", "content": REASK})
                    continue
                # 催过一次仍为空，或没有工具轮次直接为空：给一句收尾，不静默留白
                final_text.append(EMPTY_NOTE)
                yield _emit_text(turn, EMPTY_NOTE)
                diagnostics.append("上游回了空正文，已给出收尾提示")
                break
            break
        if round_index >= MAX_TOOL_ROUNDS:
            # 兜底：理论上这一轮已经不给工具了；模型仍要调就不再执行，直接收尾
            final_text.append(ROUND_LIMIT_NOTE)
            yield _emit_text(turn, ROUND_LIMIT_NOTE)
            break

        assistant_turn = {
            "role": "assistant",
            "content": "".join(text_parts),
            "tool_calls": [
                {
                    "id": call["id"] or ("call_" + str(index)),
                    "type": "function",
                    "function": {"name": call["name"], "arguments": call["arguments"] or "{}"},
                }
                for index, call in enumerate(tool_calls)
            ],
        }
        # 思考模式的上游要求：带工具调用的 assistant 消息必须把 reasoning_content 原样带回，
        # 否则下一轮直接 400（实测 DeepSeek：The reasoning_content ... must be passed back）。
        # 没有思考内容的模型不塞这个字段，免得别的上游不认。
        reasoning = "".join(reasoning_parts)
        if reasoning:
            assistant_turn["reasoning_content"] = reasoning
        working.append(assistant_turn)
        for index, call in enumerate(tool_calls):
            name = call.get("name") or ""
            args = _parse_args(call.get("arguments") or "")
            yield _sse("tool.call", {"name": name, "args": args})
            if _tool_allowed(role, name, args):
                result = await asyncio.to_thread(run_tool, name, args, role, account_id)
            else:
                result = {"ok": False, "error": "当前账号没有该工具权限"}
            turn["tool_calls"].append(
                {
                    "name": name,
                    "args": args,
                    "ok": bool(result.get("ok")),
                    "result": result,
                }
            )
            yield _sse("tool.result", {"name": name, "ok": bool(result.get("ok"))})
            blocks, notes = chat_a2ui.blocks_for_tool(name, result, "t%d" % index)
            blocks, clean_diagnostics = chat_a2ui.sanitize_components(blocks)
            for item in notes + clean_diagnostics:
                if item not in diagnostics:
                    diagnostics.append(item)
            if blocks:
                components = [{"id": "root", "component": "Column", "children": [block["id"] for block in blocks]}] + blocks
                if not surface_started:
                    surface_started = True
                    yield _sse("a2ui", chat_a2ui.create_surface(surface_id, components))
                else:
                    yield _sse("a2ui", chat_a2ui.update_components(surface_id, components))
                yield _sse("a2ui", chat_a2ui.update_data_model(surface_id, {"blocks": {block["id"]: block for block in blocks}}))
            working.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"] or ("call_" + str(index)),
                    "content": json.dumps(result, ensure_ascii=False)[:4000],
                }
            )

    answer = "".join(final_text).strip()
    turn["answer"] = answer
    saved = history + [{"role": "user", "content": message}, {"role": "assistant", "content": answer}]
    if len(saved) > MAX_HISTORY:
        conversation["truncated"] = True
    conversation["messages"] = saved[-MAX_HISTORY:]
    conversation["updated_at"] = time.time()
    turn["history_written"] = True
    yield _done_event(conversation, reset, diagnostics)


def _current_id(conversation: dict) -> str:
    for cid, item in _conversations.items():
        if item is conversation:
            return cid
    return ""


def _done_event(conversation: dict, reset: bool = False, diagnostics: list[str] | None = None) -> str:
    """done 事件的会话状态：正常、模型错误、内部异常三个出口共用这一处。"""
    data = {
        "conversation_id": _current_id(conversation),
        "model": _model(),
        "truncated": bool(conversation.get("truncated", False)),
        "reset": bool(reset),
    }
    if diagnostics is not None:
        data["diagnostics"] = diagnostics
    return _sse("done", data)


@router.get("/api/chat/info")
async def chat_info(request: Request) -> JSONResponse:
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    role = _role_of(ctx)
    if not _allowed(role, "chat.use"):
        return _forbid("chat.use")
    base = _base_url()
    host = base.split("//")[-1].split("/")[0]
    return JSONResponse(
        {
            "configured": bool(_api_key()),
            "model": _model(),
            "base_url_host": host,
            "tools": [item["function"]["name"] for item in _tool_schemas(role)],
            "max_tool_rounds": MAX_TOOL_ROUNDS,
            "history_limit": MAX_HISTORY,
        }
    )


@router.get("/api/chat/conversation/{conversation_id}")
async def chat_conversation(request: Request, conversation_id: str) -> JSONResponse:
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    if not _allowed(_role_of(ctx), "chat.use"):
        return _forbid("chat.use")
    _prune()
    role = _role_of(ctx)
    item = _conversations.get(conversation_id)
    if item is not None:
        owner_ok = _is_platform_admin(role) or item.get("account_id") == ctx.get("account_id")
        if owner_ok:
            return JSONResponse(
                {
                    "conversation_id": conversation_id,
                    "messages": item["messages"],
                    "truncated": bool(item.get("truncated", False)),
                }
            )
        return JSONResponse({"error": "conversation_not_found"}, status_code=404)
    restored = chat_logs.conversation_history(
        _admin_db(),
        conversation_id,
        max_messages=MAX_HISTORY,
        account_id=None if _is_platform_admin(role) else ctx.get("account_id"),
    )
    if not restored["messages"]:
        return JSONResponse({"error": "conversation_not_found"}, status_code=404)
    if _log_expired(restored["last_ts"]):
        # 读接口保持只读：过期编号只回空会话与重置标记，不还原旧消息、不写内存。
        return JSONResponse(
            {"conversation_id": conversation_id, "messages": [], "reset": True, "truncated": False}
        )
    return JSONResponse(
        {
            "conversation_id": conversation_id,
            "messages": restored["messages"],
            "from_log": True,
            "truncated": restored["truncated"],
        }
    )


class _InvalidParameter(ValueError):
    """查询参数不合法：转成 422 invalid_parameters。"""


TURNS_LIMIT_DEFAULT = 50
TURNS_LIMIT_MAX = 200
CONVERSATIONS_LIMIT_DEFAULT = 20
CONVERSATIONS_LIMIT_MAX = 100


def _invalid_parameters(message: str) -> JSONResponse:
    return JSONResponse({"error": "invalid_parameters", "message": message}, status_code=422)


def _parse_time(raw: str | None, name: str) -> str | None:
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None
    normalized = normalize_rfc3339_utc(text)
    if normalized is None:
        raise _InvalidParameter("%s 必须是带时区的秒级 RFC 3339 时间。" % name)
    return normalized


def _parse_filters(
    *,
    conversation_id: str | None,
    account_id: str | None,
    status: str | None,
    from_value: str | None,
    to_value: str | None,
) -> dict:
    conversation_id = (conversation_id or "").strip() or None
    account_id = (account_id or "").strip() or None
    status_raw = (status or "").strip()
    status_value = None
    if status_raw:
        if status_raw not in chat_logs.TURN_STATUSES:
            raise _InvalidParameter("status 只能是 ok、error 或 cancelled。")
        status_value = status_raw
    from_ts = _parse_time(from_value, "from")
    to_ts = _parse_time(to_value, "to")
    if from_ts and to_ts and from_ts > to_ts:
        raise _InvalidParameter("from 不能晚于 to。")
    return {
        "conversation_id": conversation_id,
        "account_id": account_id,
        "status": status_value,
        "from_ts": from_ts,
        "to_ts": to_ts,
    }


def _parse_paging(
    limit_raw: str | int | None,
    offset_raw: str | int | None,
    *,
    default_limit: int,
    max_limit: int,
) -> tuple[int, int]:
    if limit_raw is None or (isinstance(limit_raw, str) and limit_raw.strip() == ""):
        limit = default_limit
    else:
        try:
            limit = int(limit_raw)
        except (TypeError, ValueError):
            raise _InvalidParameter("limit 必须是整数。") from None
    if limit < 1 or limit > max_limit:
        raise _InvalidParameter("limit 必须在 1 到 %d 之间。" % max_limit)
    if offset_raw is None or (isinstance(offset_raw, str) and offset_raw.strip() == ""):
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except (TypeError, ValueError):
            raise _InvalidParameter("offset 必须是非负整数。") from None
    if offset < 0:
        raise _InvalidParameter("offset 必须是非负整数。")
    return limit, offset


def _effective_filters(
    filters: dict, ctx: dict, role: str | None
) -> tuple[dict, str] | JSONResponse:
    """平台管理员看全量，其他账号强制本人；显式传他人账号直接 403 且不查询。"""
    if _is_platform_admin(role):
        return filters, "all"
    own = ctx.get("account_id")
    if filters.get("account_id") and filters["account_id"] != own:
        return _forbid("chat.use")
    scoped = dict(filters)
    scoped["account_id"] = own
    return scoped, "own"


@router.get("/api/chat/logs")
async def chat_log_list(
    request: Request,
    conversation_id: str | None = None,
    account_id: str | None = None,
    limit: str | int | None = None,
    offset: str | int | None = None,
    status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
) -> JSONResponse:
    """对话每轮日志（M12.8 / #118）：按筛选条件分页查；非平台超管只能查自己的日志。"""
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    role = _role_of(ctx)
    if not _allowed(role, "chat.use"):
        return _forbid("chat.use")
    try:
        filters = _parse_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_value=from_,
            to_value=to,
        )
        parsed_limit, parsed_offset = _parse_paging(
            limit,
            offset,
            default_limit=TURNS_LIMIT_DEFAULT,
            max_limit=TURNS_LIMIT_MAX,
        )
    except _InvalidParameter as exc:
        return _invalid_parameters(str(exc))
    scoped = _effective_filters(filters, ctx, role)
    if isinstance(scoped, JSONResponse):
        return scoped
    effective, _scope = scoped
    turns, total = chat_logs.query_turns(
        _admin_db(), **effective, limit=parsed_limit, offset=parsed_offset
    )
    return JSONResponse(
        {"turns": turns, "redacted": True, "total": total},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/chat/logs/conversations")
async def chat_log_conversations(
    request: Request,
    conversation_id: str | None = None,
    account_id: str | None = None,
    limit: str | int | None = None,
    offset: str | int | None = None,
    status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
) -> JSONResponse:
    """对话日志会话汇总（#118）：同一套筛选、可见性与分页。"""
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    role = _role_of(ctx)
    if not _allowed(role, "chat.use"):
        return _forbid("chat.use")
    try:
        filters = _parse_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_value=from_,
            to_value=to,
        )
        parsed_limit, parsed_offset = _parse_paging(
            limit,
            offset,
            default_limit=CONVERSATIONS_LIMIT_DEFAULT,
            max_limit=CONVERSATIONS_LIMIT_MAX,
        )
    except _InvalidParameter as exc:
        return _invalid_parameters(str(exc))
    scoped = _effective_filters(filters, ctx, role)
    if isinstance(scoped, JSONResponse):
        return scoped
    effective, _scope = scoped
    conversations, total = chat_logs.list_conversations(
        _admin_db(), **effective, limit=parsed_limit, offset=parsed_offset
    )
    return JSONResponse(
        {"conversations": conversations, "total": total},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/chat/logs/export")
async def chat_log_export(
    request: Request,
    conversation_id: str | None = None,
    account_id: str | None = None,
    status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
):
    """对话日志 JSON 附件导出（#118）：同一套筛选与可见性，写审计后流式输出。"""
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    role = _role_of(ctx)
    if not _allowed(role, "chat.use"):
        return _forbid("chat.use")
    try:
        filters = _parse_filters(
            conversation_id=conversation_id,
            account_id=account_id,
            status=status,
            from_value=from_,
            to_value=to,
        )
    except _InvalidParameter as exc:
        return _invalid_parameters(str(exc))
    scoped = _effective_filters(filters, ctx, role)
    if isinstance(scoped, JSONResponse):
        return scoped
    effective, scope = scoped
    db_path = _admin_db()
    count = chat_logs.count_turns(db_path, **effective)
    if count is None:
        return JSONResponse(
            {"error": "admin_db_unavailable", "message": "管理库不可用，无法读取日志。"},
            status_code=503,
        )
    if count > chat_logs.MAX_EXPORT_TURNS:
        return JSONResponse(
            {
                "error": "export_too_large",
                "message": "命中 %d 条，超过单次导出上限 %d 条，请缩小时间范围等筛选条件后重试。"
                % (count, chat_logs.MAX_EXPORT_TURNS),
            },
            status_code=422,
        )
    exported_at = utc_now_iso()
    detail = {
        "scope": scope,
        "count": count,
        "filters": {key: value for key, value in effective.items() if value is not None},
    }
    from server import main as admin_main
    from server.auth.store import AuthError, AuthStore

    try:
        AuthStore(db_path).record_auth_event(
            "chat_logs_exported",
            actor_id=ctx.get("account_id"),
            login_name=ctx.get("login_name"),
            source_ip=admin_main._client_ip(request),
            method="GET",
            result="success",
            detail=detail,
            required=True,
        )
    except (sqlite3.Error, AuthError) as exc:
        logger.warning("chat logs export audit failed: %s", type(exc).__name__)
        return JSONResponse(
            {"error": "admin_db_unavailable", "message": "管理库不可用，无法记录导出审计，已拒绝导出。"},
            status_code=503,
        )

    filename = "chat-logs-%s.json" % time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    def body_stream():
        yield (
            '{"exported_at":%s,"redacted":true,"count":%d,"turns":['
            % (json.dumps(exported_at), count)
        )
        first = True
        for batch in chat_logs.iter_turn_batches(db_path, **effective):
            for turn in batch:
                if not first:
                    yield ","
                first = False
                yield json.dumps(turn, ensure_ascii=False)
        yield "]}"

    return StreamingResponse(
        body_stream(),
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % filename,
            "Cache-Control": "no-store",
        },
    )


@router.post("/api/chat")
async def chat(request: Request):
    ctx = _session(request)
    if ctx is None:
        return _unauthorized()
    role = _role_of(ctx)
    if not _allowed(role, "chat.use"):
        return _forbid("chat.use")
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_error_body("invalid_json"), status_code=422)
    message = str((body or {}).get("message") or "").strip()
    if not message:
        return JSONResponse(_error_body("empty_message"), status_code=422)
    if len(message) > 4000:
        return JSONResponse(_error_body("message_too_long"), status_code=422)

    owner_id = None if _is_platform_admin(role) else ctx.get("account_id")
    cid, conversation, _fresh, reset = _resolve_conversation((body or {}).get("conversation_id"), owner_id)
    if cid in _inflight:
        return JSONResponse(_error_body("conversation_busy"), status_code=409)
    _inflight.add(cid)
    turn: dict = {
        "tool_calls": [],
        "diagnostics": [],
        "answer": "",
        "status": "ok",
        "error": None,
    }

    async def generator():
        try:
            # 每轮首帧都带会话编号：既兼容旧前端忽略空增量，也让新前端在停止前就能记住编号。
            yield _sse("text.delta", {"text": "", "conversation_id": cid})
            async for chunk in _reply(
                message, conversation, role, turn, reset=reset, account_id=ctx.get("account_id")
            ):
                yield chunk
        except asyncio.CancelledError:
            turn["status"] = "cancelled"
            turn["error"] = "client_disconnected"
            if not turn.get("history_written"):
                _remember_turn(conversation, message, turn.get("answer") or "")
            raise
        except Exception as exc:  # 不把内部细节抛给界面
            turn["status"] = "error"
            turn["error"] = "internal"
            logger.warning("chat internal error: %s", type(exc).__name__)
            yield _sse("error", {"code": "internal", "message": "服务端内部出错了，请稍后再试"})
            yield _done_event(conversation, reset)
        finally:
            _inflight.discard(cid)
            try:
                chat_logs.record_turn(
                    _admin_db(),
                    conversation_id=cid,
                    account_id=ctx.get("account_id"),
                    role=role,
                    user_message=message,
                    answer=turn.get("answer") or "",
                    tool_calls=turn["tool_calls"],
                    diagnostics=turn["diagnostics"],
                    model=_model(),
                    status=turn.get("status") or "ok",
                    error=turn.get("error"),
                )
            except Exception as exc:  # 日志失败不能拖垮对话
                logger.warning("chat turn log failed: %s", type(exc).__name__)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# ─── 自检（不联网、不碰库） ─────────────────────────────────────────────────


def _selftest() -> int:
    failures: list[str] = []

    def check(label: str, condition: bool) -> None:
        if not condition:
            failures.append(label)

    check("401 映射成未授权", _error_message(401)[0] == "model_unauthorized")
    check("429 映射成限流", _error_message(429)[0] == "model_rate_limited")
    check("500 映射成模型出错", _error_message(500)[0] == "model_failed")
    check("错误文案不含密钥占位", "key" not in _error_message(401)[1].lower().replace("chat_llm_api_key", ""))

    frame = _sse("text.delta", {"text": "你好"})
    check("SSE 帧是 event + data + 空行", frame.startswith("event: text.delta\ndata: ") and frame.endswith("\n\n"))
    check("SSE 帧能解析回来", json.loads(frame.split("data: ", 1)[1].strip())["text"] == "你好")

    long_history = [{"role": "user", "content": str(i)} for i in range(MAX_HISTORY + 8)]
    check("历史裁剪到上限", len(_history_for_model(long_history)) == MAX_HISTORY)
    check("裁剪保留最近几条", _history_for_model(long_history)[-1]["content"] == str(MAX_HISTORY + 7))

    check("参数解析容错", _parse_args("not json") == {} and _parse_args("{\"a\":1}") == {"a": 1})
    check("上游多包一层的 arguments 拆开", _parse_args("{\"arguments\": \"{\\\"provider_id\\\": \\\"deepseek\\\"}\"}") == {"provider_id": "deepseek"})
    check("arguments 不是 JSON 就原样保留", _parse_args("{\"arguments\": \"plain\"}") == {"arguments": "plain"})
    check("多个键时不拆", _parse_args("{\"arguments\": \"{}\", \"id\": \"x\"}") == {"arguments": "{}", "id": "x"})
    check("未知工具如实报错", run_tool("no_such_tool", {}).get("ok") is False)
    check(
        "工具清单由声明表生成",
        sorted(TOOLS)
        == sorted(
            [item["name"] for item in chat_tools.DECLARATIONS]
            + [item["name"] for item in chat_write.declarations()]
            + ["propose_change"]
        ),
    )
    check("读工具无重名", len(chat_tools.DECLARATIONS) > 0 and len({d["name"] for d in chat_tools.DECLARATIONS}) == len(chat_tools.DECLARATIONS))
    check("写操作无重名", len(chat_write.WRITE_KINDS) > 0 and len(chat_write.WRITE_KINDS) == len(set(chat_write.WRITE_KINDS)))
    check("propose_change 只回规格", tool_propose_change({"kind": "endpoint", "provider_id": "deepseek"})["prefill"]["provider_id"] == "deepseek")
    check("propose_change 拒绝未知 kind", tool_propose_change({"kind": "delete"})["ok"] is False)

    leak_calls = chat_dsml.parse_dsml_calls(chat_dsml.SAMPLE)
    check(
        "DSML 泄漏能解析成工具调用",
        leak_calls is not None and [item["name"] for item in leak_calls] == ["probe_endpoint", "list_keys"],
    )
    check("DSML 解析不出来回 None", chat_dsml.parse_dsml_calls("<｜DSML｜calls>乱写</｜DSML｜calls>") is None)
    gate = chat_dsml.TextGate()
    passed = "".join(gate.feed(piece) for piece in ["我先看", "一下。<｜D", "SML｜invoke name=\"list_keys\">"]) + gate.close()
    check("正文闸门拦下跨块的标记", passed == "我先看一下。" and gate.shut and gate.leaked.startswith("<｜DSML｜invoke"))
    check("提醒与收尾都不带标记", all("DSML" not in text for text in (NUDGE, LEAK_NOTE, REASK, EMPTY_NOTE, ROUND_LIMIT_NOTE)))
    check("空正文收尾是固定人话", "模型没有返回内容" in EMPTY_NOTE)
    saved, os.environ["CHAT_LLM_STREAM"] = os.environ.get("CHAT_LLM_STREAM"), "1"
    try:
        check("CHAT_LLM_STREAM=1 才流式", _stream_enabled() is True)
        os.environ["CHAT_LLM_STREAM"] = ""
        check("默认非流式", _stream_enabled() is False)
    finally:
        os.environ.pop("CHAT_LLM_STREAM", None)
        if saved is not None:
            os.environ["CHAT_LLM_STREAM"] = saved

    if failures:
        print("通道自检未通过：" + "；".join(failures))
        return 1
    print("通道自检通过")
    return 0


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法：python -m server.chat.routes --selftest")
