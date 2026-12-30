import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #233：对话通道前端错误文案映射、流中断收尾与面板/postChat 接线。
// 设计：docs/design/233-chat-error-closing.md。
// 动态装载 chat.ts：实现未完成时让本文件内的用例按条失败，不拖垮其余前端测试；
// 装载时把仅浏览器可用的 import.meta.env 换成空对象，供 node 直接执行纯函数与 postChat。
let chatModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/chat.ts", import.meta.url), "utf8").replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  chatModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  chatModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function exported(name) {
  const value = chatModule[name];
  assert.equal(typeof value, "function", `src/lib/chat.ts 尚未导出纯函数 ${name}`);
  return value;
}

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const CHINESE_RE = /[\u4e00-\u9fff]/;
const RAW_CODE_RE = /conversation_busy|message_too_long|empty_message|invalid_json|model_[a-z_]+|internal|HTTP \d+/;

function assertChineseHuman(text, label = "文案") {
  assert.equal(typeof text, "string", label + " 应为字符串");
  assert.ok(text.trim().length > 0, label + " 不能为空");
  assert.ok(CHINESE_RE.test(text), `${label} 应为中文：${text}`);
  assert.doesNotMatch(text, RAW_CODE_RE, `${label} 不应出现英文错误码或 HTTP 状态码：${text}`);
}

test("AC-1 前端错误文案优先使用服务端中文 message，并发与超长不显示英文错误码", () => {
  const chatErrorText = exported("chatErrorText");
  const busy = chatErrorText(409, { error: "conversation_busy", message: "上一条消息还在处理中，请稍候再试" });
  assert.equal(busy, "上一条消息还在处理中，请稍候再试");
  assertChineseHuman(busy);

  const tooLong = chatErrorText(422, { error: "message_too_long", message: "消息太长了（最多 4000 字），请缩短后再发送" });
  assert.equal(tooLong, "消息太长了（最多 4000 字），请缩短后再发送");
  assertChineseHuman(tooLong);

  // 服务端新增 message 优先于错误码兜底
  assert.equal(chatErrorText(409, { error: "conversation_busy", message: "服务端自定义说明" }), "服务端自定义说明");
});

test("AC-1 前端旧后端无 message 时按错误码兜底翻译并发、超长与校验错误", () => {
  const chatErrorText = exported("chatErrorText");
  const expected = {
    conversation_busy: "上一条消息还在处理中，请稍候再试",
    message_too_long: "消息太长了（最多 4000 字），请缩短后再发送",
    empty_message: "请输入内容后再发送",
    invalid_json: "请求格式不正确，请刷新页面后重试",
    forbidden: "当前账号没有该操作权限。",
  };
  for (const [code, text] of Object.entries(expected)) {
    const actual = chatErrorText(code === "message_too_long" || code === "empty_message" || code === "invalid_json" ? 422 : code === "conversation_busy" ? 409 : 403, { error: code });
    assert.equal(actual, text, code);
    assertChineseHuman(actual, code);
  }
});

test("AC-2 前端错误事件映射优先用 message，按错误码兜底翻译且未知码统一为对话失败", () => {
  const chatEventErrorText = exported("chatEventErrorText");
  assert.equal(chatEventErrorText({ code: "model_rate_limited", message: "模型那边限流了，稍后再试" }), "模型那边限流了，稍后再试");
  assert.equal(chatEventErrorText({ code: "model_rate_limited", message: "服务端带来的说明" }), "服务端带来的说明");

  const expected = {
    model_not_configured: "对话通道未配置模型密钥（请管理员配置后重启）",
    model_unauthorized: "模型拒绝了访问（检查模型密钥配置），请稍后再试",
    model_rate_limited: "模型那边限流了，稍后再试",
    model_failed: "模型服务出错了，稍后再试",
    model_timeout: "模型超时了（60 秒没回完），可以重发",
    model_unreachable: "模型不可达（检查模型地址配置与网络）",
    internal: "服务端内部出错了，请稍后再试",
    conversation_busy: "上一条消息还在处理中，请稍候再试",
    message_too_long: "消息太长了（最多 4000 字），请缩短后再发送",
  };
  for (const [code, text] of Object.entries(expected)) {
    const actual = chatEventErrorText({ code });
    assert.equal(actual, text, code);
    assertChineseHuman(actual, code);
  }

  assert.equal(chatEventErrorText({ code: "some_future_code" }), "对话失败，请稍后重试");
  assert.equal(chatEventErrorText({}), "对话失败，请稍后重试");
  assert.equal(chatEventErrorText({ message: "  " }), "对话失败，请稍后重试");
  assertChineseHuman(chatEventErrorText({ code: "some_future_code" }), "未知码");
});

test("AC-2 前端非 JSON 错误体按状态码给中文提示，不展示原始文本或 HTTP 码", () => {
  const chatErrorText = exported("chatErrorText");
  const cases = [
    [401, "unauthorized", "会话已失效"],
    [403, "<html>forbidden</html>", "当前账号没有该操作权限。"],
    [409, "conflict", "上一条消息还在处理中，请稍候再试"],
    [422, "bad request", "请求格式不正确，请刷新页面后重试"],
    [500, "Internal Server Error", "服务端内部出错了，请稍后再试"],
    [503, "", "服务端内部出错了，请稍后再试"],
    [404, "Not Found", "对话失败，请稍后重试"],
  ];
  for (const [status, raw, expected] of cases) {
    const actual = chatErrorText(status, raw);
    assert.equal(actual, expected, String(status));
    assertChineseHuman(actual, `status ${status}`);
    assert.doesNotMatch(actual, /Internal Server Error|Not Found|forbidden|bad request|conflict/i);
  }
  // 未知错误码与缺失 body 也不把原始码或状态行给人看
  assert.equal(chatErrorText(400, { error: "weird_code" }), "对话失败，请稍后重试");
  assert.equal(chatErrorText(400, {}), "对话失败，请稍后重试");
  assert.equal(chatErrorText(400, null), "对话失败，请稍后重试");
});

test("AC-2 前端流未收到结束事件且非停止无错误时显示连接意外中断提示", () => {
  const chatStreamEndNotice = exported("chatStreamEndNotice");
  assert.equal(chatStreamEndNotice({ receivedDone: false, stopped: false, hasError: false }), "连接意外中断，请重新发送");
  assert.equal(chatStreamEndNotice({ receivedDone: true, stopped: false, hasError: false }), null);
  assert.equal(chatStreamEndNotice({ receivedDone: false, stopped: true, hasError: false }), null);
  assert.equal(chatStreamEndNotice({ receivedDone: false, stopped: false, hasError: true }), null);
});

test("AC-2 postChat 非 2xx 抛出中文说明，网络异常显示对话服务不可达而非英文异常", async () => {
  const postChat = exported("postChat");
  const originalFetch = globalThis.fetch;
  try {
    const responses = [
      [409, JSON.stringify({ error: "conversation_busy", message: "上一条消息还在处理中，请稍候再试" }), "application/json", "上一条消息还在处理中，请稍候再试"],
      [422, JSON.stringify({ error: "message_too_long" }), "application/json", "消息太长了（最多 4000 字），请缩短后再发送"],
      [500, "Internal Server Error", "text/plain", "服务端内部出错了，请稍后再试"],
      [400, JSON.stringify({ error: "weird_code" }), "application/json", "对话失败，请稍后重试"],
    ];
    for (const [status, body, contentType, expected] of responses) {
      globalThis.fetch = async () => new Response(body, { status, headers: { "content-type": contentType } });
      await assert.rejects(
        () => postChat("你好", null, () => undefined),
        (error) => {
          assert.equal(error.message, expected, String(status));
          assert.doesNotMatch(error.message, RAW_CODE_RE);
          return true;
        }
      );
    }

    globalThis.fetch = async () => {
      throw new TypeError("Failed to fetch");
    };
    await assert.rejects(
      () => postChat("你好", null, () => undefined),
      (error) => {
        assert.equal(error.message, "对话服务不可达，请检查网络后重试");
        assert.doesNotMatch(error.message, /Failed to fetch/i);
        assertChineseHuman(error.message, "网络异常");
        return true;
      }
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-1/AC-2 面板与 postChat 接线：使用中文错误映射、处理流意外结束并保留已停止文案", () => {
  const chatSource = readSource("lib/chat.ts");
  assert.equal(typeof chatModule.postChat, "function", "src/lib/chat.ts 尚未导出 postChat");
  assert.match(chatSource, /chatErrorText\s*\(/, "postChat 应使用 chatErrorText 映射非 2xx 文案");
  assert.ok(chatSource.includes("对话服务不可达，请检查网络后重试"), "chat.ts 应包含网络异常中文文案");
  assert.doesNotMatch(chatSource, /throw new Error\(\(body as \{ error\?: string \}\)\.error/, "postChat 不应再把原始错误码直接抛给面板");

  const panelSource = readSource("components/app/AgentPanel.tsx");
  assert.match(panelSource, /chatEventErrorText\s*\(/, "AgentPanel 应使用 chatEventErrorText 展示 SSE 错误事件");
  assert.match(panelSource, /chatStreamEndNotice\s*\(/, "AgentPanel 应在流结束未收到 done 时给出收尾提示");
  assert.ok(panelSource.includes("已停止"), "用户主动停止仍显示「已停止」");
  assert.doesNotMatch(panelSource, /String\(event\.data\.message \?\? "对话失败"\)/, "不得再把事件里的原始内容直接渲染为错误");
  assert.ok(panelSource.includes("setStreaming(false)"), "结束后应清掉进行中状态，允许继续发送");
});
