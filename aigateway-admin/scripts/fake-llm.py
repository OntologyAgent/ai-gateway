"""假模型服务：回归与自检用，按用户消息里的关键词选剧本，替真实上游。

用法：python scripts/fake-llm.py 18095
请求带 stream 就按 SSE 回，不带就按普通 JSON 回（管理面默认非流式）。
剧本：含「表单」→ 调 propose_change；含「用量」→ usage_summary；含「密钥」→ list_keys；
      含「新建接入方」→ 调 propose_provider_upsert（空 id 模板，考 M12.9 / M12.10）；含「失败」→ 回 500；
      含「泄漏」→ 照 DeepSeek V4 流式时的毛病，把工具调用写成 DSML 标记漏进正文
      （两根全角竖线加空格的真实写法，流式时切碎跨块，考服务端的闸门）；含「泄漏坏」→ 漏一段解析不出来的坏标记，
      被服务端提醒后才老实用结构化 tool_calls；含「空答」→ 工具结果给了却回空正文，被催一句后才给结论；
      其它 → 直接回一段文本。收到工具结果后回一段文本收尾。
"""

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

TEXT = ["已", "经", "查", "到", "。"]
# 服务端要求重发 / 催结论时追加的那两句（server/chat.py 的 NUDGE / REASK）里的固定片段
NUDGE_MARK = "没有被识别成工具调用"
REASK_MARK = "直接给出结论"
REASKED_TEXT = "结论：已经查到了。"

LEAK_GOOD = (
    "我先看一下密钥。\n"
    '<｜｜DSML｜｜ calls>\n'
    '<｜｜DSML｜｜ invoke name="list_keys">\n'
    '<｜｜DSML｜｜ parameter name="arguments" string="true">\n{}\n</｜｜DSML｜｜ parameter>\n'
    "</｜｜DSML｜｜ invoke>\n"
    "</｜｜DSML｜｜ calls>"
)
LEAK_BAD = "<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke>\n<｜｜DSML｜｜ parameter>乱写\n</｜｜DSML｜｜ calls>"


def money_text(micros, currency) -> str:
    symbol = "¥" if currency == "CNY" else "$"
    try:
        return symbol + ("%.6f" % (int(micros) / 1_000_000)).rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "—"


def billing_answer(messages, turn_start) -> str:
    tool_messages = [item for item in messages[turn_start + 1:] if item.get("role") == "tool"]
    if not tool_messages:
        return "没查到查账结果。"
    try:
        data = json.loads(str(tool_messages[-1].get("content") or "{}"))
    except ValueError:
        return "查账结果解析失败。"
    if not data.get("ok"):
        return "查账失败：" + str(data.get("error") or "")
    totals = data.get("totals") if isinstance(data.get("totals"), dict) else {}
    by_currency = totals.get("by_currency") if isinstance(totals.get("by_currency"), dict) else {}
    money_parts = [
        str(currency) + " " + money_text(micros, str(currency))
        for currency, micros in sorted(by_currency.items())
    ]
    top_models = data.get("top_models") if isinstance(data.get("top_models"), list) else []
    top_text = ""
    if top_models and isinstance(top_models[0], dict):
        first = top_models[0]
        first_currency = first.get("by_currency") if isinstance(first.get("by_currency"), dict) else {}
        first_parts = [
            str(currency) + " " + money_text(micros, str(currency))
            for currency, micros in sorted(first_currency.items())
        ]
        top_text = str(first.get("id") or "(未归属)") + ("（" + "、".join(first_parts) + "）" if first_parts else "")
    source_text = "重算快照" if data.get("source") == "recompute" else "按当前价格估算"
    return (
        "查账结果（" + source_text + "）：调用 " + str(totals.get("calls") or 0) + " 次，"
        + "花费 " + ("、".join(money_parts) or "无") + "；主要模型：" + (top_text or "无") + "。"
    )


def billing_args(message: str) -> dict:
    match = re.search(r"查账\s*(\{.*\})", message, re.S)
    if not match:
        return {}
    try:
        value = json.loads(match.group(1))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def scenario(message: str) -> str:
    # 「泄漏坏」要排在「泄漏」前面，「泄漏」要排在「密钥」前面：提问是「泄漏一下密钥」时得走泄漏剧本
    for keyword, name in (
        ("泄漏坏", "leak_bad"),
        ("泄漏", "leak"),
        ("空答", "empty"),
        ("查账", "billing"),
        ("新建接入方", "config_provider"),
        ("表单", "form"),
        ("用量", "usage"),
        ("密钥", "keys"),
        ("失败", "error"),
    ):
        if keyword in message:
            return name
    return "text"


class Handler(BaseHTTPRequestHandler):
    stream = False

    def log_message(self, *args):  # 不打印请求日志（可能含对话内容）
        return

    # ── 两种回法：带 stream 按 SSE 切块回，不带按普通 JSON 一次回 ──

    def _start(self, content_type, length=None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def _sse(self, chunk):
        self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
        self.wfile.flush()

    def reply_text(self, content, reasoning=None, pieces=None):
        if self.stream:
            self._start("text/event-stream")
            if reasoning:
                self._sse({"choices": [{"delta": {"reasoning_content": reasoning}}]})
            for piece in pieces or [content]:
                self._sse({"choices": [{"delta": {"content": piece}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        message = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        payload = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}, ensure_ascii=False).encode()
        self._start("application/json", len(payload))
        self.wfile.write(payload)

    def reply_tool(self, name, args, reasoning):
        arguments = json.dumps(args, ensure_ascii=False)
        if self.stream:
            self._start("text/event-stream")
            self._sse({"choices": [{"delta": {"reasoning_content": reasoning}}]})
            self._sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": ""}}]}}]})
            self._sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}}]})
            self._sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        message = {
            "role": "assistant",
            "content": "",
            "reasoning_content": reasoning,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}],
        }
        payload = json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls"}]}, ensure_ascii=False).encode()
        self._start("application/json", len(payload))
        self.wfile.write(payload)

    def reply_error(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── 剧本 ──

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.stream = bool(body.get("stream"))
        messages = body.get("messages") or []
        # M12.10：配置类请求必须先出表单的系统提示词必须带上；掉一个字都不该悄悄放过。
        system_text = "\n".join(
            str(item.get("content") or "") for item in messages if item.get("role") == "system"
        )
        if "propose_*" not in system_text or "先调用" not in system_text:
            return self.reply_error(
                400,
                json.dumps(
                    {"error": {"message": "missing system prompt for form-first", "type": "invalid_request_error"}},
                    ensure_ascii=False,
                ).encode(),
            )
        user_texts = [str(item.get("content") or "") for item in messages if item.get("role") == "user"]
        # 服务端要求重发时追加的提醒也是 user 消息；剧本按真正的提问选。
        nudged = any(NUDGE_MARK in text for text in user_texts)
        reasked = any(REASK_MARK in text for text in user_texts)
        user_text = next((text for text in reversed(user_texts) if NUDGE_MARK not in text and REASK_MARK not in text), "")
        # 只看本次提问之后有没有工具结果：历史轮次里的 tool 消息不能影响这一轮的剧本
        # （提醒 / 重发消息也是 user，要跳过它们找真正的提问位置）
        real_indexes = [
            index
            for index, item in enumerate(messages)
            if item.get("role") == "user"
            and NUDGE_MARK not in str(item.get("content") or "")
            and REASK_MARK not in str(item.get("content") or "")
        ]
        turn_start = max(real_indexes) if real_indexes else 0
        has_tool_result = any(item.get("role") == "tool" for item in messages[turn_start + 1 :])
        mode = scenario(user_text)
        # 回归用：消息写成 CALL <工具名> <JSON 参数>，假模型就照着调那一个工具；
        # 这样每个工具都能被单独触发，不用靠关键词猜。
        call = re.match(r"^\s*CALL\s+([a-z_]+)\s*(.*)$", user_text, re.S)
        if call and not has_tool_result:
            name = call.group(1)
            raw = (call.group(2) or "").strip() or "{}"
            try:
                args = json.loads(raw)
            except ValueError:
                args = {}
            return self.reply_tool(name, args, reasoning="调 " + name + "。")
        if call and has_tool_result:
            return self.reply_text("已调用。", pieces=["已", "调", "用", "。"])

        if mode == "billing":
            if not has_tool_result:
                return self.reply_tool("cost_report", billing_args(user_text), reasoning="先查账。")
            answer = billing_answer(messages, turn_start)
            return self.reply_text(answer, pieces=[answer])

        if mode == "empty":
            # 工具结果给了却回空正文（带思考内容、正文为空）；被催一句之后才给结论
            if not has_tool_result and not reasked:
                return self.reply_tool("list_keys", {}, reasoning="先查一下数据。")
            if has_tool_result and not reasked:
                return self.reply_text("", reasoning="想了想，但什么都没说。")
            return self.reply_text(REASKED_TEXT, pieces=[REASKED_TEXT])

        if mode in ("leak", "leak_bad") and not has_tool_result:
            if mode == "leak_bad" and nudged:
                # 被提醒之后老老实实用结构化的工具调用（照思考模式的规矩先吐思考内容）
                return self.reply_tool("gateway_status", {}, reasoning="这次用工具调用。")
            # 思考模式：先吐思考内容，再吐正文（服务端要把 reasoning_content 原样带回下一轮）。
            # 流式时把标记切碎跨块，考服务端的闸门；非流式就是一整段正文。
            if mode == "leak":
                return self.reply_text(
                    LEAK_GOOD,
                    reasoning="先查一下。",
                    # 照真上游 2026-12-14 抓到的写法：两根全角竖线加空格，而且切碎跨块
                    pieces=["我先看", "一下密钥。<｜｜D", LEAK_GOOD[LEAK_GOOD.index("SML｜｜ calls>"):]],
                )
            return self.reply_text(LEAK_BAD, reasoning="先查一下。", pieces=[LEAK_BAD[:24], LEAK_BAD[24:]])

        # 思考模式的硬要求，照 DeepSeek 实测抄：把带工具调用的 assistant 消息发回来时，
        # 必须连 reasoning_content 一起带回来，缺了直接 400。假模型不模拟这条，
        # 真上游这个坑在回归里永远测不出来。
        if has_tool_result:
            for item in messages:
                if item.get("role") == "assistant" and item.get("tool_calls") and not item.get("reasoning_content"):
                    return self.reply_error(
                        400,
                        json.dumps(
                            {
                                "error": {
                                    "message": "The reasoning_content in the thinking mode must be passed back to the API.",
                                    "type": "invalid_request_error",
                                }
                            },
                            ensure_ascii=False,
                        ).encode(),
                    )

        if mode == "error":
            return self.reply_error(500, b"upstream boom")

        if not has_tool_result and mode in ("form", "usage", "keys", "config_provider"):
            name = {
                "form": "propose_change",
                "usage": "usage_summary",
                "keys": "list_keys",
                "config_provider": "propose_provider_upsert",
            }[mode]
            args = {
                "form": {"kind": "endpoint", "prefill": {"provider_id": "deepseek"}},
                "usage": {"window_hours": 24, "group_by": "org"},
                "keys": {},
                "config_provider": {},
            }[mode]
            # 思考模式：先吐思考内容，再吐工具调用（管理面要把它原样带回下一轮）。
            return self.reply_tool(name, args, reasoning="先查一下数据。")
        return self.reply_text("".join(TEXT), pieces=TEXT)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18095
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
