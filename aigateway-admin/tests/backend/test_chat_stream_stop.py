"""议题 #227：对话流式回答、停止保留部分回答与收尾回归（后端接口层）。

用可控假上游（httpx.MockTransport）走真实 @router.post("/api/chat") 生成器，
覆盖 AC-1（停止保留部分回答、首帧会话编号、内存会话与日志还原）、
AC-2（默认整段 / 流式增量 / 错误收尾与日志一致）、
AC-3（未配置密钥、401、429、5xx、超时、不可达的明确收尾与零泄漏）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import httpx
from starlette.requests import Request

import server.main as main
from server.auth.store import AuthStore
from server.chat import logs as chat_logs
from server.chat import routes as chat_routes

SECRET_KEY = "sk-chat227-configured-secret-0123456789"
UPSTREAM_RAW = "UPSTREAM-RAW-227-SECRET-BODY"
CONFIGURED_MESSAGE = "对话通道未配置：设 CHAT_LLM_API_KEY（或 DEEPSEEK_API_KEY）"
STREAM_1 = "第一段已经显示出来的内容。"
STREAM_2 = "第二段马上要被中断的内容。"


class _SSEStream(httpx.AsyncByteStream):
    """可控 SSE 上游：按 chunk 输出 content，可在结尾抛出取消/超时异常。"""

    def __init__(self, chunks: list[str], *, raise_at_end: BaseException | None = None) -> None:
        self.chunks = list(chunks)
        self.raise_at_end = raise_at_end

    async def __aiter__(self):
        for piece in self.chunks:
            payload = {"choices": [{"delta": {"content": piece}}]}
            yield ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")
        if self.raise_at_end is not None:
            raise self.raise_at_end
        yield ("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + "\n\n").encode("utf-8")
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        return None


def _chat_request(payload: dict) -> Request:
    raw = json.dumps(payload).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/chat",
        "raw_path": b"/api/chat",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


def _parse_events(chunks: list) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for chunk in chunks:
        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        for block in text.split("\n\n"):
            block = block.strip()
            if not block:
                continue
            lines = block.splitlines()
            name = lines[0][len("event: "):] if lines and lines[0].startswith("event: ") else ""
            data = {}
            for line in lines[1:]:
                if line.startswith("data: "):
                    data = json.loads(line[len("data: "):])
            events.append((name, data))
    return events


def _content_texts(events: list[tuple[str, dict]]) -> list[str]:
    return [str(data.get("text") or "") for name, data in events if name == "text.delta" and data.get("text")]


class ChatStreamStopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.admin = Path(self.tmp.name) / "admin.db"
        AuthStore(self.admin).initialize()
        self.ctx = {
            "account_id": "acc-227",
            "login_name": "root",
            "display_name": "Root",
            "kind": "internal",
            "session_id": "s-227",
        }
        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "GATEWAY_BASE_URL", "http://127.0.0.1:18080"),
            mock.patch.object(main, "GATEWAY_ADMIN_TOKEN", ""),
            mock.patch.object(main, "_session", side_effect=lambda request: self.ctx),
            mock.patch.object(main, "_role_of", side_effect=lambda account_id=None: "platform_admin"),
        ]
        for patcher in self.patches:
            patcher.start()
        self.env = mock.patch.dict(
            os.environ,
            {
                "CHAT_LLM_API_KEY": SECRET_KEY,
                "DEEPSEEK_API_KEY": "",
                "CHAT_LLM_BASE_URL": "https://llm.example.test",
                "CHAT_LLM_MODEL": "test-model",
                "CHAT_LLM_STREAM": "",
            },
            clear=False,
        )
        self.env.start()
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        chat_routes._conversations.clear()
        chat_routes._inflight.clear()
        self.env.stop()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    @contextlib.contextmanager
    def upstream(self, handler):
        real_client = httpx.AsyncClient

        def factory(*args, **kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        with mock.patch.object(httpx, "AsyncClient", side_effect=factory):
            yield

    async def collect(self, payload: dict, *, stream: bool = False):
        with mock.patch.dict(os.environ, {"CHAT_LLM_STREAM": "1" if stream else ""}):
            response = await chat_routes.chat(_chat_request(payload))
            if not hasattr(response, "body_iterator"):
                return response.status_code, str(getattr(response, "body", b"")), [], False
            chunks: list = []
            cancelled = False
            iterator = response.body_iterator
            while True:
                try:
                    chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    break
                chunks.append(chunk)
            return 200, None, _parse_events(chunks), cancelled

    async def conversation_messages(self, cid: str) -> list[dict]:
        response = await self.client.get("/api/chat/conversation/" + cid)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["messages"]

    def turns(self, conversation_id: str | None = None, account_id: str | None = None) -> list[dict]:
        return chat_logs.list_turns(self.admin, conversation_id=conversation_id, account_id=account_id, limit=200)

    def normal_handler(self, text: str = "正常回答内容。"):
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content or b"{}")
            seen.append(body)
            if body.get("stream"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream([text]))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]},
            )

        return handler, seen

    # ─── AC-1 ────────────────────────────────────────────────────────────────

    async def test_cancel_keeps_partial_answer_in_log_and_memory(self) -> None:
        first_handler, _ = self.normal_handler("第一轮回答")
        with self.upstream(first_handler):
            status, _, events, cancelled = await self.collect({"message": "第一问"})
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        done = next(data for name, data in events if name == "done")
        cid = done["conversation_id"]

        def cancel_stream(request: httpx.Request) -> httpx.Response:
            self.assertTrue(json.loads(request.content)["stream"])
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream([STREAM_1, STREAM_2], raise_at_end=asyncio.CancelledError()),
            )

        with self.upstream(cancel_stream):
            status, _, cancelled_events, cancelled = await self.collect({"message": "第二问", "conversation_id": cid}, stream=True)
        self.assertEqual(status, 200)
        self.assertTrue(cancelled, "停止时应以 CancelledError 中断流并进入取消收尾")
        partial = "".join(_content_texts(cancelled_events))
        self.assertTrue(partial, "取消前已发出的文本应出现在 text.delta 中")
        self.assertFalse(any(name == "done" for name, _ in cancelled_events), "取消后不应再发 done")

        turns = self.turns(conversation_id=cid)
        self.assertEqual(len(turns), 2, turns)
        cancelled_turn = turns[-1]
        self.assertEqual(cancelled_turn["status"], "cancelled")
        self.assertEqual(cancelled_turn["error"], "client_disconnected")
        self.assertEqual(cancelled_turn["user_message"], "第二问")
        self.assertEqual(cancelled_turn["answer"], partial, "日志应保存取消前已输出的部分回答")

        messages = await self.conversation_messages(cid)
        self.assertEqual(messages[-2:], [
            {"role": "user", "content": "第二问"},
            {"role": "assistant", "content": partial},
        ])
        self.assertEqual(messages[0], {"role": "user", "content": "第一问"})
        self.assertEqual(messages[1], {"role": "assistant", "content": "第一轮回答"})

        chat_routes._conversations.clear()
        restored = await self.conversation_messages(cid)
        self.assertEqual(restored, messages, "模拟管理面重启后从日志还原的消息应与内存一致")

    async def test_cancel_redacts_and_truncates_partial_answer_in_log(self) -> None:
        secret = "sk-" + "a" * 24
        long_text = "长" * (chat_logs.MAX_FIELD_CHARS + 200)
        seen_prefix = "开头 " + secret + " 后面继续输出，"

        def cancel_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream([seen_prefix, long_text], raise_at_end=asyncio.CancelledError()),
            )

        with self.upstream(cancel_stream):
            status, _, _events, cancelled = await self.collect({"message": "带密钥的长回答"}, stream=True)
        self.assertEqual(status, 200)
        self.assertTrue(cancelled)

        turns = self.turns(account_id="acc-227")
        self.assertEqual(len(turns), 1, turns)
        answer = turns[0]["answer"]
        self.assertTrue(answer, "取消轮日志应保存非空的部分回答")
        self.assertNotIn(secret, answer, "部分回答落库前必须脱敏")
        self.assertIn("[已脱敏]", answer)
        self.assertTrue(answer.endswith("…（已截断）"), "部分回答超过 8000 字符应截断")
        self.assertLessEqual(len(answer), chat_logs.MAX_FIELD_CHARS + len("…（已截断）"))
        self.assertNotIn(secret, json.dumps(turns, ensure_ascii=False))

    async def test_first_frame_carries_conversation_id_every_turn(self) -> None:
        handler, _ = self.normal_handler("回答内容")
        with self.upstream(handler):
            status, _, events, _ = await self.collect({"message": "第一问"})
            self.assertEqual(status, 200)
            done = next(data for name, data in events if name == "done")
            cid = done["conversation_id"]
            self.assertEqual(events[0][0], "text.delta", events[0])
            self.assertEqual(events[0][1].get("text"), "")
            self.assertEqual(events[0][1].get("conversation_id"), cid, "新会话第一帧应携带会话编号")

            status, _, events2, _ = await self.collect({"message": "第二问", "conversation_id": cid})
            self.assertEqual(status, 200)
            self.assertEqual(events2[0][0], "text.delta", events2[0])
            self.assertEqual(events2[0][1].get("text"), "", "每条流第一帧都是空文本增量")
            self.assertEqual(events2[0][1].get("conversation_id"), cid, "已有会话第一帧也要携带会话编号")

    async def test_cancel_writes_history_and_trims_to_max_history(self) -> None:
        handler, _ = self.normal_handler("正常回答")
        with self.upstream(handler):
            _status, _err, events, _cancelled = await self.collect({"message": "第 1 问"})
            cid = next(data for name, data in events if name == "done")["conversation_id"]
            for index in range(2, 11):
                status, _, _events, _ = await self.collect({"message": "第 %d 问" % index, "conversation_id": cid})
                self.assertEqual(status, 200)
        self.assertEqual(len(await self.conversation_messages(cid)), chat_routes.MAX_HISTORY)

        def cancel_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream([STREAM_1], raise_at_end=asyncio.CancelledError()),
            )

        with self.upstream(cancel_stream):
            _status, _err, cancel_events, cancelled = await self.collect({"message": "最后一问", "conversation_id": cid}, stream=True)
        self.assertTrue(cancelled)
        partial = "".join(_content_texts(cancel_events))
        messages = await self.conversation_messages(cid)
        self.assertEqual(len(messages), chat_routes.MAX_HISTORY, "取消轮补写历史后仍按 20 条裁剪")
        self.assertEqual(messages[-2:], [
            {"role": "user", "content": "最后一问"},
            {"role": "assistant", "content": partial},
        ])

    async def test_internal_exception_keeps_emitted_partial_answer(self) -> None:
        partial = "中断前已经输出的部分回答"

        async def broken_ask(*_args, **_kwargs):
            yield "text", partial
            raise RuntimeError("boom")

        with mock.patch.object(chat_routes, "_ask_model", broken_ask):
            status, _, events, cancelled = await self.collect({"message": "内部异常"})
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        self.assertEqual(_content_texts(events), [partial])
        names = [name for name, _ in events]
        self.assertEqual(names[-2:], ["error", "done"])
        error_event = events[-2][1]
        self.assertEqual(error_event.get("code"), "internal")
        self.assertEqual(error_event.get("message"), "服务端出错了（RuntimeError）")
        blob = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("Traceback", blob)
        self.assertNotIn("boom", blob)

        turns = self.turns(account_id="acc-227")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "error")
        self.assertEqual(turns[0]["error"], "internal: RuntimeError")
        self.assertEqual(turns[0]["answer"], partial, "内部异常也应保留已输出的部分回答")

    async def test_conversation_continues_after_cancel(self) -> None:
        handler, _ = self.normal_handler("第一轮回答")
        with self.upstream(handler):
            _status, _err, events, _cancelled = await self.collect({"message": "第一问"})
            cid = next(data for name, data in events if name == "done")["conversation_id"]

        def cancel_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream([STREAM_1], raise_at_end=asyncio.CancelledError()),
            )

        with self.upstream(cancel_stream):
            _status, _err, _events, cancelled = await self.collect({"message": "第二问", "conversation_id": cid}, stream=True)
        self.assertTrue(cancelled)

        with self.upstream(handler):
            status, _, events3, cancelled3 = await self.collect({"message": "第三问", "conversation_id": cid})
        self.assertEqual(status, 200)
        self.assertFalse(cancelled3)
        self.assertTrue(any(name == "done" for name, _ in events3), "取消后同一会话应可继续发送下一条")
        self.assertEqual([turn["user_message"] for turn in self.turns(conversation_id=cid)], ["第一问", "第二问", "第三问"])

    async def test_normal_completion_does_not_duplicate_history(self) -> None:
        handler, _ = self.normal_handler("正常回答")
        with self.upstream(handler):
            _status, _err, events, _cancelled = await self.collect({"message": "只问一次"})
            cid = next(data for name, data in events if name == "done")["conversation_id"]
        self.assertEqual(
            await self.conversation_messages(cid),
            [{"role": "user", "content": "只问一次"}, {"role": "assistant", "content": "正常回答"}],
            "正常完成轮只写一次历史，不重复追加",
        )

    # ─── AC-2 ────────────────────────────────────────────────────────────────

    async def test_non_stream_default_returns_whole_answer_and_consistent_log(self) -> None:
        text = "整段返回的回答内容。"
        handler, seen = self.normal_handler(text)
        with self.upstream(handler):
            status, _, events, cancelled = await self.collect({"message": "默认非流式"})
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        self.assertFalse(seen[-1].get("stream"), "默认不应向上游要求 stream=true")
        deltas = _content_texts(events)
        self.assertEqual("".join(deltas), text, "非流式回答完整返回，不丢尾字")
        self.assertLessEqual(len(deltas), 2, "非流式上游整段返回，只受正文闸门尾部放行影响（至多两段）")
        self.assertEqual([name for name, _ in events if name != "text.delta"], ["done"])
        turns = self.turns(account_id="acc-227")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "ok")
        self.assertEqual(turns[0]["answer"], text)

    async def test_stream_mode_incremental_and_log_matches_non_stream(self) -> None:
        chunks = ["第一段流式回答内容。", "第二段流式回答内容。", "第三段内容。"]
        full = "".join(chunks)

        def stream_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content or b"{}")
            if body.get("stream"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream(chunks))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": full}, "finish_reason": "stop"}]},
            )

        with self.upstream(stream_handler):
            status, _, stream_events, cancelled = await self.collect({"message": "流式问题"}, stream=True)
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        deltas = _content_texts(stream_events)
        self.assertGreaterEqual(len(deltas), 2, "流式模式应分多次发出文本增量")
        self.assertEqual("".join(deltas), full, "增量按序拼接应等于完整回答")
        stream_done = next(data for name, data in stream_events if name == "done")
        stream_log = self.turns(conversation_id=stream_done["conversation_id"])[-1]
        self.assertEqual(stream_log["status"], "ok")
        self.assertEqual(stream_log["answer"], full)

        with self.upstream(stream_handler):
            status, _, plain_events, _ = await self.collect({"message": "非流式问题"})
        self.assertEqual(status, 200)
        plain_deltas = _content_texts(plain_events)
        self.assertEqual("".join(plain_deltas), full)
        self.assertGreater(len(deltas), len(plain_deltas), "流式分多次增量，非流式整段一次放行")
        plain_done = next(data for name, data in plain_events if name == "done")
        plain_log = self.turns(conversation_id=plain_done["conversation_id"])[-1]
        self.assertEqual(plain_log["status"], stream_log["status"])
        self.assertEqual(plain_log["answer"], stream_log["answer"])

    async def test_timeout_keeps_emitted_partial_answer_and_fixed_message(self) -> None:
        partial_chunk = "超时前已经输出的内容。"
        message = "模型超时了（60 秒没回完），可以重发"

        def timeout_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SSEStream([partial_chunk], raise_at_end=httpx.ReadTimeout("timed out")),
            )

        with self.upstream(timeout_stream):
            status, _, events, cancelled = await self.collect({"message": "超时问题"}, stream=True)
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        partial = "".join(_content_texts(events))
        self.assertTrue(partial)
        names = [name for name, _ in events]
        self.assertEqual(names[-2:], ["error", "done"], "超时应先给 error 再 done 收尾")
        self.assertEqual(events[-2][1].get("code"), "model_timeout")
        self.assertEqual(events[-2][1].get("message"), message)
        self.assertNotIn(SECRET_KEY, json.dumps(events, ensure_ascii=False))
        turns = self.turns(account_id="acc-227")
        self.assertEqual(turns[-1]["status"], "error")
        self.assertEqual(turns[-1]["error"], "model_timeout: " + message)
        self.assertEqual(turns[-1]["answer"], partial, "超时前已输出的部分回答应落日志")

    # ─── AC-3 ────────────────────────────────────────────────────────────────

    async def test_unconfigured_key_returns_fixed_error_and_allows_continue(self) -> None:
        def never_called(request: httpx.Request) -> httpx.Response:
            raise AssertionError("未配置密钥时不应请求上游")

        with mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}):
            with mock.patch.object(httpx, "AsyncClient", side_effect=AssertionError("未配置密钥时不应创建上游客户端")):
                status, _, events, cancelled = await self.collect({"message": "未配置提问"})
        self.assertEqual(status, 200)
        self.assertFalse(cancelled)
        names = [name for name, _ in events]
        self.assertEqual(names[-2:], ["error", "done"])
        self.assertEqual(events[-2][1].get("code"), "model_not_configured")
        self.assertEqual(events[-2][1].get("message"), CONFIGURED_MESSAGE)
        blob = json.dumps(events, ensure_ascii=False)
        self.assertNotIn(SECRET_KEY, blob)
        self.assertNotIn("Traceback", blob)
        turns = self.turns(account_id="acc-227")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["status"], "error")
        self.assertTrue(str(turns[0]["error"]).startswith("model_not_configured:"))
        self.assertEqual(turns[0]["answer"], "")

        cid = next(data for name, data in events if name == "done")["conversation_id"]
        with mock.patch.dict(os.environ, {"CHAT_LLM_API_KEY": "", "DEEPSEEK_API_KEY": ""}):
            with mock.patch.object(httpx, "AsyncClient", side_effect=AssertionError("未配置密钥时不应创建上游客户端")):
                status2, _, events2, _ = await self.collect({"message": "再发一句", "conversation_id": cid})
        self.assertEqual(status2, 200, "未配置错误收尾后应可继续发送")
        self.assertTrue(any(name == "done" for name, _ in events2))
        self.assertEqual(len(self.turns(conversation_id=cid)), 2)

    async def test_upstream_errors_over_channel_close_with_fixed_message_and_no_leak(self) -> None:
        cases = [
            ("返回 401", 401, "model_unauthorized", "模型拒绝了这个密钥（检查 CHAT_LLM_API_KEY）"),
            ("返回 429", 429, "model_rate_limited", "模型那边限流了，稍后再试"),
            ("返回 500", 500, "model_failed", "模型服务出错了（500），稍后再试"),
        ]
        for mode_stream in (False, True):
            for message, status_code, code, text in cases:
                with self.subTest(status=status_code, stream=mode_stream):
                    def handler(request: httpx.Request, *, status_code=status_code, message=message) -> httpx.Response:
                        body = json.loads(request.content or b"{}")
                        content = (body.get("messages") or [{}])[-1].get("content", "")
                        if message not in content:
                            if body.get("stream"):
                                return httpx.Response(
                                    200,
                                    headers={"content-type": "text/event-stream"},
                                    stream=_SSEStream(["继续回答正常。"]),
                                )
                            return httpx.Response(
                                200,
                                json={"choices": [{"message": {"role": "assistant", "content": "继续回答正常。"}, "finish_reason": "stop"}]},
                            )
                        return httpx.Response(
                            status_code,
                            content=json.dumps({"error": {"message": "upstream raw " + UPSTREAM_RAW + " " + SECRET_KEY}}).encode(),
                            headers={"content-type": "application/json"},
                        )

                    with self.upstream(handler):
                        status, _, events, cancelled = await self.collect({"message": message}, stream=mode_stream)
                    self.assertEqual(status, 200)
                    self.assertFalse(cancelled)
                    names = [name for name, _ in events]
                    self.assertEqual(names[-2:], ["error", "done"], "错误场景应先 error 再 done 收尾")
                    self.assertEqual(events[-2][1].get("code"), code)
                    self.assertEqual(events[-2][1].get("message"), text)
                    blob = json.dumps(events, ensure_ascii=False)
                    for forbidden in (SECRET_KEY, UPSTREAM_RAW, "Traceback", "sk-"):
                        self.assertNotIn(forbidden, blob)
                    done = next(data for name, data in events if name == "done")
                    cid = done["conversation_id"]
                    turn = self.turns(conversation_id=cid)[-1]
                    self.assertEqual(turn["status"], "error")
                    self.assertEqual(turn["error"], code + ": " + text)
                    self.assertEqual(turn["answer"], "")
                    log_blob = json.dumps(turn, ensure_ascii=False)
                    for forbidden in (SECRET_KEY, UPSTREAM_RAW):
                        self.assertNotIn(forbidden, log_blob)

                    with self.upstream(handler):
                        status2, _, events2, _ = await self.collect({"message": "下一条正常问题", "conversation_id": cid}, stream=mode_stream)
                    self.assertEqual(status2, 200, "错误收尾后同一会话应可继续发送")
                    self.assertTrue(any(name == "done" for name, _ in events2))
                    self.assertEqual(len(self.turns(conversation_id=cid)), 2)

    async def test_upstream_unreachable_closes_cleanly_without_leak(self) -> None:
        def unreachable_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connect refused " + SECRET_KEY)

        for mode_stream in (False, True):
            with self.subTest(stream=mode_stream):
                with self.upstream(unreachable_handler):
                    status, _, events, cancelled = await self.collect({"message": "不可达问题"}, stream=mode_stream)
                self.assertEqual(status, 200)
                self.assertFalse(cancelled)
                names = [name for name, _ in events]
                self.assertEqual(names[-2:], ["error", "done"])
                self.assertEqual(events[-2][1].get("code"), "model_unreachable")
                self.assertEqual(events[-2][1].get("message"), "模型不可达（检查 CHAT_LLM_BASE_URL 与网络）")
                blob = json.dumps(events, ensure_ascii=False)
                for forbidden in (SECRET_KEY, "connect refused", "Traceback"):
                    self.assertNotIn(forbidden, blob)
                turns = self.turns(account_id="acc-227")
                self.assertEqual(turns[-1]["status"], "error")
                self.assertEqual(turns[-1]["error"], "model_unreachable: 模型不可达（检查 CHAT_LLM_BASE_URL 与网络）")
                self.assertNotIn(SECRET_KEY, json.dumps(turns[-1], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
